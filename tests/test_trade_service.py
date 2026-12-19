import datetime as dt
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest

from butterfly_guy.core.config import (
    AppConfig,
    EntrySettings,
    ExecutionSettings,
    StrategySettings,
    VixWidthBucket,
)
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote
from butterfly_guy.execution.order_manager import (
    AmbiguousOrderError,
    EntryOrderReplacedError,
    IntentPersistenceError,
    TerminalOrderError,
)
from butterfly_guy.services.trade_service import (
    TradeService,
    _session_open_from_intraday_candles,
    now_eastern,
)
from butterfly_guy.strategy.entry_selection import EntrySelectionResult


def _candle(ts: dt.datetime, open_price: float) -> dict:
    return {
        "datetime": int(ts.timestamp() * 1000),
        "open": open_price,
        "high": open_price,
        "low": open_price,
        "close": open_price,
    }


def test_session_open_uses_first_regular_session_bar_for_requested_date():
    session_date = dt.date(2026, 5, 12)
    candles = [
        _candle(dt.datetime(2026, 5, 11, 13, 30, tzinfo=dt.timezone.utc), 29185.82),
        _candle(dt.datetime(2026, 5, 12, 13, 30, tzinfo=dt.timezone.utc), 29067.35),
        _candle(dt.datetime(2026, 5, 12, 13, 31, tzinfo=dt.timezone.utc), 29056.21),
    ]

    assert _session_open_from_intraday_candles(candles, session_date) == 29067.35


def test_session_open_ignores_premarket_and_missing_open_values():
    session_date = dt.date(2026, 5, 12)
    no_open_bar = {
        "datetime": int(
            dt.datetime(2026, 5, 12, 13, 30, tzinfo=dt.timezone.utc).timestamp()
            * 1000
        )
    }
    candles = [
        _candle(dt.datetime(2026, 5, 12, 13, 29, tzinfo=dt.timezone.utc), 29320.66),
        no_open_bar,
        _candle(dt.datetime(2026, 5, 12, 13, 31, tzinfo=dt.timezone.utc), 29056.21),
    ]

    assert _session_open_from_intraday_candles(candles, session_date) == 29056.21


def test_session_open_returns_none_when_no_regular_session_bar_exists():
    session_date = dt.date(2026, 5, 12)
    candles = [
        _candle(dt.datetime(2026, 5, 11, 13, 30, tzinfo=dt.timezone.utc), 29185.82),
        _candle(dt.datetime(2026, 5, 12, 13, 29, tzinfo=dt.timezone.utc), 29320.66),
    ]

    assert _session_open_from_intraday_candles(candles, session_date) is None


@pytest.mark.asyncio
async def test_session_open_uses_separate_market_data_provider():
    service = TradeService.__new__(TradeService)
    service.config = AppConfig()
    service.schwab = AsyncMock()
    service.market_data = AsyncMock()
    today = now_eastern().date()
    service.market_data.get_intraday_bars.return_value = [
        _candle(
            dt.datetime.combine(
                today,
                dt.time(9, 30),
                tzinfo=now_eastern().tzinfo,
            ),
            6300.0,
        )
    ]

    assert await service._session_open_price() == 6300.0
    service.market_data.get_intraday_bars.assert_awaited_once()
    service.schwab.get_intraday_bars.assert_not_awaited()


@pytest.mark.asyncio
async def test_attempt_entry_blocks_stale_vix_before_chain_fetch():
    config = AppConfig(
        strategy=StrategySettings(
            underlying="SPX",
            vix_width_buckets=[VixWidthBucket(vix_max=9999.0, widths=[10, 20, 30])],
        ),
        entry=EntrySettings(strike_selection_method="VIX", max_vix_age_seconds=300),
    )
    schwab = AsyncMock()
    schwab.get_spot_price.return_value = 6000.0
    risk_engine = AsyncMock()
    risk_engine.can_trade.return_value = (True, "ok")
    direction_filter = MagicMock()
    direction_filter.get_direction.return_value = "CALL"
    chain_queries = MagicMock()
    stale_vix_ts = now_eastern() - dt.timedelta(minutes=10)
    chain_queries.db.pool.fetchrow = AsyncMock(
        return_value={"ts": stale_vix_ts, "price": 18.0}
    )
    decision_queries = MagicMock()
    decision_queries.log_event = AsyncMock()
    service = TradeService(
        config=config,
        schwab=schwab,
        risk_engine=risk_engine,
        order_manager=AsyncMock(),
        builder=MagicMock(),
        selector=MagicMock(),
        direction_filter=direction_filter,
        chain_queries=chain_queries,
        trade_queries=MagicMock(),
        candidate_queries=MagicMock(),
        decision_queries=decision_queries,
    )
    service._previous_close = AsyncMock(return_value=5900.0)
    service._session_open_price = AsyncMock(return_value=6001.0)

    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.risk.risk_engine.is_trading_day", return_value=True), \
         patch("butterfly_guy.risk.risk_engine.is_market_open", return_value=True):
        result = await service.attempt_entry()

    assert result is None
    schwab.get_option_chain.assert_not_called()
    event_payloads = [
        call.args[1]
        for call in decision_queries.log_event.await_args_list
        if call.args[0] == "entry_blocked"
    ]
    assert any(
        payload["reason"] == "vix_stale"
        and payload["vix_timestamp"] == stale_vix_ts.isoformat()
        and payload["vix_age_seconds"] >= 600
        and payload["max_vix_age_seconds"] == 300
        for payload in event_payloads
    )


