"""Tests for XSP paper primary held-quote monitoring (quotes_v1)."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from schwab_gateway_sdk.client import GatewayRateLimitError, GatewayUnavailableError
from schwab_gateway_sdk.models import PartialQuoteResponseV1, QuoteV1

from butterfly_guy.core.config import AppConfig, PositionDataSettings, load_config
from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.providers import (
    GatewayAuthoritativeMarketDataProvider,
    GatewayMarketDataError,
)
from butterfly_guy.execution.order_manager import OrderManager
from butterfly_guy.services.position_service import (
    _parse_primary_held_quotes,
)
from tests.test_position_data_diagnostics import NOW, STRIKES, SYMBOLS, candidate, trade
from tests.test_position_monitoring import _service


def _quote_response(
    *,
    marks: tuple[float, float, float] = (0.10, 0.30, 0.90),
    ages: tuple[float, float, float] = (0.2, 0.3, 120.0),
    missing: tuple[str, ...] = (),
    overrides: dict[int, dict] | None = None,
) -> PartialQuoteResponseV1:
    overrides = overrides or {}
    quotes = []
    for idx, (symbol, mark, age) in enumerate(zip(SYMBOLS, marks, ages, strict=True)):
        if symbol in missing:
            continue
        fields = {
            "symbol": symbol,
            "bid": max(0.0, round(mark - 0.01, 4)),
            "ask": round(mark + 0.01, 4),
            "mark": mark,
            "source": "schwab_rest_quote",
            "gateway_received_at": NOW,
            "event_timestamp": NOW - dt.timedelta(seconds=age),
            "stale": False,
            "age_seconds": age,
            "data_quality_flags": (),
        }
        fields.update(overrides.get(idx, {}))
        quotes.append(QuoteV1(**fields))
    return PartialQuoteResponseV1(quotes=tuple(quotes), missing_symbols=missing)


def _xsp_paper_service(
    client,
    *,
    shadow_held_quotes: bool = False,
    recover_held_quotes: bool = False,
    poll_interval: float = 2.0,
    held_quotes_poll_interval: float = 6.0,
):
    service = _service([])
    service.config = load_config(config_path="configs/config_xsp.yaml", env_file="/dev/null")
    service.config.position_data = PositionDataSettings(
        poll_interval_seconds=poll_interval,
        primary_held_quotes=True,
        held_quotes_poll_interval_seconds=held_quotes_poll_interval,
        shadow_held_quotes=shadow_held_quotes,
        recover_held_quotes=recover_held_quotes,
    )
    service.trade_queries.append_metadata_item = AsyncMock()
    provider = GatewayAuthoritativeMarketDataProvider(client, track_readiness=False)
    provider.get_option_chain_observed = AsyncMock(
        side_effect=AssertionError("option_chain_observed must not be called")
    )
    provider.get_option_chain = AsyncMock(
        side_effect=AssertionError("option_chain must not be called")
    )
    service.market_data = provider
    return service, provider


@pytest.mark.parametrize(
    ("underlying", "paper_trading", "allowed"),
    [
        ("XSP", True, True),
        ("XSP", False, False),
        ("SPX", True, False),
        ("SPX", False, False),
        ("NDX", True, False),
        ("NDX", False, False),
    ],
)
def test_primary_held_quotes_restricted_to_xsp_paper(underlying, paper_trading, allowed):
    kwargs = {
        "strategy": {"underlying": underlying},
        "execution": {"paper_trading": paper_trading},
        "position_data": {"primary_held_quotes": True},
    }
    if allowed:
        cfg = AppConfig(**kwargs)
        assert cfg.position_data.primary_held_quotes is True
    else:
        with pytest.raises(ValueError, match="primary held quote monitoring is restricted"):
            AppConfig(**kwargs)


def test_primary_held_quotes_env_override_supports_instant_rollback(monkeypatch):
    cfg = load_config(config_path="configs/config_xsp.yaml", env_file="/dev/null")
    assert cfg.position_data.primary_held_quotes is True
    assert cfg.position_data.held_quotes_poll_interval_seconds == 6.0
    # Kept true in YAML so flag rollback restores shadow monitoring automatically;
    # runtime suppresses it while primary_held_quotes is true.
    assert cfg.position_data.shadow_held_quotes is True

    # SPX and NDX checked-in configs remain strictly off.
    spx_cfg = load_config(config_path="configs/config.yaml", env_file="/dev/null")
    ndx_cfg = load_config(config_path="configs/config_ndx.yaml", env_file="/dev/null")
    assert spx_cfg.position_data.primary_held_quotes is False
    assert ndx_cfg.position_data.primary_held_quotes is False

    monkeypatch.setenv("BUTTERFLY_XSP_PRIMARY_HELD_QUOTES", " false ")
    rolled_back = load_config(config_path="configs/config_xsp.yaml", env_file="/dev/null")
    assert rolled_back.position_data.primary_held_quotes is False

    monkeypatch.setenv("BUTTERFLY_XSP_PRIMARY_HELD_QUOTES", "   ")
    whitespace_only = load_config(config_path="configs/config_xsp.yaml", env_file="/dev/null")
    assert whitespace_only.position_data.primary_held_quotes is True

    monkeypatch.delenv("BUTTERFLY_XSP_PRIMARY_HELD_QUOTES")
    monkeypatch.setenv("POSITION_DATA__PRIMARY_HELD_QUOTES", "false")
    monkeypatch.setenv("POSITION_DATA__HELD_QUOTES_POLL_INTERVAL_SECONDS", "10.0")
    overridden = load_config(config_path="configs/config_xsp.yaml", env_file="/dev/null")
    assert overridden.position_data.primary_held_quotes is False
    assert overridden.position_data.held_quotes_poll_interval_seconds == 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("underlying", "paper_trading"),
    [("SPX", True), ("SPX", False), ("NDX", True)],
)
async def test_default_flag_off_keeps_chain_path_unchanged(underlying, paper_trading):
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(
            side_effect=AssertionError("get_available_quotes must not be called")
        ),
        get_option_chain=AsyncMock(
            side_effect=[
                {"underlyingPrice": 780.0},
                asyncio.CancelledError,
            ]
        ),
    )
    provider = GatewayAuthoritativeMarketDataProvider(client, track_readiness=False)
    provider.get_option_chain_observed = AsyncMock(
        side_effect=[({"underlyingPrice": 780.0}, None), asyncio.CancelledError]
    )
    service = _service([
        {
            s: SimpleNamespace(
                symbol=sym, underlying=underlying, expiration=NOW.date(),
                strike=s, option_type="PUT", bid=0.1, ask=0.2, mark=0.15,
            )
            for s, sym in zip(STRIKES, SYMBOLS, strict=True)
        }
    ])
    service.config = AppConfig(
        strategy={"underlying": underlying},
        execution={"paper_trading": paper_trading},
        position_data={"primary_held_quotes": False, "shadow_held_quotes": False},
    )
    service.market_data = provider

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()) as sleep,
        pytest.raises(asyncio.CancelledError),
    ):
        await service.monitor_loop(trade(), candidate())

    assert provider.get_option_chain_observed.await_count == 2
    client.get_available_quotes.assert_not_awaited()
    sleep.assert_awaited_once_with(2.0)


@pytest.mark.asyncio
async def test_primary_steady_state_uses_only_quotes_and_accepts_quiet_wings():
    # Leg 2 has age_seconds=120s (quiet far-OTM wing, NOT marked stale by gateway).
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(
            side_effect=[_quote_response(marks=(0.10, 0.30, 0.90), ages=(0.2, 0.3, 120.0)),
                         asyncio.CancelledError]
        )
    )
    service, provider = _xsp_paper_service(
        client,
        shadow_held_quotes=True,
        recover_held_quotes=True,
    )
    service.monitoring_leg_queries = MagicMock(insert_quotes=AsyncMock())
    service.state_machine.evaluate.side_effect = None
    service.state_machine.evaluate.return_value = None

    # Record sleeps while yielding one loop turn so background metadata tasks finish.
    real_sleep = asyncio.sleep
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await real_sleep(0)

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.now_eastern", return_value=NOW),
        patch("butterfly_guy.services.position_service.asyncio.sleep", side_effect=fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await service.monitor_loop(trade(), candidate())

    # 1 healthy call + 1 CancelledError call; NO shadow or recovery duplicate calls.
    assert client.get_available_quotes.await_count == 2
    assert client.get_available_quotes.await_args_list[0].args == (SYMBOLS,)
    provider.get_option_chain_observed.assert_not_awaited()
    provider.get_option_chain.assert_not_awaited()
    assert sleeps == [6.0]

    # Fly mark = 0.10 - 2*0.30 + 0.90 = 0.40
    state = service.state_machine.evaluate.call_args.args[0]
    assert state.current_value == pytest.approx(0.40)
    assert state.peak_value == pytest.approx(0.40)

    # Monitoring leg quote persistence works with spot_price=None.
    leg_call = service.monitoring_leg_queries.insert_quotes.await_args.kwargs
    assert leg_call["spot_price"] is None
    assert leg_call["fly_mark"] == pytest.approx(0.40)
    assert len(leg_call["quotes"]) == 3

    # market_data_access metadata records quotes_v1 source.
    meta_call = service.trade_queries.append_metadata_item.await_args.args
    assert meta_call[2]["position_quote_source"] == "quotes_v1"


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        ("stale_true", {"overrides": {2: {"stale": True}}}),
        ("stale_flag", {"overrides": {2: {"data_quality_flags": ("stale",)}}}),
        ("missing_event_ts", {"overrides": {1: {"event_timestamp": None}}}),
        ("missing_age", {"overrides": {1: {"age_seconds": None}}}),
        ("missing_leg", {"missing": (SYMBOLS[0],)}),
        ("crossed_bid_ask", {"overrides": {0: {"bid": 0.20, "ask": 0.10, "mark": 0.15}}}),
        ("negative_price", {"overrides": {0: {"bid": -0.01, "ask": 0.01, "mark": 0.0}}}),
        (
            "stale_gateway_receipt",
            {"overrides": {2: {"gateway_received_at": NOW - dt.timedelta(seconds=31)}}},
        ),
        ("fatal_quality_flag", {"overrides": {2: {"data_quality_flags": ("unknown_bad_flag",)}}}),
    ],
)
def test_parse_primary_held_quotes_rejects_unusable_legs(name, kwargs):
    resp = _quote_response(**kwargs)
    quotes, obs = _parse_primary_held_quotes(
        resp, SYMBOLS, candidate(), NOW.date(), evaluated_at=NOW,
    )
    assert len(quotes) < 3, name
    assert obs.source == "gateway_quotes_v1"


def test_parse_primary_held_quotes_rejects_crossed_market_wire_shape():
    # The pinned gateway's quotes_v1 normalizer emits "crossed_market" with prices
    # still crossed (unlike option_chain_v1 which swaps and emits crossed_market_normalized).
    resp = _quote_response(
        overrides={
            2: {
                "bid": 0.95,
                "ask": 0.85,
                "mark": 0.90,
                "data_quality_flags": ("crossed_market",),
            }
        }
    )
    quotes, obs = _parse_primary_held_quotes(
        resp, SYMBOLS, candidate(), NOW.date(), evaluated_at=NOW,
    )
    assert set(quotes) == {STRIKES[0], STRIKES[1]}
    assert len(obs.omitted) == 1
    assert "crossed_market" in obs.omitted[0].flags


def test_parse_primary_held_quotes_accepts_quiet_age_and_bounded_future_event_skew():
    resp = _quote_response(
        ages=(0.0, 45.0, 298.6),
        overrides={0: {"event_timestamp": NOW + dt.timedelta(seconds=55)}},
    )
    quotes, obs = _parse_primary_held_quotes(
        resp, SYMBOLS, candidate(), NOW.date(), evaluated_at=NOW,
    )
    assert set(quotes) == set(STRIKES)
    assert obs.contracts_kept == 3
    assert obs.omitted == ()
    assert obs.age_seconds == pytest.approx(298.6)


def test_parse_primary_held_quotes_rejects_excess_future_event_naive_dt_and_sanitizes_nan():
    import json

    bad_event = SimpleNamespace(
        symbol=SYMBOLS[0], bid=0.1, ask=0.2, mark=0.15, source="schwab_rest_quote",
        gateway_received_at=NOW, event_timestamp=NOW + dt.timedelta(seconds=61),
        stale=False, age_seconds=0.0, data_quality_flags=(),
    )
    naive_and_nan = SimpleNamespace(
        symbol=SYMBOLS[1], bid=float("nan"), ask=float("inf"), mark=True,
        source="schwab_rest_quote",
        gateway_received_at=NOW.replace(tzinfo=None),
        event_timestamp=NOW.replace(tzinfo=None),
        stale=False, age_seconds=0.0, data_quality_flags=(),
    )
    good = _quote_response().quotes[2]
    resp = SimpleNamespace(quotes=(bad_event, naive_and_nan, good), missing_symbols=())
    quotes, obs = _parse_primary_held_quotes(
        resp, SYMBOLS, candidate(), NOW.date(), evaluated_at=NOW,
    )
    assert set(quotes) == {STRIKES[2]}
    assert len(obs.omitted) == 2
    # Omitted diagnostic prices are sanitized so decision_log JSONB inserts cannot fail.
    omitted_nan = next(o for o in obs.omitted if o.symbol == SYMBOLS[1])
    assert omitted_nan.bid is None
    assert omitted_nan.ask is None
    assert omitted_nan.mark is None
    assert omitted_nan.event_timestamp is None
    json.dumps([o.__dict__ for o in obs.omitted], default=str, allow_nan=False)


def test_parse_primary_held_quotes_rejects_duplicate_symbol():
    base = _quote_response()
    dup = base.model_copy(update={"quotes": (*base.quotes, base.quotes[0])})
    with pytest.raises(GatewayMarketDataError):
        _parse_primary_held_quotes(dup, SYMBOLS, candidate(), NOW.date(), evaluated_at=NOW)


@pytest.mark.asyncio
async def test_primary_rate_limit_backoff_and_retry_after_without_chain_fallback():
    set_readiness(None)
    now = [100.0]
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(
            side_effect=[
                GatewayRateLimitError(None),       # 1st: no Retry-After -> 10s
                GatewayRateLimitError(1),          # 2nd: Retry-After 1s -> 20s
                GatewayRateLimitError(45),         # 3rd: Retry-After 45s -> 45s
                _quote_response(marks=(0.10, 0.30, 0.90)),  # resets streak
                GatewayRateLimitError(None),       # 1st again -> 10s
                asyncio.CancelledError,
            ]
        )
    )
    service, provider = _xsp_paper_service(client)
    service.state_machine.evaluate.side_effect = None
    service.state_machine.evaluate.return_value = None
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.now_eastern", return_value=NOW),
        patch("butterfly_guy.services.position_service.monotonic", side_effect=lambda: now[0]),
        patch("butterfly_guy.services.position_service.asyncio.sleep", side_effect=fake_sleep),
        patch(
            "butterfly_guy.services.position_service.notify_telegram",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await service.monitor_loop(trade(), candidate())

    # 1st 429 (t=100): sleeps 10s (retry at 110).
    # 2nd 429 (t=110, retry at 130): wakes at t=118 (8s later, 18s = 3*6s outage threshold)
    #   to emit unavailable, then sleeps remaining 12s (no early retry).
    # 3rd 429 (t=130, Retry-After 45, retry at 175): wakes at t=160 (30s later, 60s outage)
    #   to emit prolonged, then sleeps remaining 15s (no early retry).
    # Healthy quote (t=175): resets streak, sleeps 6s. 1st 429 again (t=181): sleeps 10s.
    assert sleeps == [10.0, 8.0, 12.0, 30.0, 15.0, 6.0, 10.0]
    provider.get_option_chain_observed.assert_not_awaited()
    provider.get_option_chain.assert_not_awaited()
    set_readiness(None)


@pytest.mark.asyncio
async def test_long_retry_after_wakes_for_outage_reminder_and_market_close():
    set_readiness(None)
    from butterfly_guy.core.time_utils import EASTERN

    now = [0.0]
    clock = [NOW.astimezone(EASTERN)]  # 2026-10-07 13:33 EDT
    market_open = [True]
    close_time = dt.time(13, 35)  # 2 min after NOW (13:33 EDT)
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(
            side_effect=[
                TimeoutError("t1"),
                TimeoutError("t2"),
                GatewayRateLimitError(600),  # long Retry-After
            ]
        )
    )
    service, _ = _xsp_paper_service(client)
    service._record_exit_metrics = AsyncMock()
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds
        clock[0] = clock[0] + dt.timedelta(seconds=seconds)
        if clock[0].time() >= close_time:
            market_open[0] = False

    with (
        patch(
            "butterfly_guy.services.position_service.is_market_open",
            side_effect=lambda: market_open[0],
        ),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch(
            "butterfly_guy.services.position_service.market_close_time",
            return_value=close_time,
        ),
        patch("butterfly_guy.services.position_service.now_eastern", side_effect=lambda: clock[0]),
        patch("butterfly_guy.services.position_service.monotonic", side_effect=lambda: now[0]),
        patch("butterfly_guy.services.position_service.asyncio.sleep", side_effect=fake_sleep),
        patch(
            "butterfly_guy.services.position_service.notify_telegram",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            service,
            "_settlement_spot_price",
            new=AsyncMock(return_value=(780.0, "test", NOW)),
        ),
    ):
        service.trade_queries.close_trade = AsyncMock(return_value=True)
        await service.monitor_loop(trade(), candidate())

    # t1 (6s) + t2 (6s) + 429 at t=12s: wakes at t=60s (48s later, 60s outage reminder),
    # then wakes at close (t=120s, 60s later) — never sleeps 600s and never calls quotes early.
    assert sleeps == [6.0, 6.0, 48.0, 60.0]
    assert client.get_available_quotes.await_count == 3
    events = [c.args[0] for c in service.decision_queries.log_event.await_args_list]
    assert "position_market_data_unavailable" in events
    assert "position_market_data_outage_prolonged" in events
    set_readiness(None)


@pytest.mark.asyncio
async def test_first_poll_long_retry_after_emits_unavailable_and_prolonged_before_close():
    from butterfly_guy.core.time_utils import EASTERN

    set_readiness(None)
    now = [0.0]
    clock = [NOW.astimezone(EASTERN)]  # 13:33 EDT
    market_open = [True]
    close_time = dt.time(13, 35)  # 2 min after NOW
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(side_effect=[GatewayRateLimitError(600)])
    )
    service, _ = _xsp_paper_service(client)
    service._record_exit_metrics = AsyncMock()
    service.trade_queries.close_trade = AsyncMock(return_value=True)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds
        clock[0] = clock[0] + dt.timedelta(seconds=seconds)
        if clock[0].time() >= close_time:
            market_open[0] = False

    with (
        patch(
            "butterfly_guy.services.position_service.is_market_open",
            side_effect=lambda: market_open[0],
        ),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch(
            "butterfly_guy.services.position_service.market_close_time",
            return_value=close_time,
        ),
        patch("butterfly_guy.services.position_service.now_eastern", side_effect=lambda: clock[0]),
        patch("butterfly_guy.services.position_service.monotonic", side_effect=lambda: now[0]),
        patch("butterfly_guy.services.position_service.asyncio.sleep", side_effect=fake_sleep),
        patch(
            "butterfly_guy.services.position_service.notify_telegram",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            service,
            "_settlement_spot_price",
            new=AsyncMock(return_value=(780.0, "test", NOW)),
        ),
    ):
        await service.monitor_loop(trade(), candidate())

    # 1st poll fails with Retry-After 600 at t=0:
    # wakes at t=18s (3 * 6s) for unavailable, t=60s (42s later) for prolonged,
    # then t=120s (60s later) for close — only ONE quotes_v1 request total.
    assert sleeps == [18.0, 42.0, 60.0]
    assert client.get_available_quotes.await_count == 1
    events = [c.args[0] for c in service.decision_queries.log_event.await_args_list]
    assert events.count("position_market_data_unavailable") == 1
    assert events.count("position_market_data_outage_prolonged") == 1
    set_readiness(None)


@pytest.mark.asyncio
async def test_renewed_chain_outage_restores_unready_without_duplicate_alert():
    # 3 failures -> unready + 1 event; 1 usable mark -> clears unready;
    # 3 more failures before recovery hold -> restores unready, no duplicate event.
    set_readiness(None)
    good_quotes = {
        s: SimpleNamespace(
            symbol=sym, underlying="SPX", expiration=NOW.date(),
            strike=s, option_type="PUT", bid=0.1, ask=0.2, mark=0.15,
        )
        for s, sym in zip(STRIKES, SYMBOLS, strict=True)
    }
    calls = 0
    readiness_at_renewed_outage = None

    async def fake_chain(*_args, **_kwargs):
        nonlocal calls, readiness_at_renewed_outage
        calls += 1
        if calls == 8:
            # Capture right after the 3rd failure of the renewed outage and cancel
            # unconditionally so a regression fails fast instead of looping forever.
            readiness_at_renewed_outage = readiness_snapshot()
            raise asyncio.CancelledError
        if calls == 4:
            return {"underlyingPrice": 780.0}, None
        raise RuntimeError("chain down")

    client = SimpleNamespace(get_available_quotes=AsyncMock())
    provider = GatewayAuthoritativeMarketDataProvider(client, track_readiness=False)
    provider.get_option_chain_observed = AsyncMock(side_effect=fake_chain)
    service = _service([good_quotes])
    service._manual_close_fill = AsyncMock(return_value=(None, None, False))
    service.config = AppConfig(
        strategy={"underlying": "SPX"},
        execution={"paper_trading": False},
        position_data={"primary_held_quotes": False, "shadow_held_quotes": False},
    )
    service.market_data = provider
    service.state_machine.evaluate.side_effect = None
    service.state_machine.evaluate.return_value = None

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.now_eastern", return_value=NOW),
        patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()),
        patch(
            "butterfly_guy.services.position_service.notify_telegram",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await service.monitor_loop(trade(), candidate())

    assert readiness_at_renewed_outage == (False, "market_data_unavailable")
    events = [c.args[0] for c in service.decision_queries.log_event.await_args_list]
    assert events.count("position_market_data_unavailable") == 1
    set_readiness(None)


@pytest.mark.asyncio
async def test_primary_paper_exit_preserves_negative_raw_spread_bid_for_execution_drag():
    # lower=(0.05, 0.10, 0.15), center=(0.10, 0.15, 0.20), upper=(0.25, 0.30, 0.35)
    # Raw spread bid = 0.05 + 0.25 - 2*0.20 = -0.10; raw mark = 0.10 + 0.30 - 2*0.15 = 0.10
    resp = _quote_response(
        marks=(0.10, 0.15, 0.30),
        overrides={
            0: {"bid": 0.05, "ask": 0.15, "mark": 0.10},
            1: {"bid": 0.10, "ask": 0.20, "mark": 0.15},
            2: {"bid": 0.25, "ask": 0.35, "mark": 0.30},
        },
    )
    client = SimpleNamespace(get_available_quotes=AsyncMock(return_value=resp))
    service, provider = _xsp_paper_service(client)
    service.state_machine.evaluate.side_effect = None
    service.state_machine.evaluate.return_value = SimpleNamespace(
        reason="drawdown_morning", urgency="HIGH",
    )
    real_om = OrderManager(
        schwab=AsyncMock(),
        builder=MagicMock(),
        settings=service.config.execution,
        underlying="XSP",
        market_data=provider,
    )
    real_om._fetch_live_spread = AsyncMock(
        side_effect=AssertionError("must not fetch option_chain_v1")
    )
    service.order_manager = real_om
    service._close_filled_trade = AsyncMock()
    service._record_exit_metrics = AsyncMock()
    service._start_post_exit_recording = MagicMock()

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.now_eastern", return_value=NOW),
        patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()),
    ):
        await service.monitor_loop(trade(), candidate())

    diag = service._close_filled_trade.await_args.kwargs["metadata"]["exit_execution_diagnostics"]
    assert diag["observed_bid"] == pytest.approx(-0.10)
    assert diag["observed_mark"] == pytest.approx(0.10)
    real_om._fetch_live_spread.assert_not_awaited()


@pytest.mark.asyncio
async def test_primary_failures_fail_closed_and_mark_outage_source():
    set_readiness(None)
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(
            side_effect=[
                TimeoutError("timed out"),
                GatewayUnavailableError("503"),
                _quote_response(missing=(SYMBOLS[0],)),
                asyncio.CancelledError,
            ]
        )
    )
    service, provider = _xsp_paper_service(client)
    sleep = AsyncMock()

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.now_eastern", return_value=NOW),
        patch("butterfly_guy.services.position_service.asyncio.sleep", new=sleep),
        patch(
            "butterfly_guy.services.position_service.notify_telegram",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await service.monitor_loop(trade(), candidate())

    assert [c.args[0] for c in sleep.await_args_list] == [6.0, 6.0, 6.0]
    assert readiness_snapshot() == (False, "market_data_unavailable")
    assert service.state_machine.evaluate.call_count == 0
    provider.get_option_chain_observed.assert_not_awaited()
    events = [c for c in service.decision_queries.log_event.await_args_list
              if c.args[0] == "position_market_data_unavailable"]
    assert len(events) == 1
    assert events[0].args[1]["chain_source"] == "gateway_quotes_v1"
    leg_reasons = [leg["reason"] for leg in events[0].args[1]["held_legs"]]
    assert leg_reasons == ["missing_from_quote_response", "usable", "usable"]
    set_readiness(None)


@pytest.mark.asyncio
async def test_primary_transport_failure_reports_quotes_read_failed_and_source():
    set_readiness(None)
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(
            side_effect=[TimeoutError("1"), TimeoutError("2"), TimeoutError("3"),
                         asyncio.CancelledError]
        )
    )
    service, _ = _xsp_paper_service(client)
    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.now_eastern", return_value=NOW),
        patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()),
        patch(
            "butterfly_guy.services.position_service.notify_telegram",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await service.monitor_loop(trade(), candidate())
    events = [c for c in service.decision_queries.log_event.await_args_list
              if c.args[0] == "position_market_data_unavailable"]
    assert events[0].args[1]["chain_source"] == "gateway_quotes_v1"
    assert all(leg["reason"] == "quotes_read_failed" for leg in events[0].args[1]["held_legs"])
    set_readiness(None)


@pytest.mark.asyncio
async def test_primary_held_quotes_exit_uses_real_order_manager_without_chain_fetch():
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(return_value=_quote_response(marks=(0.15, 0.25, 0.85)))
    )
    service, provider = _xsp_paper_service(client)
    service.monitoring_leg_queries = MagicMock(insert_quotes=AsyncMock())
    service.state_machine.evaluate.side_effect = None
    service.state_machine.evaluate.return_value = SimpleNamespace(
        reason="drawdown_morning", urgency="HIGH",
    )
    real_om = OrderManager(
        schwab=AsyncMock(),
        builder=MagicMock(),
        settings=service.config.execution,
        underlying="XSP",
        market_data=provider,
    )
    real_om._fetch_live_spread = AsyncMock(
        side_effect=AssertionError("paper exit must not refetch option_chain_v1")
    )
    service.order_manager = real_om
    service._close_filled_trade = AsyncMock()
    service._record_exit_metrics = AsyncMock()
    service._start_post_exit_recording = MagicMock()

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=NOW.date()),
        patch(
            "butterfly_guy.services.position_service.get_0dte_expiration",
            return_value=NOW.date(),
        ),
        patch("butterfly_guy.services.position_service.now_eastern", return_value=NOW),
        patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()),
    ):
        await service.monitor_loop(trade(), candidate())

    real_om._fetch_live_spread.assert_not_awaited()
    provider.get_option_chain_observed.assert_not_awaited()
    provider.get_option_chain.assert_not_awaited()
    service._close_filled_trade.assert_awaited_once()
    closed_meta = service._close_filled_trade.await_args.kwargs["metadata"]
    assert closed_meta["exit_execution_diagnostics"]["observed_mark"] == pytest.approx(0.50)
    # post_exit recording still receives poll_interval_seconds (2.0), NOT 6.0.
    service._start_post_exit_recording.assert_called_once()
    assert service._start_post_exit_recording.call_args.args[2] == 2.0
    event_names = [c.args[0] for c in service.decision_queries.log_event.await_args_list]
    assert "exit_signal_fired" in event_names
    assert "trade_exited" in event_names


@pytest.mark.asyncio
async def test_held_quotes_never_suppress_spot_or_chains_on_shared_provider():
    client = SimpleNamespace(
        get_available_quotes=AsyncMock(side_effect=[GatewayRateLimitError(60), _quote_response()]),
        get_spot=AsyncMock(return_value=SimpleNamespace(
            spot=SimpleNamespace(
                symbol="$XSP", price=780.0, stale=False, age_seconds=0.2,
                data_quality_flags=(), source="schwab",
                event_timestamp=NOW, gateway_received_at=NOW,
            )
        )),
    )
    provider = GatewayAuthoritativeMarketDataProvider(client, track_readiness=False)

    with pytest.raises(GatewayRateLimitError) as exc1:
        await provider.get_held_quotes_observed(SYMBOLS)
    assert exc1.value.retry_after_seconds == 60

    # Shared provider spot_v1 MUST NOT be suppressed by held-quote 429 (NDX/collector safety).
    assert await provider.get_spot_price("$XSP") == 780.0
    assert client.get_spot.await_count == 1

    # Held-quote reads stay passive on shared provider; primary backoff lives in PositionService.
    resp = await provider.get_held_quotes_observed(SYMBOLS)
    assert len(resp.quotes) == 3
    assert client.get_available_quotes.await_count == 2


@pytest.mark.parametrize("access_mode", ["direct", "gateway"])
def test_run_live_rejects_primary_without_gateway_mode_or_scoped_key(monkeypatch, access_mode):
    from butterfly_guy.scripts import run_live

    cfg = load_config(config_path="configs/config_xsp.yaml", env_file="/dev/null")
    monkeypatch.setattr(run_live, "load_config", lambda _path: cfg)
    monkeypatch.setattr(run_live, "setup_logging", lambda *a, **kw: None)
    monkeypatch.setattr(run_live.role_guard, "instance_role", lambda: None)
    monkeypatch.setattr(run_live.role_guard, "check_config", lambda *a: None)
    monkeypatch.setattr(run_live, "_assert_live_config_supported", lambda *a: None)
    monkeypatch.delenv("SCHWAB_POSITION_GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("SCHWAB_ACCESS_MODE", access_mode)
    monkeypatch.setenv("SCHWAB_GATEWAY_URL", "http://schwab-gateway:8011")
    monkeypatch.setenv("SCHWAB_GATEWAY_API_KEY", "general-key")
    monkeypatch.setattr("sys.argv", ["run_live.py", "--config", "configs/config_xsp.yaml"])
    with pytest.raises(ValueError, match="SCHWAB_POSITION_GATEWAY_API_KEY"):
        asyncio.run(run_live.main())
