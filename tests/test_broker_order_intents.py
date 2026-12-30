from __future__ import annotations

import asyncio
import datetime as dt
from unittest.mock import AsyncMock, Mock

import pytest

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.db.queries import IntentStatusUpdate
from butterfly_guy.scripts.run_live import (
    ActiveMonitor,
    BrokerStateGate,
    _assert_broker_state_matches_db,
    _repair_filled_entry_intent,
    broker_reconciler_loop,
)


def broker_fill_payload(*, order_type: str = "NET_DEBIT", include_symbols: bool = False) -> dict:
    opening = order_type == "NET_DEBIT"
    symbols = (
        "SPXW  260625C06000000",
        "SPXW  260625C06050000",
        "SPXW  260625C06100000",
    )
    legs = [
        {
            "legId": 1,
            "instruction": "BUY_TO_OPEN" if opening else "SELL_TO_CLOSE",
            "quantity": 1,
        },
        {
            "legId": 2,
            "instruction": "SELL_TO_OPEN" if opening else "BUY_TO_CLOSE",
            "quantity": 2,
        },
        {
            "legId": 3,
            "instruction": "BUY_TO_OPEN" if opening else "SELL_TO_CLOSE",
            "quantity": 1,
        },
    ]
    if include_symbols:
        for leg, symbol in zip(legs, symbols, strict=True):
            leg["instrument"] = {"assetType": "OPTION", "symbol": symbol}
    return {
        "status": "FILLED",
        "orderType": order_type,
        "quantity": 1,
        "filledQuantity": 1,
        "remainingQuantity": 0,
        "orderLegCollection": legs,
        "orderActivityCollection": [{
            "executionLegs": [
                {"legId": 1, "price": 0.05, "quantity": 1, "time": "2026-06-25T14:31:00Z"},
                {"legId": 2, "price": 0.14, "quantity": 2, "time": "2026-06-25T14:31:00Z"},
                {"legId": 3, "price": 0.64, "quantity": 1, "time": "2026-06-25T14:31:00Z"},
            ]
        }],
    }


@pytest.mark.asyncio
async def test_startup_refuses_bot_owned_working_order_after_recording_it():
    # Halt audit 2026-11-19 (M2): after a restart nothing waits on the previous process's
    # resting order; an exit would read as the operator's, an entry could fill unbooked.
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "BOT1",
            "status": "WORKING",
            "orderLegCollection": [
                {"instrument": {"symbol": "SPXW  260625C06000000"}}
            ],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {"id": 1, "broker_order_id": "BOT1", "status": "SUBMITTED"}
    ]

    with pytest.raises(RuntimeError, match="working bot-owned"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)

    intents.update_broker_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_startup_matches_bot_intent_to_nested_order_id():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    child = {
        "orderId": "BOT1",
        "status": "WORKING",
        "orderLegCollection": [
            {"instrument": {"symbol": "SPXW  260625C06000000"}}
        ],
    }
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "WRAPPER1",
            "status": "WORKING",
            "childOrderStrategies": [child],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {"id": 1, "broker_order_id": "BOT1", "status": "SUBMITTED"}
    ]

    with pytest.raises(RuntimeError, match="working bot-owned"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)

    intents.update_broker_status.assert_awaited_once_with(1, "WORKING", child)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe_status", ["WORKING", "PARTIALLY_FILLED", "CANCEL_PENDING"])
async def test_startup_rejects_unknown_active_order(unsafe_status):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "OTHER1",
            "status": unsafe_status,
            "orderLegCollection": [
                {"instrument": {"symbol": "SPXW  260625C06000000"}}
            ],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = []

    with pytest.raises(RuntimeError, match="unknown active SPX order"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)