@pytest.mark.asyncio
async def test_live_attempt_entry_blocks_stale_chain_snapshot_before_spot_fetch():
    config = AppConfig(
        execution=ExecutionSettings(
            paper_trading=False,
            allow_live_trading=True,
        ),
        entry=EntrySettings(max_chain_snapshot_age_seconds=120),
    )
    schwab = AsyncMock()
    schwab.get_account_balances.return_value = {"buying_power": 10_000.0}
    risk_engine = AsyncMock()
    risk_engine.can_trade.return_value = (True, "ok")
    chain_queries = MagicMock()
    stale_snapshot = now_eastern() - dt.timedelta(minutes=5)
    chain_queries.get_latest_snapshot_time = AsyncMock(return_value=stale_snapshot)
    decision_queries = MagicMock()
    decision_queries.log_event = AsyncMock()
    decision_queries.entry_walk_admitted = AsyncMock(return_value=False)
    service = TradeService(
        config=config,
        schwab=schwab,
        risk_engine=risk_engine,
        order_manager=AsyncMock(),
        builder=MagicMock(),
        selector=MagicMock(),
        direction_filter=MagicMock(),
        chain_queries=chain_queries,
        trade_queries=MagicMock(),
        candidate_queries=MagicMock(),
        decision_queries=decision_queries,
    )

    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), patch(
        "butterfly_guy.services.trade_service.get_0dte_expiration",
        return_value=dt.date(2026, 6, 25),
    ):
        result = await service.attempt_entry()

    assert result is None
    schwab.get_spot_price.assert_not_called()
    schwab.get_option_chain.assert_not_called()
    assert any(
        call.args[1]["reason"] == "chain_snapshot_stale"
        for call in decision_queries.log_event.await_args_list
    )


@pytest.mark.asyncio
async def test_attempt_entry_does_not_restart_after_terminal_rejection():
    config = AppConfig(
        execution=ExecutionSettings(paper_trading=True, price_ladder_steps=2),
        entry=EntrySettings(strike_selection_method="TARGET_COST"),
    )
    schwab = AsyncMock()
    schwab.get_spot_price.return_value = 6000.0
    schwab.get_option_chain.return_value = {}
    risk_engine = AsyncMock()
    risk_engine.can_trade.return_value = (True, "ok")
    order_manager = AsyncMock()
    order_manager.execute_single_attempt.side_effect = TerminalOrderError(
        "REJECTED", "ORD1"
    )
    chain_queries = MagicMock()
    chain_queries.db.pool.fetchrow = AsyncMock(return_value=None)
    candidate_queries = MagicMock()
    candidate_queries.bulk_insert = AsyncMock()
    decision_queries = MagicMock()
    decision_queries.log_event = AsyncMock()
    best = MagicMock()
    best.direction = "CALL"
    best.wing_width = 10
    best.center_strike = 6000.0
    best.lower_strike = 5990.0
    best.upper_strike = 6010.0
    best.cost = 1.0
    best.ask = 1.1
    best.max_profit = 9.0
    best.reward_risk = 9.0
    best.lower_be = 5991.0
    best.upper_be = 6009.0
    best.distance_from_spot = 0.0
    best.spot_price = 6000.0
    selection = EntrySelectionResult(
        candidate=best,
        candidates=(best,),
        active_widths=(10,),
        active_sigmas=(None,),
        per_width_bests=(best,),
        selection_method="TARGET_COST",
    )
    service = TradeService(
        config=config,
        schwab=schwab,
        risk_engine=risk_engine,
        order_manager=order_manager,
        builder=MagicMock(),
        selector=MagicMock(),
        direction_filter=MagicMock(get_direction=MagicMock(return_value="CALL")),
        chain_queries=chain_queries,
        trade_queries=MagicMock(),
        candidate_queries=candidate_queries,
        decision_queries=decision_queries,
    )
    service._previous_close = AsyncMock(return_value=5990.0)
    service._session_open_price = AsyncMock(return_value=6000.0)
    service._parse_chain_to_quotes = MagicMock(return_value=[MagicMock()])
    service._entry_selection_parity_report = AsyncMock(return_value={})

    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch(
             "butterfly_guy.services.trade_service.select_entry_candidate",
             return_value=selection,
         ), pytest.raises(TerminalOrderError, match="REJECTED"):
        await service.attempt_entry()

    order_manager.execute_single_attempt.assert_awaited_once_with(best, 1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        TerminalOrderError("REJECTED", "not-placed"),
        EntryOrderReplacedError("operator replaced bot entry order"),
        IntentPersistenceError("rejected at submit, not recorded"),
    ],
    ids=["rejected", "replaced", "unrecorded-rejection"],
)
async def test_live_entry_safety_error_releases_the_lock_without_another_step(error):
    config = AppConfig(
        execution=ExecutionSettings(
            paper_trading=False, allow_live_trading=True, price_ladder_steps=3,
        ),
        entry=EntrySettings(strike_selection_method="TARGET_COST"),
    )
    schwab = AsyncMock()
    schwab.get_account_balances.return_value = {"buying_power": 10_000.0}
    schwab.get_spot_price.return_value = 6000.0
    schwab.get_option_chain.return_value = {}
    risk_engine = AsyncMock()
    risk_engine.can_trade.return_value = (True, "ok")
    order_manager = AsyncMock()
    order_manager.execute_single_attempt.side_effect = error
    chain_queries = MagicMock()
    chain_queries.db.pool.fetchrow = AsyncMock(return_value=None)
    best = MagicMock(
        direction="CALL", wing_width=10, center_strike=6000.0, lower_strike=5990.0,
        upper_strike=6010.0, cost=1.0, ask=1.0, max_profit=9.0, reward_risk=9.0,
        lower_be=5991.0, upper_be=6009.0, distance_from_spot=0.0, spot_price=6000.0,
    )
    selection = EntrySelectionResult(
        candidate=best, candidates=(best,), active_widths=(10,), active_sigmas=(None,),
        per_width_bests=(best,), selection_method="TARGET_COST",
    )
    service = TradeService(
        config=config, schwab=schwab, risk_engine=risk_engine, order_manager=order_manager,
        builder=MagicMock(), selector=MagicMock(),
        direction_filter=MagicMock(get_direction=MagicMock(return_value="CALL")),
        chain_queries=chain_queries, trade_queries=MagicMock(),
        candidate_queries=MagicMock(bulk_insert=AsyncMock()),
        decision_queries=MagicMock(
            log_event=AsyncMock(), entry_walk_admitted=AsyncMock(return_value=False),
        ),
    )
    service._live_chain_snapshot_fresh = AsyncMock(return_value=True)
    service._previous_close = AsyncMock(return_value=5990.0)
    service._session_open_price = AsyncMock(return_value=6000.0)
    service._parse_chain_to_quotes = MagicMock(return_value=[MagicMock()])
    service._entry_selection_parity_report = AsyncMock(return_value={})
    service._acquire_entry_lock = AsyncMock(return_value=(MagicMock(), "lock"))
    service._release_entry_lock = AsyncMock()

    with patch("butterfly_guy.services.trade_service.now_eastern",
               return_value=dt.datetime(2026, 7, 14, 14, 0, tzinfo=dt.timezone.utc)), \
         patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch(
             "butterfly_guy.services.trade_service.get_0dte_expiration",
             return_value=dt.date(2026, 7, 14),
         ), patch(
             "butterfly_guy.services.trade_service.select_entry_candidate",
             return_value=selection,
         ), pytest.raises(type(error)):
        await service.attempt_entry()

    order_manager.execute_single_attempt.assert_awaited_once()
    service._release_entry_lock.assert_awaited_once()


