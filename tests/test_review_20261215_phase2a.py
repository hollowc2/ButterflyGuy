"""Synthetic exit lifecycle tests through the production monitor and startup recovery."""

import datetime as dt
from unittest.mock import patch

import pytest

from butterfly_guy.scripts.run_live import _recovered_trade_record
from tests.test_review_20261215_phase1b import _reads, _run, _trade, real_exit_service
from tests.test_spx_live_test import HELD

START = dt.datetime(2026, 12, 7, 15, tzinfo=dt.timezone.utc)


def _pending_writes(service):
    return [
        call.args[1]["pending_exit"]
        for call in service.trade_queries.merge_metadata.await_args_list
        if "pending_exit" in call.args[1]
    ]


@pytest.mark.asyncio
async def test_retry_keeps_the_original_exit_signal():
    service = real_exit_service(_reads(HELD), _reads([]))
    actual_execute = service.order_manager.execute_exit
    now = START

    async def one_exhaustion_then_fill(*args, **kwargs):
        nonlocal now
        if now == START:
            now += dt.timedelta(seconds=65)
            return None
        return await actual_execute(*args, **kwargs)

    with patch.object(service.order_manager, "execute_exit", new=one_exhaustion_then_fill), \
         patch("butterfly_guy.services.position_service.now_eastern", side_effect=lambda: now):
        await _run(service)

    assert service.schwab.place_order.await_count == 1
    assert [value["signal_time"] for value in _pending_writes(service)] == [
        START.isoformat(), START.isoformat(),
    ]


@pytest.mark.asyncio
async def test_restarted_monitor_uses_persisted_signal_before_broker_fill():
    service = real_exit_service(_reads(HELD), _reads([]))
    original = _trade()
    recovered = _recovered_trade_record({
        **vars(original), "id": original.trade_id,
        "metadata": {"pending_exit": {"signal_time": START.isoformat(), "reason": "earlier"}},
    })
    with patch("butterfly_guy.services.position_service.now_eastern",
               return_value=START + dt.timedelta(seconds=65)):
        await _run(service, trade=recovered)

    assert service.schwab.place_order.await_count == 1
    assert _pending_writes(service)[0]["signal_time"] == START.isoformat()


@pytest.mark.asyncio
async def test_invalid_legacy_pending_metadata_cannot_interrupt_booking_a_broker_fill():
    service = real_exit_service(_reads(HELD), _reads([]))
    original = _trade()
    recovered = _recovered_trade_record({
        **vars(original), "id": original.trade_id,
        "metadata": {"pending_exit": "malformed legacy metadata"},
    })

    await _run(service, trade=recovered)

    service.schwab.place_order.assert_awaited_once()
    service.trade_queries.close_trade.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", ["malformed legacy metadata", {}, None,
                                     {"signal_time": "bad"},
                                     {"signal_time": "2026-10-30T15:00:00"}])
@pytest.mark.parametrize("independent", [None, "timely", "late_bound"])
async def test_recovery_and_actual_fill_report_preserve_missing_original_timing(
    pending, independent,
):
    import runpy

    service = real_exit_service(_reads(HELD), _reads([]))
    service.config.execution.exit_pricing = "mid_walk"
    service.order_manager.settings.exit_pricing = "mid_walk"
    original = _trade()
    metadata = {"pending_exit": pending}
    recovered = _recovered_trade_record({
        **vars(original), "id": original.trade_id, "metadata": metadata,
    })
    resume_signal = dt.datetime(2026, 10, 30, 14, 59, 56, tzinfo=dt.timezone.utc)
    with patch("butterfly_guy.services.position_service.now_eastern", return_value=resume_signal):
        await _run(service, trade=recovered)

    service.schwab.place_order.assert_awaited_once()
    service.trade_queries.close_trade.assert_awaited_once()
    for call in service.trade_queries.merge_metadata.await_args_list:
        metadata.update(call.args[1])
    close = service.trade_queries.close_trade.await_args
    metadata.update(close.kwargs["metadata"])
    _, price, fill_time, reason, *_ = close.args
    events = [
        {"event_type": event.args[0], "ts": fill_time, "data": event.args[1]}
        for event in service.decision_queries.log_event.await_args_list
        if event.args[0] == "exit_signal_fired"
    ]
    if independent == "timely":
        original_signal = fill_time - dt.timedelta(seconds=10)
        events.insert(0, {"event_type": "exit_signal_fired", "ts": original_signal,
                          "data": {"signal_time": original_signal.isoformat()}})
    elif independent == "late_bound":
        events.insert(0, {"event_type": "exit_order_failed",
                          "ts": fill_time - dt.timedelta(seconds=90), "data": {}})

    report = runpy.run_path("tools/spx_live_pricing_report.py")
    row = report["exit_row"]({
        "id": original.trade_id, "trade_date": original.trade_date,
        "exit_price": price, "exit_reason": reason, "exit_time": fill_time,
        "metadata": metadata,
    }, events)

    expected = {"timely": "CONTINUE", "late_bound": "REVERT", None: "REVIEW"}[independent]
    assert report["verdicts"]([], [], [row])["exit"].startswith(expected)
    assert row["signal_to_resolution_s"] == (10 if independent == "timely" else None)
    assert metadata["pending_exit"]["original_signal_time_unknown"] is True