@pytest.mark.asyncio
async def test_startup_rejects_unknown_nested_working_order():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "WRAPPER1",
            "status": "CANCELED",
            "childOrderStrategies": [
                {
                    "orderId": "OTHER1",
                    "status": "WORKING",
                    "orderLegCollection": [
                        {"instrument": {"symbol": "SPXW  260625C06000000"}}
                    ],
                }
            ],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = []

    with pytest.raises(RuntimeError, match="unknown active SPX order"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe_status", ["PARTIALLY_FILLED", "CANCEL_PENDING"])
async def test_startup_rejects_bot_owned_partial_or_cancel_pending_order(unsafe_status):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "BOT1",
            "status": unsafe_status,
            "orderLegCollection": [
                {"instrument": {"symbol": "SPXW  260625C06000000"}}
            ],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {"id": 1, "broker_order_id": "BOT1", "status": "SUBMITTED"}
    ]

    with pytest.raises(RuntimeError, match="manual reconciliation"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe_status", ["PARTIALLY_FILLED", "CANCEL_PENDING"])
async def test_startup_rejects_bot_owned_partial_or_cancel_pending_child_order(
    unsafe_status,
):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "BOT1",
            "status": "WORKING",
            "orderLegCollection": [
                {"instrument": {"symbol": "SPXW  260625C06000000"}}
            ],
            "childOrderStrategies": [{"status": unsafe_status}],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {"id": 1, "broker_order_id": "BOT1", "status": "SUBMITTED"}
    ]

    with pytest.raises(RuntimeError, match="manual reconciliation"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)


@pytest.mark.asyncio
async def test_startup_rejects_unmapped_child_status():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "BOT1",
            "status": "WORKING",
            "orderLegCollection": [
                {"instrument": {"symbol": "SPXW  260625C06000000"}}
            ],
            "childOrderStrategies": [{"status": "NEW_BROKER_STATE"}],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {"id": 1, "broker_order_id": "BOT1", "status": "SUBMITTED"}
    ]

    with pytest.raises(RuntimeError, match="unmapped SPX order status"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)


@pytest.mark.asyncio
async def test_startup_rejects_missing_order_status():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = [
        {
            "orderId": "BOT1",
            "orderLegCollection": [
                {"instrument": {"symbol": "SPXW  260625C06000000"}}
            ],
        }
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {"id": 1, "broker_order_id": "BOT1", "status": "SUBMITTED"}
    ]

    with pytest.raises(RuntimeError, match="missing SPX order status"):
        await _assert_broker_state_matches_db(schwab, "SPX", [], intents)


@pytest.mark.asyncio
async def test_filled_entry_intent_repairs_open_trade_only_with_matching_legs_and_fill():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {
        "securitiesAccount": {
            "positions": [
                {
                    "longQuantity": 1,
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "SPXW  260625C06000000",
                    },
                },
                {
                    "shortQuantity": 2,
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "SPXW  260625C06050000",
                    },
                },
                {
                    "longQuantity": 1,
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "SPXW  260625C06100000",
                    },
                },
            ]
        }
    }
    order = {**broker_fill_payload(include_symbols=True), "orderId": "BOT1"}
    schwab.get_todays_orders.return_value = [order]
    intent_row = {
        "id": 1,
        "underlying": "SPX",
        "trade_date": "2026-06-25",
        "side": "ENTRY",
        "status": "SUBMITTED",
        "broker_order_id": "BOT1",
        "trade_id": None,
        "quantity": 1,
        "candidate_snapshot": {
            "direction": "CALL",
            "wing_width": 50,
            "center_strike": 6050.0,
            "lower_strike": 6000.0,
            "upper_strike": 6100.0,
            "lower_symbol": "SPXW  260625C06000000",
            "center_symbol": "SPXW  260625C06050000",
            "upper_symbol": "SPXW  260625C06100000",
        },
    }
    stored_trades: list[dict] = []
    intents = AsyncMock()
    intents.intents_for_day.side_effect = lambda *_args: [dict(intent_row)]
    intents.active_exit_intents_for_trades.return_value = []

    async def link_trade(intent_id: int, trade_id: int) -> None:
        assert intent_id == intent_row["id"]
        intent_row["trade_id"] = trade_id

    intents.link_trade.side_effect = link_trade

    async def update_status(intent_id: int, status: str, payload: dict) -> None:
        assert intent_id == intent_row["id"]
        intent_row["status"] = status
        intent_row["raw_broker_payload"] = payload

    intents.update_broker_status.side_effect = update_status

    trades = AsyncMock()

    async def insert_trade(row: dict) -> int:
        stored_trades.append({**row, "id": 99, "status": "OPEN"})
        return 99

    trades.insert_trade.side_effect = insert_trade
    trades.get_open_trades.side_effect = lambda *_args: [dict(r) for r in stored_trades]

    await _assert_broker_state_matches_db(
        schwab, "SPX", [], intents, trades, trade_date=dt.date(2026, 6, 25),
    )

    trades.insert_trade.assert_awaited_once()
    intents.link_trade.assert_awaited_once_with(1, 99)