def _filled_live_entry() -> SimpleNamespace:
    """A live TradeService whose single entry attempt fills (trade 99, intent 42)."""
    config = AppConfig(
        execution=ExecutionSettings(
            paper_trading=False,
            allow_live_trading=True,
            price_ladder_steps=1,
        ),
        entry=EntrySettings(strike_selection_method="TARGET_COST"),
    )
    schwab = AsyncMock()
    schwab.get_account_balances.return_value = {"buying_power": 10_000.0}
    schwab.get_spot_price.return_value = 6000.0
    schwab.get_option_chain.return_value = {}
    risk_engine = AsyncMock()
    risk_engine.can_trade.return_value = (True, "ok")
    order_manager = AsyncMock()
    order_manager.execute_single_attempt.return_value = {
        "fill_price": 1.0,
        "fill_time": dt.datetime(2026, 7, 14, 14, 0, tzinfo=dt.timezone.utc),
        "intent_id": 42,
        "broker_fill_evidence": {"status": "FILLED"},
        "paper_fill_model": "mark_v1",
        "execution_diagnostics": {"estimated_execution_drag": 0.25},
    }
    order_manager.intent_queries = AsyncMock()
    chain_queries = MagicMock()
    chain_queries.db.pool.fetchrow = AsyncMock(return_value=None)
    trade_queries = MagicMock(insert_trade=AsyncMock(return_value=99))
    candidate_queries = MagicMock(bulk_insert=AsyncMock())
    decision_queries = MagicMock(
        log_event=AsyncMock(), entry_walk_admitted=AsyncMock(return_value=False),
    )
    best = MagicMock(
        direction="CALL",
        wing_width=10,
        center_strike=6000.0,
        lower_strike=5990.0,
        upper_strike=6010.0,
        cost=1.0,
        ask=1.0,
        max_profit=9.0,
        reward_risk=9.0,
        lower_be=5991.0,
        upper_be=6009.0,
        distance_from_spot=0.0,
        spot_price=6000.0,
        lower_symbol="LOWER",
        center_symbol="CENTER",
        upper_symbol="UPPER",
    )
    selection = EntrySelectionResult(
        candidate=best,
        candidates=(best,),
        active_widths=(10,),
        active_sigmas=(None,),
        per_width_bests=(best,),
        selection_method="TARGET_COST",
    )
    service = TradeService(
        config=config,
        schwab=schwab,
        risk_engine=risk_engine,
        order_manager=order_manager,
        builder=MagicMock(),
        selector=MagicMock(),
        direction_filter=MagicMock(get_direction=MagicMock(return_value="CALL")),
        chain_queries=chain_queries,
        trade_queries=trade_queries,
        candidate_queries=candidate_queries,
        decision_queries=decision_queries,
    )
    service._live_chain_snapshot_fresh = AsyncMock(return_value=True)
    service._previous_close = AsyncMock(return_value=5990.0)
    service._session_open_price = AsyncMock(return_value=6000.0)
    service._parse_chain_to_quotes = MagicMock(return_value=[MagicMock()])
    service._entry_selection_parity_report = AsyncMock(return_value={})
    service._acquire_entry_lock = AsyncMock(return_value=(MagicMock(), "lock"))
    service._release_entry_lock = AsyncMock()
    return SimpleNamespace(
        service=service,
        risk_engine=risk_engine,
        order_manager=order_manager,
        trade_queries=trade_queries,
        decision_queries=decision_queries,
        selection=selection,
        best=best,
    )


