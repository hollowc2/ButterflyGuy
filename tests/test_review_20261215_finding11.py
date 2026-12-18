"""Regression tests for Finding 11: immediate monitor startup after durable entry."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.execution.order_manager import AmbiguousOrderError
from butterfly_guy.scripts.run_live import ActiveMonitor, entry_loop
from butterfly_guy.services.trade_service import TradeService
from tests.test_trade_service import _filled_live_entry, _patch_filled_entry


def _attach_notifier(f) -> MagicMock:
    notifier = MagicMock()
    notifier.notify_entry = AsyncMock()
    f.service.notifier = notifier
    return notifier


@pytest.mark.asyncio
async def test_delayed_notification_does_not_delay_monitor_startup(monkeypatch) -> None:
    """Monitor starts immediately even when Discord entry notification stalls."""
    f = _filled_live_entry()
    notifier = _attach_notifier(f)
    notify_started = asyncio.Event()
    release_notify = asyncio.Event()

    async def slow_notify(**_kwargs):
        notify_started.set()
        await release_notify.wait()

    notifier.notify_entry.side_effect = slow_notify
    f.service._build_entry_chart_png = AsyncMock(return_value=b"png")

    monitor_started = asyncio.Event()
    active_monitor = ActiveMonitor()

    async def monitor_loop(trade, candidate, **_kwargs):
        assert trade.trade_id == 99 and candidate is f.best
        monitor_started.set()
        await asyncio.Event().wait()

    position_service = MagicMock(config=f.service.config, monitor_loop=monitor_loop)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    with _patch_filled_entry(f.selection):
        loop_task = asyncio.create_task(
            entry_loop(f.service, position_service, active_monitor=active_monitor)
        )
        try:
            # Monitor MUST start while notify_entry is still blocked.
            await asyncio.wait_for(monitor_started.wait(), timeout=0.5)
            assert active_monitor.trade_id == 99
            assert not release_notify.is_set()
            # Durable entry persistence and lock release already completed synchronously.
            f.trade_queries.insert_trade.assert_awaited_once()
            f.order_manager.intent_queries.link_trade.assert_awaited_once_with(42, 99)
            f.risk_engine.record_trade.assert_awaited_once()
            f.service._release_entry_lock.assert_awaited_once()

            await asyncio.wait_for(notify_started.wait(), timeout=0.5)
            release_notify.set()
            await asyncio.wait_for(f.service.wait_for_background_tasks(), timeout=0.5)
            notifier.notify_entry.assert_awaited_once()
        finally:
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await f.service.stop_background_tasks()


@pytest.mark.asyncio
async def test_delayed_chart_generation_does_not_delay_monitor_startup(monkeypatch) -> None:
    """Monitor starts immediately even when Schwab pricehistory / chart rendering stalls."""
    f = _filled_live_entry()
    notifier = _attach_notifier(f)
    chart_started = asyncio.Event()
    release_chart = asyncio.Event()

    async def slow_chart(**_kwargs):
        chart_started.set()
        await release_chart.wait()
        return b"chart-bytes"

    f.service._build_entry_chart_png = AsyncMock(side_effect=slow_chart)

    monitor_started = asyncio.Event()

    async def monitor_loop(trade, candidate, **_kwargs):
        assert trade.trade_id == 99
        monitor_started.set()
        await asyncio.Event().wait()

    position_service = MagicMock(config=f.service.config, monitor_loop=monitor_loop)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    with _patch_filled_entry(f.selection):
        loop_task = asyncio.create_task(entry_loop(f.service, position_service))
        try:
            await asyncio.wait_for(monitor_started.wait(), timeout=0.5)
            await asyncio.wait_for(chart_started.wait(), timeout=0.5)
            assert notifier.notify_entry.await_count == 0
            release_chart.set()
            await asyncio.wait_for(f.service.wait_for_background_tasks(), timeout=0.5)
            notifier.notify_entry.assert_awaited_once()
            assert notifier.notify_entry.await_args.kwargs["chart_png"] == b"chart-bytes"
        finally:
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await f.service.stop_background_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_target",
    ["trade_entered_audit", "entry_ladder_trace", "chart", "notify"],
)
async def test_background_reporting_failure_does_not_disrupt_monitor(
    monkeypatch, failure_target: str
) -> None:
    """Errors in detached secondary reporting are isolated from entry_loop and monitor."""
    f = _filled_live_entry()
    notifier = _attach_notifier(f)
    f.service._build_entry_chart_png = AsyncMock(return_value=b"png")

    if failure_target == "trade_entered_audit":
        async def fail_first(event_type, *args, **kwargs):
            if event_type == "trade_entered":
                raise RuntimeError("audit down")

        f.decision_queries.log_event.side_effect = fail_first
    elif failure_target == "entry_ladder_trace":
        async def fail_second(event_type, *args, **kwargs):
            if event_type == "entry_ladder_trace":
                raise RuntimeError("trace down")

        f.decision_queries.log_event.side_effect = fail_second
    elif failure_target == "chart":
        f.service._build_entry_chart_png.side_effect = RuntimeError("chart boom")
    elif failure_target == "notify":
        notifier.notify_entry.side_effect = RuntimeError("discord 500")

    monitor_started = asyncio.Event()

    async def monitor_loop(trade, candidate, **_kwargs):
        monitor_started.set()
        await asyncio.Event().wait()

    position_service = MagicMock(config=f.service.config, monitor_loop=monitor_loop)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    with _patch_filled_entry(f.selection):
        loop_task = asyncio.create_task(entry_loop(f.service, position_service))
        try:
            await asyncio.wait_for(monitor_started.wait(), timeout=0.5)
            await asyncio.wait_for(f.service.wait_for_background_tasks(), timeout=0.5)
            assert not loop_task.done()
            events = [c.args[0] for c in f.decision_queries.log_event.await_args_list]
            assert "trade_entered" in events and "entry_ladder_trace" in events
            if failure_target != "chart":
                notifier.notify_entry.assert_awaited_once()
        finally:
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await f.service.stop_background_tasks()


@pytest.mark.asyncio
async def test_stop_background_tasks_cancels_blocked_reporting_cleanly() -> None:
    """Shutdown cancels and joins pending post-entry reporting without hanging."""
    f = _filled_live_entry()
    notifier = _attach_notifier(f)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hang_forever(**_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    f.service._build_entry_chart_png = AsyncMock(side_effect=hang_forever)

    with _patch_filled_entry(f.selection):
        result = await asyncio.wait_for(f.service.attempt_entry(), timeout=0.5)

    assert result is not None
    await asyncio.wait_for(started.wait(), timeout=0.5)
    await asyncio.wait_for(f.service.stop_background_tasks(), timeout=0.5)
    assert cancelled.is_set()
    assert not f.service._post_entry_tasks
    notifier.notify_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_duplicate_monitor_or_reentry_while_reporting_is_pending(monkeypatch) -> None:
    """Across multiple entry_loop ticks with reporting pending, exactly one monitor runs."""
    f = _filled_live_entry()
    notifier = _attach_notifier(f)
    release_notify = asyncio.Event()
    async def hold_notify(**_kw):
        await release_notify.wait()

    notifier.notify_entry.side_effect = hold_notify
    f.service._build_entry_chart_png = AsyncMock(return_value=b"png")

    monitor_calls = 0
    monitor_started = asyncio.Event()
    ticks = 0
    three_ticks = asyncio.Event()
    active_monitor = ActiveMonitor()

    async def monitor_loop(trade, candidate, **_kwargs):
        nonlocal monitor_calls
        monitor_calls += 1
        monitor_started.set()
        await asyncio.Event().wait()

    orig_attempt = f.service.attempt_entry
    attempt_calls = 0

    async def tracked_attempt():
        nonlocal attempt_calls
        attempt_calls += 1
        return await orig_attempt()

    f.service.attempt_entry = tracked_attempt

    real_sleep = asyncio.sleep

    async def fast_sleep(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks >= 3:
            three_ticks.set()
        await real_sleep(0)

    position_service = MagicMock(config=f.service.config, monitor_loop=monitor_loop)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", fast_sleep)

    with _patch_filled_entry(f.selection):
        loop_task = asyncio.create_task(
            entry_loop(f.service, position_service, active_monitor=active_monitor)
        )
        try:
            await asyncio.wait_for(monitor_started.wait(), timeout=0.5)
            await asyncio.wait_for(three_ticks.wait(), timeout=0.5)
            assert attempt_calls == 1
            assert monitor_calls == 1
            assert active_monitor.trade_id == 99
        finally:
            release_notify.set()
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await f.service.stop_background_tasks()


@pytest.mark.asyncio
async def test_durable_persistence_failure_does_not_schedule_reporting() -> None:
    """Essential persistence errors still raise AmbiguousOrderError and skip reporting."""
    f = _filled_live_entry()
    notifier = _attach_notifier(f)
    f.risk_engine.record_trade.side_effect = RuntimeError("risk write failed")

    with _patch_filled_entry(f.selection), pytest.raises(
        AmbiguousOrderError, match="broker fill was not fully persisted"
    ):
        await f.service.attempt_entry()

    assert not getattr(f.service, "_post_entry_tasks", set())
    notifier.notify_entry.assert_not_awaited()
    f.service._release_entry_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_background_tasks_safe_on_uninitialized_instance() -> None:
    """Defensive guard matching PositionService.stop_background_tasks."""
    await TradeService.__new__(TradeService).stop_background_tasks()


@pytest.mark.asyncio
async def test_real_sync_renderer_does_not_block_monitor_event_loop(monkeypatch):
    import threading

    f = _filled_live_entry()
    f.service.market_data.get_intraday_bars = AsyncMock(return_value=[])
    loop = asyncio.get_running_loop()
    progressed = threading.Event()

    def render(*args, **kwargs):
        loop.call_soon_threadsafe(progressed.set)
        return b"png" if progressed.wait(timeout=1) else b"blocked"

    monkeypatch.setattr("butterfly_guy.services.trade_service.build_entry_chart_png", render)
    chart = await f.service._build_entry_chart_png(
        underlying="SPX", direction="CALL", best=f.best,
        fill=f.order_manager.execute_single_attempt.return_value, spot_price=6000,
    )
    assert chart == b"png"