def _filled_entry_without_trade() -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {
        "securitiesAccount": {
            "positions": [
                {
                    "longQuantity": 1,
                    "instrument": {"assetType": "OPTION", "symbol": "SPXW  260625C06000000"},
                },
                {
                    "shortQuantity": 2,
                    "instrument": {"assetType": "OPTION", "symbol": "SPXW  260625C06050000"},
                },
                {
                    "longQuantity": 1,
                    "instrument": {"assetType": "OPTION", "symbol": "SPXW  260625C06100000"},
                },
            ]
        }
    }
    schwab.get_todays_orders.return_value = [
        {**broker_fill_payload(include_symbols=True), "orderId": "BOT1"}
    ]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {
            "id": 1,
            "underlying": "SPX",
            "trade_date": "2026-06-25",
            "side": "ENTRY",
            "status": "SUBMITTED",
            "broker_order_id": "BOT1",
            "trade_id": None,
            "quantity": 1,
            "candidate_snapshot": {
                "direction": "CALL",
                "wing_width": 50,
                "center_strike": 6050.0,
                "lower_strike": 6000.0,
                "upper_strike": 6100.0,
                "lower_symbol": "SPXW  260625C06000000",
                "center_symbol": "SPXW  260625C06050000",
                "upper_symbol": "SPXW  260625C06100000",
            },
        }
    ]
    intents.update_broker_status.return_value = IntentStatusUpdate(True, "FILLED")
    trades = AsyncMock()
    trades.get_open_trades.return_value = []
    trades.insert_trade.return_value = 99
    return schwab, intents, trades


@pytest.mark.asyncio
async def test_filled_entry_intent_repair_can_be_disabled():
    schwab, intents, trades = _filled_entry_without_trade()

    with pytest.raises(RuntimeError, match="no OPEN trade"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [], intents, trades, allow_repair=False
        )

    trades.insert_trade.assert_not_awaited()
    intents.link_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_reconciler_does_not_repair_filled_entry(monkeypatch):
    schwab, intents, trades = _filled_entry_without_trade()
    gate = BrokerStateGate()
    critical_notifier = Mock(notify_critical=AsyncMock(return_value=False))

    async def stop_after_one_iteration(_):
        raise asyncio.CancelledError

    set_readiness(None)
    monkeypatch.setattr(asyncio, "sleep", stop_after_one_iteration)
    with pytest.raises(asyncio.CancelledError):
        await broker_reconciler_loop(
            schwab,
            "SPX",
            trades,
            intents,
            gate,
            critical_notifier=critical_notifier,
        )

    trades.insert_trade.assert_not_awaited()
    intents.link_trade.assert_not_awaited()
    assert gate.unsafe
    assert "no OPEN trade" in gate.reason
    assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
    critical_notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")
    set_readiness(None)