@contextmanager
def _patch_filled_entry(selection: EntrySelectionResult):
    with patch(
        "butterfly_guy.services.trade_service.now_eastern",
        return_value=dt.datetime(2026, 7, 14, 14, 0, tzinfo=dt.timezone.utc),
    ), patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), patch(
        "butterfly_guy.services.trade_service.get_0dte_expiration",
        return_value=dt.date(2026, 7, 14),
    ), patch(
        "butterfly_guy.services.trade_service.select_entry_candidate",
        return_value=selection,
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["trade", "intent", "risk"])
async def test_filled_entry_persistence_failure_stops_for_reconciliation(
    failure_point,
):
    f = _filled_live_entry()
    if failure_point == "trade":
        f.trade_queries.insert_trade.side_effect = RuntimeError("db unavailable")
    elif failure_point == "intent":
        f.order_manager.intent_queries.link_trade.side_effect = RuntimeError(
            "intent unavailable"
        )
    else:
        f.risk_engine.record_trade.side_effect = RuntimeError("risk unavailable")

    with _patch_filled_entry(f.selection), pytest.raises(
        AmbiguousOrderError, match="broker fill was not fully persisted"
    ):
        await f.service.attempt_entry()

    f.order_manager.execute_single_attempt.assert_awaited_once()
    inserted = f.trade_queries.insert_trade.await_args.args[0]
    assert inserted["metadata"]["paper_fill_model"] == "mark_v1"
    assert inserted["metadata"]["entry_execution_diagnostics"] == {
        "estimated_execution_drag": 0.25
    }
    f.service._release_entry_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_paper_fill_at_width_cap_is_not_rejected_for_embedded_fees():
    """An ask_entry_v1 fill at the 1.00 cap books 1.05 with fees; the cap is on 1.00."""
    f = _filled_live_entry()
    f.order_manager.execute_single_attempt.return_value = {
        **f.order_manager.execute_single_attempt.return_value,
        "fill_price": 1.05,
        "fill_price_before_fees": 1.0,
        "paper_fill_model": "ask_entry_v1",
    }

    with _patch_filled_entry(f.selection):
        await f.service.attempt_entry()

    inserted = f.trade_queries.insert_trade.await_args.args[0]
    assert inserted["entry_price"] == 1.05


@pytest.mark.asyncio
async def test_paper_spx_wide_fly_passes_at_most_four_points_to_order_manager():
    f = _filled_live_entry()
    f.service.config.execution = ExecutionSettings(
        paper_trading=True, paper_max_entry_debit=4.0, price_ladder_steps=1,
    )
    f.service.config.strategy.max_cost_per_width[50] = 5.0
    f.best.wing_width = 50
    f.best.ask = 4.90
    f.best.cost = 4.80
    f.order_manager.execute_single_attempt.return_value = None

    with _patch_filled_entry(f.selection):
        assert await f.service.attempt_entry() is None

    f.order_manager.execute_single_attempt.assert_awaited_once_with(f.best, 4.00)
    f.trade_queries.insert_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_test_fly_above_the_live_debit_cap_stops_before_any_order():
    """12-11: a 4.45-mid 50-wide fly walked 8 silent no-op steps per scan; stop and say why."""
    f = _filled_live_entry()
    f.service.config.execution = ExecutionSettings(
        paper_trading=False, allow_live_trading=True, price_ladder_steps=4,
        entry_pricing="mid_walk", live_test_date=dt.date(2026, 12, 11),
    )
    f.service.config.strategy.max_cost_per_width[50] = 5.0
    f.best.wing_width = 50
    f.best.cost = 4.45
    f.best.ask = 4.80

    with _patch_filled_entry(f.selection), patch(
        "butterfly_guy.services.trade_service.session_date",
        return_value=dt.date(2026, 12, 11),
    ):
        assert await f.service.attempt_entry() is None

    f.order_manager.execute_single_attempt.assert_not_awaited()
    f.service._acquire_entry_lock.assert_not_awaited()
    events = {c.args[0]: c.args[1] for c in f.decision_queries.log_event.await_args_list}
    assert "entry_step_unfilled" not in events
    blocked = events["entry_blocked_live_debit_cap"]
    assert (blocked["limit"], blocked["live_test_max_debit"], blocked["step"]) == (4.45, 4.0, 0)
    assert len(events["entry_exhausted"]["entry_attempts"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["trade", "intent", "risk"])
async def test_unlock_failure_never_masks_the_persistence_halt(failure_point):
    """Codex review of #103: a failing unlock must not turn the halt into a retry."""
    f = _filled_live_entry()
    f.service._release_entry_lock.side_effect = RuntimeError("unlock failed")
    if failure_point == "trade":
        f.trade_queries.insert_trade.side_effect = RuntimeError("db unavailable")
    elif failure_point == "intent":
        f.order_manager.intent_queries.link_trade.side_effect = RuntimeError("intent")
    else:
        f.risk_engine.record_trade.side_effect = RuntimeError("risk unavailable")

    with _patch_filled_entry(f.selection), pytest.raises(
        AmbiguousOrderError, match="broker fill was not fully persisted"
    ):
        await f.service.attempt_entry()

    f.service._release_entry_lock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [AmbiguousOrderError("order state unknown"), TerminalOrderError("REJECTED", "rejected")],
)
async def test_unlock_failure_never_masks_an_order_safety_error(error):
    f = _filled_live_entry()
    f.order_manager.execute_single_attempt.side_effect = error
    f.service._release_entry_lock.side_effect = RuntimeError("unlock failed")

    with _patch_filled_entry(f.selection), pytest.raises(type(error)):
        await f.service.attempt_entry()

    f.trade_queries.insert_trade.assert_not_awaited()


