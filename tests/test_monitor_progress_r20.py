"""Tests for R20 monitor liveness and progress proof."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butterfly_guy.core.config import ExecutionSettings, ProfitManagementSettings
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote, TradeRecord
from butterfly_guy.execution.order_manager import BrokerFill, LiveSpread, OrderManager
from butterfly_guy.position.position_manager import PositionManager
from butterfly_guy.scripts import run_live as rl
from butterfly_guy.services.position_service import PositionService

TODAY = dt.date(2026, 12, 29)


def _open_trade_row(trade_id: int = 7) -> dict:
    return {
        "id": trade_id,
        "underlying": "SPX",
        "trade_date": TODAY,
        "status": "OPEN",
        "direction": "CALL",
        "lower_strike": 6000.0,
        "center_strike": 6010.0,
        "upper_strike": 6020.0,
        "lower_symbol": "SPXW  261229C06000000",
        "center_symbol": "SPXW  261229C06010000",
        "upper_symbol": "SPXW  261229C06020000",
        "quantity": 1,
        "entry_price": 2.0,
    }


def _open_positions() -> dict[str, list[dict]]:
    return {
        "securitiesAccount": {
            "positions": [
                {
                    "instrument": {"assetType": "OPTION", "symbol": "SPXW  261229C06000000"},
                    "longQuantity": 1,
                    "shortQuantity": 0,
                },
                {
                    "instrument": {"assetType": "OPTION", "symbol": "SPXW  261229C06010000"},
                    "longQuantity": 0,
                    "shortQuantity": 2,
                },
                {
                    "instrument": {"assetType": "OPTION", "symbol": "SPXW  261229C06020000"},
                    "longQuantity": 1,
                    "shortQuantity": 0,
                },
            ]
        }
    }


def _candidate() -> ButterflyCandidate:
    return ButterflyCandidate(
        direction="CALL",
        wing_width=10,
        center_strike=6010.0,
        lower_strike=6000.0,
        upper_strike=6020.0,
        cost=2.0,
        max_profit=8.0,
        reward_risk=4.0,
        lower_be=6002.0,
        upper_be=6018.0,
        distance_from_spot=0.0,
        spot_price=6010.0,
        lower_symbol="SPXW  261229C06000000",
        center_symbol="SPXW  261229C06010000",
        upper_symbol="SPXW  261229C06020000",
    )


def _trade() -> TradeRecord:
    return TradeRecord(
        trade_id=7,
        trade_date=TODAY,
        direction="CALL",
        lower_strike=6000.0,
        center_strike=6010.0,
        upper_strike=6020.0,
        entry_price=2.0,
        lower_symbol="SPXW  261229C06000000",
        center_symbol="SPXW  261229C06010000",
        upper_symbol="SPXW  261229C06020000",
        quantity=1,
    )


def _quotes() -> dict[float, OptionQuote]:
    return {
        6000.0: OptionQuote(
            underlying="SPX",
            expiration=TODAY,
            symbol="SPXW  261229C06000000",
            strike=6000.0,
            option_type="CALL",
            bid=12.0,
            ask=12.2,
            mark=12.1,
        ),
        6010.0: OptionQuote(
            underlying="SPX",
            expiration=TODAY,
            symbol="SPXW  261229C06010000",
            strike=6010.0,
            option_type="CALL",
            bid=5.0,
            ask=5.2,
            mark=5.1,
        ),
        6020.0: OptionQuote(
            underlying="SPX",
            expiration=TODAY,
            symbol="SPXW  261229C06020000",
            strike=6020.0,
            option_type="CALL",
            bid=0.2,
            ask=0.4,
            mark=0.3,
        ),
    }


def _position_service(observations: list[dict[float, OptionQuote]]) -> PositionService:
    service = PositionService.__new__(PositionService)
    service.config = MagicMock()
    service.config.strategy.underlying = "SPX"
    service.config.execution.paper_trading = False
    service.config.position_data.poll_interval_seconds = 0.01
    service.config.position_data.shadow_held_quotes = False
    service.config.position_data.recover_held_quotes = False
    service.market_data = AsyncMock()
    service.market_data.get_option_chain = AsyncMock(return_value={})
    service._extract_quotes = MagicMock(side_effect=observations)
    service.position_manager = PositionManager("SPX", ProfitManagementSettings())
    service.state_machine = MagicMock()
    service.state_machine.evaluate.return_value = None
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
        execute_exit=AsyncMock(return_value=None),
        bot_order_ids=AsyncMock(return_value=set()),
        exit_stalled_seconds=MagicMock(return_value=0.0),
    )
    service.schwab = AsyncMock()
    service.schwab.get_todays_orders = AsyncMock(return_value=[])
    service.schwab.get_account_snapshot = AsyncMock(return_value=_open_positions())
    service._exit_mark_parity_report = AsyncMock(return_value={})
    service._last_persisted_peak = 2.0
    service._last_profit_state = None
    return service


@pytest.mark.asyncio
async def test_fresh_monitor_within_grace_allowed_but_cannot_clear_unsafe(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(rl, "is_market_open", lambda: True)
    task = asyncio.create_task(asyncio.Event().wait())
    try:
        monitor = rl.ActiveMonitor(
            initial_mark_grace_seconds=30.0,
            max_mark_age_seconds=30.0,
            exit_progress_timeout_seconds=90.0,
            clock=lambda: clock[0],
        )
        monitor.track(7, task)
        acceptance = rl.RuntimeAcceptance(monitor=(7, task))

        clock[0] = 120.0
        acceptance.validate(monitor, require_proven=False)
        assert acceptance.unproven_reason(monitor) is not None

        with pytest.raises(RuntimeError, match="initial usable mark"):
            acceptance.validate(monitor, require_proven=True)

        clock[0] = 131.0
        with pytest.raises(RuntimeError, match="within 30.0s"):
            acceptance.validate(monitor, require_proven=False)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_startup_grace_preserves_gate_without_paging_or_resolving_until_proven(monkeypatch):
    """Unproven monitor within grace holds gate.unsafe without paging or resolving."""
    clock = [100.0]
    monkeypatch.setattr(rl, "session_date", lambda: TODAY)
    monkeypatch.setattr(rl, "is_market_open", lambda: True)
    task = asyncio.create_task(asyncio.Event().wait())
    monitor = rl.ActiveMonitor(
        initial_mark_grace_seconds=30.0,
        max_mark_age_seconds=30.0,
        exit_progress_timeout_seconds=90.0,
        clock=lambda: clock[0],
    )
    monitor.track(7, task)
    gate = rl.BrokerStateGate()
    gate.set_unsafe("Awaiting recovered monitor verification")
    notifier = AsyncMock(
        retry_pending_resolutions=AsyncMock(),
        resolve_critical=AsyncMock(),
        notify_critical=AsyncMock(),
    )
    schwab = AsyncMock(
        get_account_snapshot=AsyncMock(return_value=_open_positions()),
        get_todays_orders=AsyncMock(return_value=[]),
    )
    trades = AsyncMock(get_open_trades=AsyncMock(return_value=[_open_trade_row(7)]))
    intents = AsyncMock(
        intents_for_day=AsyncMock(return_value=[]),
        active_exit_intents_for_trades=AsyncMock(return_value=[]),
    )

    cycles = 0
    release_cycle = asyncio.Event()
    cycle_done = asyncio.Event()

    async def fake_sleep(_seconds):
        nonlocal cycles
        cycles += 1
        cycle_done.set()
        if cycles >= 2:
            raise asyncio.CancelledError()
        await release_cycle.wait()

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    rec = asyncio.create_task(
        rl.broker_reconciler_loop(
            schwab,
            "SPX",
            trades,
            intents,
            gate,
            interval_seconds=1,
            critical_notifier=notifier,
            active_monitor=monitor,
        )
    )
    try:
        await asyncio.wait_for(cycle_done.wait(), timeout=2.0)
        assert gate.unsafe is True
        assert gate.reason == "Awaiting recovered monitor verification"
        notifier.retry_pending_resolutions.assert_not_awaited()
        notifier.resolve_critical.assert_not_awaited()
        notifier.notify_critical.assert_not_awaited()

        # Wrong trade id must be ignored; real mark clears gate on next cycle.
        monitor.record_usable_mark(999)
        assert monitor.progress_error(7, market_open=True, require_proven=True) is not None
        monitor.record_usable_mark(7)
        clock[0] = 110.0

        cycle_done.clear()
        release_cycle.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(rec, timeout=2.0)
        assert gate.unsafe is False
        notifier.resolve_critical.assert_awaited_once_with("reconciliation_failure")
    finally:
        task.cancel()
        rec.cancel()
        await asyncio.gather(task, rec, return_exceptions=True)


@pytest.mark.asyncio
async def test_unproven_monitor_past_grace_latches_unsafe_and_alerts(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(rl, "session_date", lambda: TODAY)
    monkeypatch.setattr(rl, "is_market_open", lambda: True)
    task = asyncio.create_task(asyncio.Event().wait())
    monitor = rl.ActiveMonitor(
        initial_mark_grace_seconds=30.0,
        max_mark_age_seconds=30.0,
        exit_progress_timeout_seconds=90.0,
        clock=lambda: clock[0],
    )
    monitor.track(7, task)
    clock[0] = 131.0

    gate = rl.BrokerStateGate()
    notifier = AsyncMock(
        retry_pending_resolutions=AsyncMock(),
        resolve_critical=AsyncMock(),
        notify_critical=AsyncMock(),
    )
    schwab = AsyncMock(
        get_account_snapshot=AsyncMock(return_value=_open_positions()),
        get_todays_orders=AsyncMock(return_value=[]),
    )
    trades = AsyncMock(get_open_trades=AsyncMock(return_value=[_open_trade_row(7)]))
    intents = AsyncMock(
        intents_for_day=AsyncMock(return_value=[]),
        active_exit_intents_for_trades=AsyncMock(return_value=[]),
    )

    async def stop_after_one(_seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", stop_after_one)
    rec = asyncio.create_task(
        rl.broker_reconciler_loop(
            schwab,
            "SPX",
            trades,
            intents,
            gate,
            interval_seconds=1,
            critical_notifier=notifier,
            active_monitor=monitor,
        )
    )
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(rec, timeout=2.0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert gate.unsafe is True
    assert "initial usable mark" in gate.reason
    notifier.retry_pending_resolutions.assert_not_awaited()
    notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")


@pytest.mark.asyncio
async def test_stale_usable_mark_trips_gate_unsafe_and_alerts(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(rl, "session_date", lambda: TODAY)
    monkeypatch.setattr(rl, "is_market_open", lambda: True)
    task = asyncio.create_task(asyncio.Event().wait())
    monitor = rl.ActiveMonitor(
        initial_mark_grace_seconds=30.0,
        max_mark_age_seconds=30.0,
        exit_progress_timeout_seconds=90.0,
        clock=lambda: clock[0],
    )
    monitor.track(7, task)
    monitor.record_usable_mark(7)
    clock[0] = 135.0

    gate = rl.BrokerStateGate()
    notifier = AsyncMock(
        retry_pending_resolutions=AsyncMock(),
        resolve_critical=AsyncMock(),
        notify_critical=AsyncMock(),
    )
    schwab = AsyncMock(
        get_account_snapshot=AsyncMock(return_value=_open_positions()),
        get_todays_orders=AsyncMock(return_value=[]),
    )
    trades = AsyncMock(get_open_trades=AsyncMock(return_value=[_open_trade_row(7)]))
    intents = AsyncMock(
        intents_for_day=AsyncMock(return_value=[]),
        active_exit_intents_for_trades=AsyncMock(return_value=[]),
    )

    async def stop_after_one(_seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", stop_after_one)
    rec = asyncio.create_task(
        rl.broker_reconciler_loop(
            schwab,
            "SPX",
            trades,
            intents,
            gate,
            interval_seconds=1,
            critical_notifier=notifier,
            active_monitor=monitor,
        )
    )
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(rec, timeout=2.0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert gate.unsafe is True
    assert "no usable mark" in gate.reason
    notifier.retry_pending_resolutions.assert_not_awaited()
    notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")


@pytest.mark.asyncio
async def test_multistep_execute_exit_heartbeats_keep_monitor_healthy_past_90s(monkeypatch):
    """A 3-step live exit ladder advancing clock by 120s stays healthy via on_progress."""
    clock = [1000.0]
    task = asyncio.create_task(asyncio.Event().wait())
    monitor = rl.ActiveMonitor(
        initial_mark_grace_seconds=30.0,
        max_mark_age_seconds=30.0,
        exit_progress_timeout_seconds=90.0,
        clock=lambda: clock[0],
    )
    monitor.track(7, task)
    monitor.record_exit_progress(7)

    settings = ExecutionSettings(
        paper_trading=False,
        allow_live_trading=True,
        price_ladder_steps=3,
        retry_interval_seconds=40,
        order_timeout_seconds=300,
    )
    schwab = AsyncMock()
    schwab.place_order = AsyncMock(side_effect=["101", "102", "103"])
    om = OrderManager(
        settings,
        schwab,
        MagicMock(build_butterfly_close=MagicMock(return_value={})),
        underlying="SPX",
    )
    om._fetch_live_spread = AsyncMock(
        return_value=LiveSpread(bid=1.9, mark=2.0, ask=2.1)
    )
    om._operator_exit_conflict = AsyncMock(return_value=None)
    om._record_execution_quote = AsyncMock()
    om._cancel_then_settle = AsyncMock()
    om._check_post_cancel_fill = AsyncMock(return_value=None)

    step_num = 0

    async def fake_wait_for_fill(*_args, **_kwargs):
        nonlocal step_num
        step_num += 1
        clock[0] += 40.0
        assert monitor.progress_error(7, market_open=True, require_proven=True) is None
        if step_num == 3:
            return BrokerFill(
                order_id="103",
                net_fill_price=1.95,
                execution_time=dt.datetime(2026, 12, 29, 15, 0, tzinfo=dt.timezone.utc),
                requested_quantity=1,
                filled_quantity=1,
                remaining_quantity=0,
                evidence={},
            )
        return None

    om._wait_for_fill = AsyncMock(side_effect=fake_wait_for_fill)
    try:
        result = await om.execute_exit(
            _candidate(),
            current_value=2.0,
            quantity=1,
            exit_reason="drawdown",
            trade_id=7,
            on_progress=lambda: monitor.record_exit_progress(7),
        )
        assert result is not None
        assert clock[0] == 1120.0
        assert monitor.progress_error(7, market_open=True, require_proven=True) is None

        # A truly hung exit with no heartbeat past 90s trips unsafe.
        clock[0] = 1215.0
        err = monitor.progress_error(7, market_open=True, require_proven=True)
        assert err is not None and "exit" in err
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_market_close_transition_does_not_false_trip_long_held_trade():
    """Trades held >6h (with or without earlier failed exit) do not false-trip at 16:00:01 ET."""
    clock = [0.0]
    task = asyncio.create_task(asyncio.Event().wait())
    try:
        monitor = rl.ActiveMonitor(
            initial_mark_grace_seconds=30.0,
            max_mark_age_seconds=30.0,
            exit_progress_timeout_seconds=90.0,
            settlement_progress_timeout_seconds=360.0,
            clock=lambda: clock[0],
        )
        monitor.track(7, task)
        monitor.record_usable_mark(7)

        # Variant A: trade held 6 hours with no exit signal all day.
        clock[0] = 21600.0
        monitor.record_usable_mark(7)
        clock[0] = 21601.0  # 16:00:01 ET
        assert monitor.progress_error(7, market_open=False, require_proven=True) is None

        # Variant B: earlier failed exit resumed hours before close (fresh monotonic clock).
        clock_b = [0.0]
        monitor_b = rl.ActiveMonitor(
            initial_mark_grace_seconds=30.0,
            max_mark_age_seconds=30.0,
            exit_progress_timeout_seconds=90.0,
            settlement_progress_timeout_seconds=360.0,
            clock=lambda: clock_b[0],
        )
        monitor_b.track(7, task)
        monitor_b.record_usable_mark(7)
        clock_b[0] = 1000.0
        monitor_b.record_exit_progress(7)
        clock_b[0] = 1010.0
        monitor_b.resume_valuation(7)
        assert monitor_b._last_exit_progress_at is None
        clock_b[0] = 21600.0
        monitor_b.record_usable_mark(7)
        clock_b[0] = 21601.0
        assert monitor_b.progress_error(7, market_open=False, require_proven=True) is None

        # If post-close transition stalls past grace without settlement progress, trips unsafe.
        clock_b[0] = 21700.0
        err = monitor_b.progress_error(7, market_open=False, require_proven=True)
        assert err is not None and "settlement" in err

        # Post-close settlement progress allows the 300s sleep up to 360s.
        monitor_b.record_exit_progress(7)
        clock_b[0] = 22000.0
        assert monitor_b.progress_error(7, market_open=False, require_proven=True) is None
        clock_b[0] = 22070.0
        err = monitor_b.progress_error(7, market_open=False, require_proven=True)
        assert err is not None and "settlement" in err
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_wait_for_broker_cash_settlement_records_progress_only_after_success():
    service = _position_service([])
    progress = MagicMock()
    events: list[str] = []

    calls = 0

    async def fake_txns(_day):
        nonlocal calls
        calls += 1
        events.append(f"txn_{calls}")
        if calls == 1:
            raise RuntimeError("transient broker error")
        return []

    service.schwab.get_transactions_for_day = AsyncMock(side_effect=fake_txns)
    progress.record_exit_progress.side_effect = lambda tid: events.append(f"progress_{tid}")

    sleep_calls = 0

    async def fake_sleep(seconds):
        nonlocal sleep_calls
        sleep_calls += 1
        events.append(f"sleep_{seconds}")
        if sleep_calls >= 2:
            raise asyncio.CancelledError()

    with (
        patch("butterfly_guy.services.position_service.session_date", return_value=TODAY),
        patch("butterfly_guy.services.position_service.now_eastern",
              return_value=dt.datetime(2026, 12, 29, 16, 5, tzinfo=dt.timezone.utc)),
        patch("butterfly_guy.services.position_service._settlement_pending_alert_time",
              return_value=dt.datetime(2026, 12, 30, 14, 30, tzinfo=dt.timezone.utc)),
        patch("butterfly_guy.services.position_service.asyncio.sleep", side_effect=fake_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            await service._wait_for_broker_cash_settlement(_trade(), monitor_progress=progress)

    # Error on poll 1 must NOT record progress; success on poll 2 records BEFORE sleep(300).
    assert events == ["txn_1", "sleep_300", "txn_2", "progress_7", "sleep_300"]


@pytest.mark.asyncio
async def test_position_service_monitor_loop_records_usable_mark_and_clears_requirement():
    clock = [100.0]
    trade = _trade()
    cand = _candidate()
    service = _position_service([_quotes(), _quotes()])
    service._manual_close_fill = AsyncMock(return_value=(None, None, False))
    service._record_monitoring_leg_quotes = AsyncMock()
    service._best_effort = AsyncMock(return_value=(True, {}))

    marked = asyncio.Event()
    original_record = rl.ActiveMonitor.record_usable_mark

    monitor = rl.ActiveMonitor(
        initial_mark_grace_seconds=30.0,
        max_mark_age_seconds=30.0,
        exit_progress_timeout_seconds=90.0,
        clock=lambda: clock[0],
    )

    def track_mark(trade_id: int) -> None:
        original_record(monitor, trade_id)
        marked.set()

    monitor.record_usable_mark = track_mark  # type: ignore[method-assign]

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=TODAY),
        patch("butterfly_guy.services.position_service.get_0dte_expiration", return_value=TODAY),
    ):
        task = asyncio.create_task(service.monitor_loop(trade, cand, monitor_progress=monitor))
        monitor.track(trade.trade_id, task)
        assert monitor.progress_error(7, market_open=True, require_proven=True) is not None
        try:
            await asyncio.wait_for(marked.wait(), timeout=2.0)
            assert monitor.progress_error(7, market_open=True, require_proven=True) is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_position_service_monitor_loop_pauses_and_resumes_on_failed_exit():
    trade = _trade()
    cand = _candidate()
    service = _position_service([_quotes(), _quotes()])
    eval_calls = 0

    def evaluate_once(_state):
        nonlocal eval_calls
        eval_calls += 1
        if eval_calls == 1:
            return SimpleNamespace(reason="drawdown", urgency="high")
        return None

    service.state_machine.evaluate.side_effect = evaluate_once
    service.order_manager.execute_exit = AsyncMock(return_value=None)
    service._manual_close_fill = AsyncMock(return_value=(None, None, False))
    service._record_monitoring_leg_quotes = AsyncMock()
    service._notify_incident = AsyncMock()
    progress = MagicMock()
    second_poll = asyncio.Event()

    def on_usable(_tid: int) -> None:
        if progress.record_usable_mark.call_count >= 2:
            second_poll.set()

    progress.record_usable_mark.side_effect = on_usable

    with (
        patch("butterfly_guy.services.position_service.is_market_open", return_value=True),
        patch("butterfly_guy.services.position_service.session_date", return_value=TODAY),
        patch("butterfly_guy.services.position_service.get_0dte_expiration", return_value=TODAY),
    ):
        task = asyncio.create_task(service.monitor_loop(trade, cand, monitor_progress=progress))
        try:
            await asyncio.wait_for(second_poll.wait(), timeout=2.0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert "on_progress" in service.order_manager.execute_exit.call_args.kwargs
    assert progress.record_exit_progress.call_count >= 2
    assert progress.resume_valuation.call_count >= 2
    assert progress.record_usable_mark.call_count >= 2