@pytest.mark.asyncio
async def test_filled_entry_intent_rejects_wrong_broker_ratio():
    intent = {
        "side": "ENTRY",
        "status": "FILLED",
        "quantity": 1,
        "raw_broker_payload": broker_fill_payload(),
        "candidate_snapshot": {
            "lower_symbol": "SPXW  260625C06000000",
            "center_symbol": "SPXW  260625C06050000",
            "upper_symbol": "SPXW  260625C06100000",
        },
    }
    trades = AsyncMock()

    with pytest.raises(RuntimeError, match="legs/quantities"):
        await _repair_filled_entry_intent(
            intent,
            {
                "SPXW  260625C06000000": 1,
                "SPXW  260625C06050000": -1,
                "SPXW  260625C06100000": 1,
            },
            trades,
        )

    trades.insert_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_filled_entry_intent_rejects_zero_quantity():
    intent = {
        "side": "ENTRY",
        "status": "FILLED",
        "quantity": 0,
        "raw_broker_payload": broker_fill_payload(),
        "candidate_snapshot": {
            "lower_symbol": "SPXW  260625C06000000",
            "center_symbol": "SPXW  260625C06050000",
            "upper_symbol": "SPXW  260625C06100000",
        },
    }
    trades = AsyncMock()

    with pytest.raises(RuntimeError, match="invalid leg symbols or quantity"):
        await _repair_filled_entry_intent(
            intent,
            {
                "SPXW  260625C06000000": 1,
                "SPXW  260625C06050000": -2,
                "SPXW  260625C06100000": 1,
            },
            trades,
        )

    trades.insert_trade.assert_not_awaited()


OPEN_TRADE_99 = {
    "id": 99,
    "entry_price": 2.00,
    "entry_time": dt.datetime(2026, 6, 25, 14, 30, tzinfo=dt.timezone.utc),
    "peak_value": 3.75,
    "lower_symbol": "SPXW  260625C06000000",
    "center_symbol": "SPXW  260625C06050000",
    "upper_symbol": "SPXW  260625C06100000",
    "quantity": 1,
}


def _filled_exit_with_open_trade() -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    order = {
        **broker_fill_payload(order_type="NET_CREDIT", include_symbols=True), "orderId": "BOT2",
    }
    schwab.get_todays_orders.return_value = [order]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {
            "id": 2,
            "underlying": "SPX",
            "trade_date": "2026-06-25",
            "side": "EXIT",
            "status": "SUBMITTED",
            "broker_order_id": "BOT2",
            "trade_id": 99,
            "quantity": 1,
            "candidate_snapshot": {"exit_reason": "profit_take"},
        }
    ]
    intents.update_broker_status.return_value = IntentStatusUpdate(True, "FILLED")
    trades = AsyncMock()
    trades.close_trade.return_value = True
    trades.get_open_trades.return_value = [dict(OPEN_TRADE_99)]
    return schwab, intents, trades


@pytest.mark.asyncio
async def test_runtime_leaves_filled_exit_to_the_running_monitor():
    schwab, intents, trades = _filled_exit_with_open_trade()

    monitor = ActiveMonitor()
    monitor.track(99, asyncio.current_task())
    await _assert_broker_state_matches_db(
        schwab, "SPX", [dict(OPEN_TRADE_99)], intents, trades,
        allow_repair=False, active_monitor=monitor,
    )

    trades.close_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_filled_exit_without_monitor_raises_instead_of_closing():
    schwab, intents, trades = _filled_exit_with_open_trade()

    with pytest.raises(RuntimeError, match="no monitor owns it"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [dict(OPEN_TRADE_99)], intents, trades,
            allow_repair=False, monitored_trade_id=None,
        )

    trades.close_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_filled_exit_for_another_trade_than_the_monitor_raises():
    schwab, intents, trades = _filled_exit_with_open_trade()

    with pytest.raises(RuntimeError, match="no monitor owns it"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [dict(OPEN_TRADE_99)], intents, trades,
            allow_repair=False, monitored_trade_id=100,
        )

    trades.close_trade.assert_not_awaited()