def _lock_service(release_error: Exception | None, detached: bool = False):
    conn = MagicMock(execute=AsyncMock())
    if detached:  # asyncpg already terminated and freed it; its proxy now refuses calls
        conn.is_closed.side_effect = asyncpg.InterfaceError("released back to the pool")
    else:
        conn.is_closed.return_value = False
    pool = MagicMock(release=AsyncMock(side_effect=release_error))
    service = TradeService.__new__(TradeService)
    service.trade_queries = SimpleNamespace(db=SimpleNamespace(pool=pool))
    return service, conn


@pytest.mark.asyncio
async def test_a_release_that_never_returns_the_lease_terminates_the_connection():
    """Codex review of 2a0f9b0: a leaked lease would hang pool.close() at shutdown."""
    service, conn = _lock_service(asyncpg.InterfaceError("release failed"))

    await service._release_entry_lock_quietly((conn, "lock"), trade_id=99)

    conn.terminate.assert_called_once_with()


@pytest.mark.asyncio
async def test_a_failed_release_still_raises_before_any_order():
    service, conn = _lock_service(RuntimeError("release failed"))

    with pytest.raises(RuntimeError, match="release failed"):
        await service._release_entry_lock(conn, "lock")

    conn.terminate.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "release_error, detached",
    [(None, False), (ConnectionResetError("reset failed"), True)],
    ids=["released", "reset_failure_already_freed"],
)
async def test_a_returned_lease_is_never_terminated_again(release_error, detached):
    service, conn = _lock_service(release_error, detached=detached)

    await service._release_entry_lock_quietly((conn, "lock"), trade_id=99)

    conn.terminate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_point", ["trade_entered", "entry_ladder_trace", "lock_release", "metrics"]
)
async def test_post_fill_telemetry_failure_still_hands_the_trade_to_the_monitor(
    failure_point,
):
    """Review 2026-11-20 finding 1: optional work after a persisted fill never strands it."""
    f = _filled_live_entry()

    async def event(event_type, *args, **kwargs):
        if event_type == failure_point:
            raise RuntimeError("post-fill audit unavailable")

    f.decision_queries.log_event.side_effect = event
    if failure_point == "lock_release":
        f.service._release_entry_lock.side_effect = RuntimeError("connection lost")
    metrics = MagicMock()
    metrics.labels.side_effect = RuntimeError("metrics broken")

    with _patch_filled_entry(f.selection), patch(
        "butterfly_guy.services.trade_service.trades_active",
        new=metrics if failure_point == "metrics" else MagicMock(),
    ):
        result = await f.service.attempt_entry()

    assert result is not None
    record, candidate = result
    assert record.trade_id == 99 and candidate is f.best
    assert record.entry_price == 1.0 and record.center_symbol == "CENTER"
    f.trade_queries.insert_trade.assert_awaited_once()
    f.order_manager.intent_queries.link_trade.assert_awaited_once_with(42, 99)
    f.risk_engine.record_trade.assert_awaited_once()
    f.service._release_entry_lock.assert_awaited_once()
    await f.service.wait_for_background_tasks()
    # Each audit event is attempted independently of the other.
    events = [c.args[0] for c in f.decision_queries.log_event.await_args_list]
    assert "trade_entered" in events and "entry_ladder_trace" in events


@pytest.mark.asyncio
async def test_post_fill_audit_failure_starts_the_position_monitor(monkeypatch):
    """The reviewed path end to end: a failing trade_entered audit still gets monitored."""
    import asyncio

    from butterfly_guy.scripts.run_live import entry_loop

    f = _filled_live_entry()

    async def event(event_type, *args, **kwargs):
        if event_type == "trade_entered":
            raise RuntimeError("post-fill audit unavailable")

    f.decision_queries.log_event.side_effect = event
    monitored = asyncio.Event()
    position_service = MagicMock(config=f.service.config)

    async def monitor_loop(trade, candidate, **kwargs):
        assert trade.trade_id == 99 and candidate is f.best
        monitored.set()
        await asyncio.Event().wait()

    position_service.monitor_loop = monitor_loop
    critical = MagicMock(notify_critical=AsyncMock())
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    with _patch_filled_entry(f.selection):
        loop = asyncio.create_task(
            entry_loop(f.service, position_service, critical_notifier=critical)
        )
        await asyncio.wait_for(monitored.wait(), timeout=2)
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

    f.order_manager.execute_single_attempt.assert_awaited_once()
    critical.notify_critical.assert_not_awaited()


