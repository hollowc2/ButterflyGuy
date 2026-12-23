"""Regression coverage for incomplete held-position market data."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butterfly_guy.core.config import PositionDataSettings, ProfitManagementSettings
from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.providers import GatewayAuthoritativeMarketDataProvider
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote, TradeRecord
from butterfly_guy.execution.order_manager import (
    AmbiguousOrderError,
    BrokerStateUnknownError,
    OperatorExitTakeoverError,
)
from butterfly_guy.position.position_manager import PositionManager
from butterfly_guy.services.position_service import PositionService

EXPIRATION = dt.date(2026, 9, 10)
TRADE_282_EXPIRATION = dt.date(2026, 9, 11)
HELD_STRIKES = (746.0, 751.0, 756.0)


def _gateway_contract(
    option_type: str,
    strike: float,
    mark: float,
    *,
    age_seconds: float = 0.2,
    stale: bool = False,
) -> SimpleNamespace:
    option_code = "C" if option_type == "CALL" else "P"
    return SimpleNamespace(
        option_type=option_type,
        symbol=f"XSP   260911{option_code}{int(strike * 1000):08d}",
        expiration=TRADE_282_EXPIRATION,
        strike=strike,
        bid=max(0.0, mark - 0.01),
        ask=mark + 0.01,
        mark=mark,
        last=mark,
        total_volume=0,
        open_interest=0,
        volatility=0.2,
        delta=0.0,
        gamma=0.0,
        theta=0.0,
        vega=0.0,
        bid_size=0,
        ask_size=0,
        rho=0.0,
        intrinsic_value=0.0,
        time_value=mark,
        in_the_money=False,
        days_to_expiration=0,
        multiplier=100.0,
        theoretical_option_value=mark,
        stale=stale,
        age_seconds=age_seconds,
        data_quality_flags=("stale",) if stale else (),
    )


def _trade_282_candidate() -> ButterflyCandidate:
    return ButterflyCandidate(
        direction="CALL",
        wing_width=4,
        center_strike=774.0,
        lower_strike=770.0,
        upper_strike=778.0,
        cost=0.24,
        max_profit=3.76,
        reward_risk=15.67,
        lower_be=770.24,
        upper_be=777.76,
        distance_from_spot=0.0,
        spot_price=774.0,
    )


def _candidate() -> ButterflyCandidate:
    return ButterflyCandidate(
        direction="PUT",
        wing_width=5,
        center_strike=751.0,
        lower_strike=746.0,
        upper_strike=756.0,
        cost=0.50,
        max_profit=4.50,
        reward_risk=9.0,
        lower_be=746.50,
        upper_be=755.50,
        distance_from_spot=5.0,
        spot_price=756.0,
    )


def _quotes() -> dict[float, OptionQuote]:
    marks = {746.0: 1.10, 751.0: 0.55, 756.0: 0.40}
    return {
        strike: OptionQuote(
            symbol=f"XSPW  260910P00{int(strike * 1000):08d}",
            underlying="XSP",
            expiration=EXPIRATION,
            strike=strike,
            option_type="PUT",
            bid=mark - 0.05,
            ask=mark + 0.05,
            mark=mark,
        )
        for strike, mark in marks.items()
    }


def _service(observations: list[dict[float, OptionQuote]]) -> PositionService:
    service = PositionService.__new__(PositionService)
    service.config = MagicMock()
    service.config.strategy.underlying = "XSP"
    service.market_data = AsyncMock()
    service._extract_quotes = MagicMock(side_effect=observations)
    service.position_manager = PositionManager("XSP", ProfitManagementSettings())
    service.state_machine = MagicMock()
    service.state_machine.evaluate.side_effect = lambda state: (
        SimpleNamespace(reason="stale_peak_exit", urgency="NORMAL")
        if state.current_value == 0.50
        else None
    )
    service.state_machine.state.name = "INITIAL"
    service.decision_queries = MagicMock(log_event=AsyncMock())
    service.notifier = None
    service.monitoring_leg_queries = None
    service.tent_queries = MagicMock(insert=AsyncMock())
    service.trade_queries = MagicMock(
        update_peak_value=AsyncMock(),
        merge_metadata=AsyncMock(),
        append_metadata_item=AsyncMock(),
    )
    service.order_manager = MagicMock(
        execute_exit=AsyncMock(), bot_order_ids=AsyncMock(return_value=set()),
        exit_stalled_seconds=MagicMock(return_value=0.0),
    )
    service.order_manager.execute_exit.return_value = None
    service.schwab = AsyncMock()
    service._exit_mark_parity_report = AsyncMock(return_value={})
    service._last_persisted_peak = 0.50
    service._last_profit_state = None
    return service


@pytest.mark.asyncio
async def test_trade_282_uses_gateway_held_leg_when_contract_is_not_stale() -> None:
    """A quiet 778 quote is usable when the gateway explicitly says it is fresh."""
    contracts = (
        _gateway_contract("CALL", 770.0, 0.08),
        _gateway_contract("CALL", 774.0, 0.03),
        # Production evidence showed this exact shape: the chain was fresh and
        # the contract was not stale, but its last event was more than 30s old.
        _gateway_contract("CALL", 778.0, 0.01, age_seconds=66.5),
        _gateway_contract("CALL", 760.0, 0.01, age_seconds=120.0, stale=True),
        _gateway_contract("PUT", 774.0, 0.50),
    )
    chain = SimpleNamespace(
        symbol="$XSP",
        expiration=TRADE_282_EXPIRATION,
        underlying_price=774.0,
        call_contract_count=4,
        put_contract_count=1,
        strike_count=4,
        contracts=contracts,
        stale=False,
        age_seconds=3.0,
        data_quality_flags=("stale_contracts_present",),
    )
    gateway = AsyncMock()
    gateway.get_option_chain.side_effect = (
        SimpleNamespace(option_chain=chain),
        asyncio.CancelledError,
    )
    provider = GatewayAuthoritativeMarketDataProvider(
        gateway,
        max_current_age_seconds=30.0,
    )

    service = _service([])
    service.config.execution.live_test_date = None
    service.config.execution.paper_trading = True
    service.market_data = provider
    service._extract_quotes = PositionService._extract_quotes.__get__(
        service,
        PositionService,
    )
    candidate = _trade_282_candidate()
    candidate.lower_symbol, candidate.center_symbol, candidate.upper_symbol = (
        leg.symbol for leg in contracts[:3]
    )
    trade = TradeRecord(
        trade_id=282,
        trade_date=TRADE_282_EXPIRATION,
        entry_price=0.24,
    )

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date",
        return_value=TRADE_282_EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=TRADE_282_EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()
    ), pytest.raises(asyncio.CancelledError):
        await service.monitor_loop(trade, candidate)

    service.state_machine.evaluate.assert_called_once()
    assert service.state_machine.evaluate.call_args.args[0].current_value == 0.03
    service.order_manager.execute_exit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_strike", HELD_STRIKES)
async def test_intermittent_missing_held_leg_degrades_then_recovers_without_broker_write(
    missing_strike: float,
) -> None:
    """Replay valid -> incomplete threshold -> valid for every held leg."""
    set_readiness(None)

    complete = _quotes()
    incomplete = {strike: quote for strike, quote in complete.items() if strike != missing_strike}
    next_strike = HELD_STRIKES[(HELD_STRIKES.index(missing_strike) + 1) % len(HELD_STRIKES)]
    still_incomplete = {
        strike: quote for strike, quote in complete.items() if strike != next_strike
    }
    service = _service(
        [complete, incomplete, incomplete, incomplete, still_incomplete, complete]
    )
    chain_calls = 0

    async def get_option_chain(*_args: object) -> dict:
        nonlocal chain_calls
        chain_calls += 1
        if chain_calls in {5, 6}:
            assert readiness_snapshot() == (False, "market_data_unavailable")
        if chain_calls == 7:
            assert readiness_snapshot() == (True, None)
            raise asyncio.CancelledError
        return {"underlyingPrice": 756.0}

    service.market_data.get_option_chain.side_effect = get_option_chain
    trade = TradeRecord(trade_id=17, trade_date=EXPIRATION, entry_price=0.50)

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()
    ), patch(
        "butterfly_guy.services.position_service.notify_telegram", new=AsyncMock(return_value=True)
    ) as telegram_notify, patch(
        "butterfly_guy.services.position_service.log"
    ) as monitor_log, pytest.raises(
        asyncio.CancelledError
    ):
        await service.monitor_loop(trade, _candidate())

    event_names = [call.args[0] for call in service.decision_queries.log_event.await_args_list]
    assert event_names.count("position_market_data_unavailable") == 1
    assert event_names.count("position_market_data_recovered") == 1
    assert service.state_machine.evaluate.call_count == 2
    service.order_manager.execute_exit.assert_not_awaited()
    assert service.schwab.mock_calls == []
    # Recovery is only announced once it has held; the loop ends before that.
    assert telegram_notify.call_count == 1
    warnings = [c.args[0] for c in monitor_log.warning.call_args_list]
    assert warnings.count("position_market_data_degraded") == 1
    assert monitor_log.error.call_count == 1
    set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fallback,notification_fails", [(False, False), (True, False), (True, True)],
)
async def test_prolonged_outage_reminders_are_rate_limited_and_reset_on_recovery(
    fallback: bool, notification_fails: bool,
) -> None:
    set_readiness(None)
    complete = _quotes()
    incomplete = {k: v for k, v in complete.items() if k != HELD_STRIKES[-1]}
    service = _service([incomplete] * 10 + [complete] + [incomplete] * 3 + [complete])
    service.state_machine.evaluate.side_effect = None
    service.state_machine.evaluate.return_value = None
    service.error_notifier = MagicMock(notify_text=AsyncMock())
    service.config.execution.paper_trading = True
    times = iter([0, 2, 4, 59, 60, 61, 299, 300, 301, 600, 601, 700, 702, 760, 761])
    clock = [0.0]
    helper = SimpleNamespace(
        recover=AsyncMock(return_value=(None, {})), floor_fill=lambda strikes: {},
    )
    calls = 0

    async def get_chain(*_args):
        nonlocal calls
        calls += 1
        try:
            clock[0] = next(times)
        except StopIteration:
            raise asyncio.CancelledError from None
        if fallback:
            service._held_quote_recovery = helper
            helper.recover.return_value = (
                None, {"status": "unusable_quotes"} if calls in {1, 12} else {},
            )
        return {"underlyingPrice": 756.0}

    service.market_data.get_option_chain.side_effect = get_chain
    telegram = AsyncMock(return_value=True)
    if notification_fails:
        # Initial alert succeeds; prolonged alerts must not stop monitoring.
        service.error_notifier.notify_text.side_effect = [None, *([TimeoutError()] * 3), None, None]
        telegram.side_effect = [True] + [TimeoutError()] * 3 + [True, True, True, True]
    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=EXPIRATION),
        patch("butterfly_guy.services.position_service.get_0dte_expiration",
              return_value=EXPIRATION),
        patch("butterfly_guy.services.position_service.monotonic", side_effect=lambda: clock[0]),
        patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()),
        patch("butterfly_guy.services.position_service.notify_telegram", new=telegram),
        pytest.raises(asyncio.CancelledError),
    ):
        await service.monitor_loop(
            TradeRecord(trade_id=17, trade_date=EXPIRATION, entry_price=0.50), _candidate(),
        )
    events = service.decision_queries.log_event.await_args_list
    prolonged = [c.args[1] for c in events
                 if c.args[0] == "position_market_data_outage_prolonged"]
    # The flap at t=700 continues the incident, so no fresh 60s reminder.
    assert [e["outage_seconds"] for e in prolonged] == [60, 300, 600]
    assert {e["targeted_recovery_status"] for e in prolonged} == {
        "unusable_quotes" if fallback else "disabled",
    }
    assert all(e["held_legs"][-1]["strike"] == HELD_STRIKES[-1] for e in prolonged)
    messages = [c.args[0] for c in service.error_notifier.notify_text.await_args_list]
    telegram.assert_not_awaited()
    # The flap at t=700 follows a recovery at t=601 that had not held for 120s, so it is
    # one incident: a single initial alert, three reminders, and no premature "OK".
    assert len(messages) == 4
    assert "suspended for 60s" in messages[1]
    assert not any(m.startswith("OK:") for m in messages)
    assert service.state_machine.evaluate.call_count == 2
    service.order_manager.execute_exit.assert_not_awaited()
    assert service.schwab.mock_calls == []
    assert readiness_snapshot() == (True, None)


@pytest.mark.asyncio
async def test_eod_chart_includes_the_trades_fly_marks() -> None:
    service = PositionService.__new__(PositionService)
    service.market_data = AsyncMock()
    service.market_data.get_intraday_bars.return_value = [{"datetime": 1, "close": 1.0}]
    service.trade_queries = MagicMock(db=MagicMock())
    row = {
        "id": 381,
        "underlying": "SPX",
        "direction": "PUT",
        "lower_strike": 7545,
        "center_strike": 7575,
        "upper_strike": 7605,
        "wing_width": 30,
        "entry_price": 2.81,
        "exit_price": 24.05,
        "entry_time": dt.datetime(2026, 10, 30, 14, 0, tzinfo=dt.timezone.utc),
        "exit_time": dt.datetime(2026, 10, 30, 20, 0, tzinfo=dt.timezone.utc),
        "exit_reason": "cash_settled",
        "metadata": {"entry_spot": 7633.0},
    }
    marks = [object()]
    with (
        patch(
            "butterfly_guy.services.position_service.load_fly_marks",
            new=AsyncMock(return_value=marks),
        ) as load_marks,
        patch(
            "butterfly_guy.services.position_service.summarize_exit_chart",
            return_value=(b"png", True),
        ) as summarize,
    ):
        result = await service._build_exit_chart_from_row(row, full_session=True)

    assert result == (b"png", True)
    load_marks.assert_awaited_once_with(service.trade_queries.db, 381)
    spec = summarize.call_args.args[0]
    assert (spec.trade_id, spec.exit_price) == (381, 24.05)
    assert summarize.call_args.kwargs["marks"] is marks


def _post_exit_service(chains: list) -> PositionService:
    service = PositionService.__new__(PositionService)
    service.config = MagicMock()
    service.config.strategy.underlying = "XSP"
    service.market_data = AsyncMock()
    service.market_data.get_option_chain.side_effect = chains
    service._extract_quotes = MagicMock(return_value=_quotes())
    service.monitoring_leg_queries = MagicMock(insert_post_exit_quotes=AsyncMock())
    service.order_manager = MagicMock(execute_exit=AsyncMock())
    service.schwab = AsyncMock()
    return service


@pytest.mark.asyncio
async def test_post_exit_recording_stores_closed_fly_legs_without_trading() -> None:
    service = _post_exit_service([{"underlyingPrice": 750.5}, {"underlyingPrice": 750.0}])
    trade = TradeRecord(trade_id=415, trade_date=EXPIRATION, entry_price=0.50)
    with patch(
        "butterfly_guy.services.position_service.is_market_open",
        side_effect=[True, True, False],
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration", return_value=EXPIRATION,
    ), patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()):
        await service._post_exit_recording(trade, _candidate(), 2)

    calls = service.monitoring_leg_queries.insert_post_exit_quotes.await_args_list
    assert len(calls) == 2
    first = calls[0].kwargs
    assert first["trade_id"] == 415
    assert [q["strike"] for q in first["quotes"]] == [746.0, 751.0, 756.0]
    assert first["fly_mark"] == pytest.approx(1.10 + 0.40 - 2 * 0.55)
    assert first["spot_price"] == 750.5
    service.order_manager.execute_exit.assert_not_awaited()
    assert not service.schwab.mock_calls


@pytest.mark.asyncio
async def test_post_exit_recording_survives_fetch_errors_and_stops_at_close() -> None:
    service = _post_exit_service([RuntimeError("chain down"), {"underlyingPrice": 750.0}])
    trade = TradeRecord(trade_id=415, trade_date=EXPIRATION, entry_price=0.50)
    with patch(
        "butterfly_guy.services.position_service.is_market_open",
        side_effect=[True, True, False],
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration", return_value=EXPIRATION,
    ), patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()):
        await service._post_exit_recording(trade, _candidate(), 2)

    assert service.monitoring_leg_queries.insert_post_exit_quotes.await_count == 1


@pytest.mark.asyncio
async def test_post_exit_recording_is_not_started_without_leg_queries() -> None:
    service = _post_exit_service([])
    service.monitoring_leg_queries = None
    service._start_post_exit_recording(
        TradeRecord(trade_id=1, trade_date=EXPIRATION, entry_price=0.5), _candidate(), 2,
    )
    assert getattr(service, "_post_exit_task", None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "expected"),
    [(PositionDataSettings(), 2.0), (PositionDataSettings(poll_interval_seconds=3.5), 3.5)],
)
async def test_monitor_sleeps_the_configured_poll_interval(
    settings: PositionDataSettings, expected: float,
) -> None:
    """The default reproduces the former hard-coded 2 s sleep."""
    service = _service([_quotes(), _quotes()])
    service.config.position_data = settings
    service.market_data.get_option_chain.side_effect = (
        {"underlyingPrice": 756.0}, asyncio.CancelledError,
    )
    sleep = AsyncMock()
    trade = TradeRecord(trade_id=17, trade_date=EXPIRATION, entry_price=0.50)

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=sleep
    ), pytest.raises(asyncio.CancelledError):
        await service.monitor_loop(trade, _candidate())

    sleep.assert_awaited_once_with(expected)


def _signal_monitor_service(execute_exit_effect: object) -> PositionService:
    service = _service([_quotes()])
    service.config.position_data = PositionDataSettings()
    service.config.execution.paper_trading = True
    service.config.execution.exit_pricing = "bid_ladder"
    service.config.execution.live_test_date = None
    service.state_machine.evaluate.side_effect = lambda _state: SimpleNamespace(
        reason="drawdown_morning", urgency="HIGH"
    )
    service.monitoring_leg_queries = MagicMock(insert_quotes=AsyncMock())
    service.order_manager.execute_exit.side_effect = execute_exit_effect
    service._close_filled_trade = AsyncMock()
    service._record_exit_metrics = AsyncMock()
    service._start_post_exit_recording = MagicMock()
    service._announce_operator_exit = AsyncMock(return_value=True)
    return service


@pytest.mark.asyncio
async def test_trigger_poll_persisted_when_execute_exit_raises_ambiguous_error() -> None:
    """Reproduces 2026-11-19: a fatal exit error must not drop the triggering quote poll."""
    service = _signal_monitor_service(AmbiguousOrderError("halt"))
    service.market_data.get_option_chain.side_effect = [{"underlyingPrice": 756.0}]
    trade = TradeRecord(trade_id=100000, trade_date=EXPIRATION, entry_price=0.50)

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()
    ), pytest.raises(AmbiguousOrderError):
        await service.monitor_loop(trade, _candidate())

    assert service.monitoring_leg_queries.insert_quotes.await_count == 1
    kwargs = service.monitoring_leg_queries.insert_quotes.await_args.kwargs
    assert kwargs["trade_id"] == 100000
    assert kwargs["fly_mark"] == pytest.approx(0.40)
    assert kwargs["peak_value"] == pytest.approx(0.50)
    assert [q["strike"] for q in kwargs["quotes"]] == [746.0, 751.0, 756.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [BrokerStateUnknownError("timeout"), OperatorExitTakeoverError("manual order")],
)
async def test_trigger_poll_persisted_on_continuable_exit_exceptions(error: Exception) -> None:
    service = _signal_monitor_service(error)
    service.market_data.get_option_chain.side_effect = (
        {"underlyingPrice": 756.0},
        asyncio.CancelledError,
    )
    trade = TradeRecord(trade_id=100001, trade_date=EXPIRATION, entry_price=0.50)

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()
    ), pytest.raises(asyncio.CancelledError):
        await service.monitor_loop(trade, _candidate())

    assert service.monitoring_leg_queries.insert_quotes.await_count == 1


@pytest.mark.asyncio
async def test_trigger_poll_persisted_exactly_once_on_filled_exit() -> None:
    fill = {
        "fill_price": 0.35,
        "fill_time": dt.datetime(2026, 9, 10, 15, 0, tzinfo=dt.timezone.utc),
        "order_id": "SIM-1",
    }
    service = _signal_monitor_service([fill])
    service.market_data.get_option_chain.side_effect = [{"underlyingPrice": 756.0}]
    trade = TradeRecord(trade_id=100002, trade_date=EXPIRATION, entry_price=0.50)

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()
    ):
        await service.monitor_loop(trade, _candidate())

    assert service.monitoring_leg_queries.insert_quotes.await_count == 1
    service._close_filled_trade.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("recovered_peak", "expected_armed"), [(0.50, False), (0.51, True)])
async def test_restart_recovery_arms_strictly_above_entry(
    recovered_peak: float, expected_armed: bool
) -> None:
    service = _signal_monitor_service([None])
    service.market_data.get_option_chain.side_effect = asyncio.CancelledError
    trade = TradeRecord(trade_id=100003, trade_date=EXPIRATION, entry_price=0.50)

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()
    ), pytest.raises(asyncio.CancelledError):
        await service.monitor_loop(trade, _candidate(), recovered_peak=recovered_peak)

    service.state_machine.reset.assert_called_once_with(ever_in_profit=expected_armed)


@pytest.mark.asyncio
async def test_automated_exit_preserves_exit_broker_fill_evidence() -> None:
    exit_evidence = {"order_id": "SIM-EXIT-1", "status": "FILLED"}
    fill = {
        "fill_price": 0.35,
        "fill_time": dt.datetime(2026, 9, 10, 15, 0, tzinfo=dt.timezone.utc),
        "order_id": "SIM-EXIT-1",
        "broker_fill_evidence": exit_evidence,
    }
    service = _signal_monitor_service([fill])
    service.market_data.get_option_chain.side_effect = [{"underlyingPrice": 756.0}]
    trade = TradeRecord(trade_id=100004, trade_date=EXPIRATION, entry_price=0.50)

    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration",
        return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()
    ):
        await service.monitor_loop(trade, _candidate())

    metadata = service._close_filled_trade.await_args.kwargs["metadata"]
    assert metadata["broker_fill_evidence"] == exit_evidence
    assert metadata["exit_broker_fill_evidence"] == exit_evidence


@pytest.mark.asyncio
async def test_manual_close_preserves_exit_broker_fill_evidence() -> None:
    from butterfly_guy.services.position_service import BrokerFill

    exit_evidence = {"order_id": "MAN-1", "status": "FILLED"}
    fill = BrokerFill(
        order_id="MAN-1",
        net_fill_price=0.40,
        execution_time=dt.datetime(2026, 9, 10, 15, 5, tzinfo=dt.timezone.utc),
        requested_quantity=1,
        filled_quantity=1,
        remaining_quantity=0,
        evidence=exit_evidence,
    )
    service = _signal_monitor_service([None])
    service._record_exit_metrics = AsyncMock()
    service._telemetry_failures = {}
    service._telemetry_alerted = set()
    service._telemetry_trade_id = 100005
    trade = TradeRecord(trade_id=100005, trade_date=EXPIRATION, entry_price=0.50)

    await service._record_manual_close(trade, fill, None)

    metadata = service._close_filled_trade.await_args.kwargs["metadata"]
    assert metadata["broker_fill_evidence"] == exit_evidence
    assert metadata["exit_broker_fill_evidence"] == exit_evidence


@pytest.mark.asyncio
async def test_gateway_post_exit_recording_uses_one_row_per_real_receipt() -> None:
    from types import SimpleNamespace

    service = _post_exit_service([])
    receipt = dt.datetime.combine(EXPIRATION, dt.time(19, 0), tzinfo=dt.timezone.utc)
    service.post_exit_market_data = SimpleNamespace(get_option_chain_observed=AsyncMock(
        side_effect=[
            ({"underlyingPrice": 750.5}, SimpleNamespace(gateway_received_at=receipt)),
            ({"underlyingPrice": 750.5}, SimpleNamespace(gateway_received_at=receipt)),
            ({"underlyingPrice": 750.0}, SimpleNamespace(
                gateway_received_at=receipt + dt.timedelta(seconds=8),
            )),
        ]
    ))
    trade = TradeRecord(
        trade_id=415, trade_date=EXPIRATION, entry_price=0.50, exit_time=receipt,
    )
    with patch(
        "butterfly_guy.services.position_service.is_market_open",
        side_effect=[True, True, True, False],
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION,
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration", return_value=EXPIRATION,
    ), patch("butterfly_guy.services.position_service.asyncio.sleep", new=AsyncMock()):
        await service._post_exit_recording(trade, _candidate(), 2)
    calls = service.monitoring_leg_queries.insert_post_exit_quotes.await_args_list
    assert [call.kwargs["ts"] for call in calls] == [
        receipt, receipt + dt.timedelta(seconds=8),
    ]
    service.market_data.get_option_chain.assert_not_awaited()
    service.order_manager.execute_exit.assert_not_awaited()