async def _run_reconciler_once(monkeypatch, schwab, intents, trades, gate, **kwargs):
    async def stop_after_one_iteration(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", stop_after_one_iteration)
    with pytest.raises(asyncio.CancelledError):
        await broker_reconciler_loop(schwab, "SPX", trades, intents, gate, **kwargs)


@pytest.mark.asyncio
async def test_runtime_reconciler_defers_exit_to_active_monitor(monkeypatch):
    schwab, intents, trades = _filled_exit_with_open_trade()
    gate = BrokerStateGate()
    critical_notifier = Mock(
        notify_critical=AsyncMock(return_value=False),
        retry_pending_resolutions=AsyncMock(),
    )
    active_monitor = ActiveMonitor()
    active_monitor.track(99, asyncio.current_task())

    await _run_reconciler_once(
        monkeypatch, schwab, intents, trades, gate,
        critical_notifier=critical_notifier, active_monitor=active_monitor,
    )

    trades.close_trade.assert_not_awaited()
    assert not gate.unsafe
    critical_notifier.notify_critical.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_reconciler_alerts_once_monitor_has_finished(monkeypatch):
    schwab, intents, trades = _filled_exit_with_open_trade()
    gate = BrokerStateGate()
    critical_notifier = Mock(notify_critical=AsyncMock(return_value=False))
    monitor = asyncio.get_running_loop().create_future()
    monitor.set_result(None)
    active_monitor = ActiveMonitor()
    active_monitor.track(99, monitor)

    set_readiness(None)
    await _run_reconciler_once(
        monkeypatch, schwab, intents, trades, gate,
        critical_notifier=critical_notifier, active_monitor=active_monitor,
    )

    trades.close_trade.assert_not_awaited()
    assert gate.unsafe
    assert "no monitor owns it" in gate.reason
    assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
    critical_notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")
    set_readiness(None)


@pytest.mark.asyncio
async def test_active_monitor_reports_trade_only_while_task_runs():
    active_monitor = ActiveMonitor()
    assert active_monitor.trade_id is None
    monitor = asyncio.create_task(asyncio.sleep(0))
    active_monitor.track(7, monitor)
    assert active_monitor.trade_id == 7
    await monitor
    assert active_monitor.trade_id is None


@pytest.mark.asyncio
async def test_filled_exit_intent_repairs_open_trade_only_when_broker_flat():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    order = {
        **broker_fill_payload(order_type="NET_CREDIT", include_symbols=True), "orderId": "BOT2",
    }
    schwab.get_todays_orders.return_value = [order]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {
            "id": 2,
            "underlying": "SPX",
            "trade_date": "2026-06-25",
            "side": "EXIT",
            "status": "SUBMITTED",
            "broker_order_id": "BOT2",
            "trade_id": 99,
            "candidate_snapshot": {"exit_reason": "profit_take"},
        }
    ]
    trades = AsyncMock()
    trades.close_trade.return_value = True

    await _assert_broker_state_matches_db(
        schwab,
        "SPX",
        [
            {
                "id": 99,
                "entry_time": dt.datetime(2026, 6, 25, 14, 0, tzinfo=dt.timezone.utc),
                "entry_price": 2.00,
                "peak_value": 3.75,
                "lower_symbol": "SPXW  260625C06000000",
                "center_symbol": "SPXW  260625C06050000",
                "upper_symbol": "SPXW  260625C06100000",
                "quantity": 1,
            }
        ],
        intents,
        trades,
    )

    trades.close_trade.assert_awaited_once()
    assert trades.close_trade.await_args.args[0] == 99
    assert trades.close_trade.await_args.args[1] == 0.41


def test_broker_state_gate_records_unsafe_reason():
    gate = BrokerStateGate()

    gate.set_unsafe("unknown broker order")

    assert gate.unsafe
    assert gate.reason == "unknown broker order"
    gate.clear()
    assert not gate.unsafe