def _prev_close_service(fetchrow: AsyncMock) -> tuple[TradeService, MagicMock]:
    risk_engine = AsyncMock()
    risk_engine.can_trade.return_value = (True, "ok")
    schwab = AsyncMock()
    schwab.get_spot_price.return_value = 6000.0
    chain_queries = MagicMock()
    chain_queries.db.pool.fetchrow = fetchrow
    decision_queries = MagicMock(log_event=AsyncMock())
    direction_filter = MagicMock()
    direction_filter.get_direction.return_value = "CALL"
    service = TradeService(
        config=AppConfig(),
        schwab=schwab,
        risk_engine=risk_engine,
        order_manager=AsyncMock(),
        builder=MagicMock(),
        selector=MagicMock(),
        direction_filter=direction_filter,
        chain_queries=chain_queries,
        trade_queries=MagicMock(),
        candidate_queries=MagicMock(),
        decision_queries=decision_queries,
    )
    service._session_open_price = AsyncMock(return_value=6001.0)
    return service, decision_queries


async def _attempt_on(service: TradeService, trade_date: dt.date):
    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.session_date", return_value=trade_date):
        return await service.attempt_entry()


def _blocked_payloads(decision_queries: MagicMock) -> list[dict]:
    return [
        call.args[1]
        for call in decision_queries.log_event.await_args_list
        if call.args[0] == "entry_blocked"
    ]


@pytest.mark.asyncio
async def test_attempt_entry_blocks_when_prev_close_query_fails():
    service, decision_queries = _prev_close_service(
        AsyncMock(side_effect=RuntimeError("db down"))
    )

    assert await _attempt_on(service, dt.date(2026, 9, 24)) is None

    payloads = _blocked_payloads(decision_queries)
    assert [p["reason"] for p in payloads] == ["prev_close_unavailable"]
    assert payloads[0]["error"] == "db down"
    service.direction_filter.get_direction.assert_not_called()


@pytest.mark.asyncio
async def test_attempt_entry_blocks_when_prev_close_missing():
    service, decision_queries = _prev_close_service(AsyncMock(return_value=None))

    assert await _attempt_on(service, dt.date(2026, 9, 24)) is None

    assert [p["reason"] for p in _blocked_payloads(decision_queries)] == [
        "prev_close_unavailable"
    ]
    service.direction_filter.get_direction.assert_not_called()


@pytest.mark.asyncio
async def test_attempt_entry_blocks_when_prev_close_is_stale():
    service, decision_queries = _prev_close_service(
        AsyncMock(return_value={"date": dt.date(2026, 9, 22), "close": 5990.0})
    )

    assert await _attempt_on(service, dt.date(2026, 9, 24)) is None

    assert _blocked_payloads(decision_queries) == [
        {
            "reason": "prev_close_stale",
            "prev_close_date": "2026-09-22",
            "expected_date": "2026-09-23",
        }
    ]
    service.direction_filter.get_direction.assert_not_called()


@pytest.mark.asyncio
async def test_previous_close_queries_before_eastern_session_date():
    fetchrow = AsyncMock(return_value={"date": dt.date(2026, 9, 25), "close": 5990.0})
    service, decision_queries = _prev_close_service(fetchrow)

    close = await service._previous_close("SPX", dt.date(2026, 9, 28))

    assert close == 5990.0
    assert fetchrow.await_args.args[1:] == ("SPX", dt.date(2026, 9, 28))
    assert "CURRENT_DATE" not in fetchrow.await_args.args[0]
    decision_queries.log_event.assert_not_awaited()


def _bid_quote(strike: float, bid: float) -> OptionQuote:
    return OptionQuote(
        symbol=f"SPXW C{strike}", underlying="SPX", expiration=dt.date(2026, 9, 28),
        strike=strike, option_type="CALL", bid=bid, ask=bid + 0.1, mark=bid + 0.05,
    )


@pytest.mark.parametrize(
    ("paper_trading", "require_bids", "expected_strikes"),
    [
        (False, True, [6000.0, 6010.0]),
        (True, True, [6000.0, 6005.0, 6010.0]),
        (False, False, [6000.0, 6005.0, 6010.0]),
    ],
)
def test_zero_bid_legs_are_dropped_only_live_with_the_flag_on(
    paper_trading, require_bids, expected_strikes
):
    service = TradeService.__new__(TradeService)
    service.config = AppConfig(
        execution=ExecutionSettings(paper_trading=paper_trading),
        entry=EntrySettings(live_require_leg_bids=require_bids),
    )
    quotes = [_bid_quote(6000.0, 1.20), _bid_quote(6005.0, 0.0), _bid_quote(6010.0, 0.05)]

    kept = service._live_selectable_quotes(quotes)

    assert [q.strike for q in kept] == expected_strikes


def test_live_require_leg_bids_defaults_off():
    assert EntrySettings().live_require_leg_bids is False


def _put(strike: float, bid: float, ask: float) -> OptionQuote:
    return OptionQuote(
        symbol=f"SPXW P{strike:.0f}", underlying="SPX", expiration=dt.date(2026, 12, 7),
        strike=strike, option_type="PUT", bid=bid, ask=ask, mark=round((bid + ask) / 2, 4),
    )


def _walk_service(quotes_by_call, selections, *, timeout=120):
    config = AppConfig(
        execution=ExecutionSettings(
            paper_trading=True, price_ladder_steps=4, entry_pricing="mid_walk",
            entry_walk_interval_seconds=15, entry_walk_timeout_seconds=timeout,
        ),
        strategy=StrategySettings(max_cost_per_width={10: 1.0, 20: 2.0, 30: 3.0, 40: 4.0}),
        entry=EntrySettings(strike_selection_method="TARGET_COST"),
    )
    schwab = AsyncMock()
    schwab.get_spot_price.return_value = 7373.0
    schwab.get_option_chain.return_value = {}
    order_manager = AsyncMock()
    order_manager.execute_single_attempt.return_value = None
    chain_queries = MagicMock()
    chain_queries.db.pool.fetchrow = AsyncMock(return_value=None)
    decision_queries = MagicMock(log_event=AsyncMock())
    service = TradeService(
        config=config, schwab=schwab,
        risk_engine=AsyncMock(can_trade=AsyncMock(return_value=(True, "ok"))),
        order_manager=order_manager,
        builder=MagicMock(), selector=MagicMock(),
        direction_filter=MagicMock(get_direction=MagicMock(return_value="PUT")),
        chain_queries=chain_queries, trade_queries=MagicMock(),
        candidate_queries=MagicMock(bulk_insert=AsyncMock()),
        decision_queries=decision_queries,
    )
    service._previous_close = AsyncMock(return_value=7400.0)
    service._session_open_price = AsyncMock(return_value=7373.0)
    service._parse_chain_to_quotes = MagicMock(side_effect=quotes_by_call)
    service._entry_selection_parity_report = AsyncMock(return_value={})
    results = [
        EntrySelectionResult(
            candidate=c, candidates=(c,), active_widths=(30, 40), active_sigmas=(None,),
            per_width_bests=(c,), selection_method="TARGET_COST",
        )
        for c in selections
    ]
    return service, order_manager, decision_queries, results


def _fly(center: float, width: int, quotes: list[OptionQuote]) -> ButterflyCandidate:
    from butterfly_guy.services.trade_service import _reprice_locked_fly

    stub = ButterflyCandidate(
        direction="PUT", wing_width=width, center_strike=center,
        lower_strike=center - width, upper_strike=center + width, cost=0.0,
        max_profit=0.0, reward_risk=0.0, lower_be=0.0, upper_be=0.0,
        distance_from_spot=0.0, spot_price=7373.0,
    )
    fly = _reprice_locked_fly(stub, quotes, 7373.0)
    assert fly is not None
    return fly


# Fly 7260/7300/7340: mark 3.65, ask 3.90, bid 3.40.
WALK_QUOTES = [_put(7260, 1.0, 1.1), _put(7300, 4.0, 4.1), _put(7340, 10.6, 10.8),
               _put(7285, 2.0, 2.1), _put(7315, 5.0, 5.1), _put(7345, 11.0, 11.2)]


@pytest.mark.asyncio
async def test_mid_walk_entry_locks_the_step0_fly_and_walks_mid_to_ask():
    locked = _fly(7300, 40, WALK_QUOTES)
    other = _fly(7315, 30, WALK_QUOTES)  # later re-scans pick a different fly
    assert (locked.cost, locked.ask) == (3.65, 3.9)
    service, om, decisions, results = _walk_service(
        [WALK_QUOTES] * 8, [locked] + [other] * 7,
    )
    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.select_entry_candidate",
               side_effect=results):
        assert await service.attempt_entry() is None

    calls = om.execute_single_attempt.await_args_list
    assert [c.args[1] for c in calls] == [3.65, 3.70, 3.80, 3.90, 3.90, 3.90, 3.90, 3.90]
    assert {(c.args[0].center_strike, c.args[0].wing_width) for c in calls} == {(7300, 40)}
    assert all(c.kwargs == {"wait_seconds": 15} for c in calls)
    exhausted = next(c.args[1] for c in decisions.log_event.await_args_list
                     if c.args[0] == "entry_exhausted")
    attempts = exhausted["entry_attempts"]
    assert attempts[0]["bid"] == 3.4 and attempts[0]["locked"] is False
    assert all(a["locked"] and a["entry_pricing"] == "mid_walk" for a in attempts[1:])


@pytest.mark.asyncio
async def test_mid_walk_entry_reprices_the_locked_fly_from_each_chain():
    moved = [_put(7260, 1.0, 1.1), _put(7300, 3.9, 4.0), _put(7340, 10.6, 10.8)]  # ask 4.10
    locked = _fly(7300, 40, WALK_QUOTES)
    service, om, _, results = _walk_service(
        [WALK_QUOTES, moved, moved, moved], [locked] * 4, timeout=60,
    )
    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.select_entry_candidate",
               side_effect=results):
        await service.attempt_entry()

    # Mark 3.85 / ask 4.10 after step 0: 3.93 -> 3.90, then 4.02 and 4.10 cap at 4.00.
    limits = [c.args[1] for c in om.execute_single_attempt.await_args_list]
    assert limits == [3.65, 3.90, 4.00, 4.00]


@pytest.mark.asyncio
async def test_mid_walk_entry_stops_at_the_walk_timeout():
    locked = _fly(7300, 40, WALK_QUOTES)
    service, om, decisions, results = _walk_service([WALK_QUOTES] * 8, [locked] * 8)
    clock = iter(range(0, 1000, 50))
    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.select_entry_candidate",
               side_effect=results), \
         patch("butterfly_guy.services.trade_service.monotonic", lambda: next(clock)):
        await service.attempt_entry()

    # Started at 0; steps start at 50 and 100; at 150 the 120 s walk is over.
    assert om.execute_single_attempt.await_count == 3
    assert any(c.args[0] == "entry_exhausted" for c in decisions.log_event.await_args_list)


@pytest.mark.asyncio
async def test_mid_walk_entry_stops_when_the_locked_fly_loses_a_leg():
    locked = _fly(7300, 40, WALK_QUOTES)
    service, om, decisions, results = _walk_service(
        [WALK_QUOTES, WALK_QUOTES[:2]], [locked] * 2,
    )
    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.select_entry_candidate",
               side_effect=results):
        assert await service.attempt_entry() is None

    assert om.execute_single_attempt.await_count == 1
    assert any(c.args[0] == "entry_walk_fly_unpriceable"
               for c in decisions.log_event.await_args_list)


@pytest.mark.asyncio
async def test_entry_chain_capture_runs_when_record_live_execution_enabled():
    # Fly 7260/7300/7340: mark 3.65, ask 3.90; live_test_max_debit=3.50 triggers debit cap.
    locked = _fly(7300, 40, WALK_QUOTES)
    test_day = dt.date(2026, 12, 7)
    service, om, decisions, results = _walk_service([WALK_QUOTES], [locked], timeout=60)
    service.config.execution.paper_trading = False
    service.config.execution.entry_pricing = "ask"
    service.config.execution.live_test_date = test_day
    service.config.execution.live_test_max_debit = 3.5
    service.config.execution.record_live_execution = True
    service.schwab.get_option_chain.return_value = {"sentinel": "raw_chain"}
    service.schwab.get_account_balances = AsyncMock(return_value={"buying_power": 20000.0})
    service.decision_queries.entry_walk_admitted = AsyncMock(return_value=False)
    service._live_chain_snapshot_fresh = AsyncMock(return_value=True)

    with patch("butterfly_guy.services.trade_service.session_date", return_value=test_day), \
         patch("butterfly_guy.services.trade_service.get_0dte_expiration", return_value=test_day), \
         patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.select_entry_candidate",
               side_effect=results), \
         patch("butterfly_guy.services.trade_service.save_entry_chain_snapshot") as capture:
        assert await service.attempt_entry() is None
        await service.wait_for_background_tasks()

    capture.assert_called_once()
    kwargs = capture.call_args.kwargs
    assert kwargs["chain_data"] == {"sentinel": "raw_chain"}
    assert kwargs["step"] == 0
    assert kwargs["entry_pricing"] == "ask"
    assert kwargs["spot"] == 7373.0
    om.execute_single_attempt.assert_not_awaited()
    assert any(c.args[0] == "entry_blocked_live_debit_cap"
               for c in decisions.log_event.await_args_list)


@pytest.mark.asyncio
async def test_entry_chain_capture_skipped_when_disabled_and_swallows_oserror():
    locked = _fly(7300, 40, WALK_QUOTES)
    service, _, _, results = _walk_service([WALK_QUOTES] * 4, [locked] * 4, timeout=15)
    service.config.execution.record_live_execution = False

    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.select_entry_candidate",
               side_effect=results), \
         patch("butterfly_guy.services.trade_service.save_entry_chain_snapshot") as capture:
        await service.attempt_entry()
        await service.wait_for_background_tasks()

    capture.assert_not_called()

    service2, om2, _, results2 = _walk_service([WALK_QUOTES] * 4, [locked] * 4, timeout=15)
    service2.config.execution.record_live_execution = True

    with patch("butterfly_guy.services.trade_service.time_in_window", return_value=True), \
         patch("butterfly_guy.services.trade_service.select_entry_candidate",
               side_effect=results2), \
         patch(
             "butterfly_guy.services.trade_service.save_entry_chain_snapshot",
             side_effect=OSError("disk full"),
         ) as failing_capture:
        await service2.attempt_entry()
        await service2.wait_for_background_tasks()

    assert failing_capture.call_count >= 1
    assert om2.execute_single_attempt.await_count >= 1


@pytest.mark.asyncio
async def test_filled_entry_preserves_entry_broker_fill_evidence():
    f = _filled_live_entry()
    with _patch_filled_entry(f.selection):
        trade = await f.service.attempt_entry()
    assert trade is not None
    metadata = f.trade_queries.insert_trade.await_args.args[0]["metadata"]
    assert metadata["broker_fill_evidence"] == {"status": "FILLED"}
    assert metadata["entry_broker_fill_evidence"] == {"status": "FILLED"}
