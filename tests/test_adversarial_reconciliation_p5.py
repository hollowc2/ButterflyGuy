"""Independent adversarial verification of live SPX broker reconciliation.

Broker doubles exercise recovery and rejection without any external calls.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.core.config import ExecutionSettings
from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote
from butterfly_guy.db.queries import IntentStatusUpdate
from butterfly_guy.execution.order_manager import (
    ENTRY_PERSIST_TIMEOUT_SECONDS,
    ActiveEntry,
    AmbiguousOrderError,
    BrokerFillError,
    EntryOutcome,
    OrderManager,
    PartialFillError,
)
from butterfly_guy.scripts.run_live import (
    ActiveMonitor,
    BrokerStateGate,
    _assert_broker_state_matches_db,
    _reconcile_broker_state,
    broker_reconciler_loop,
)

TODAY = dt.date(2026, 6, 25)
LOWER = "SPXW  260625C06000000"
CENTER = "SPXW  260625C06050000"
UPPER = "SPXW  260625C06100000"
FILL_TIME_STR = "2026-06-25T14:31:00Z"
FILL_TIME_UTC = dt.datetime(2026, 6, 25, 14, 31, 0, tzinfo=dt.timezone.utc)
FILL_PRICE = 0.41
TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}


def butterfly_snapshot(quantity: int = 1, extra: tuple[dict, ...] = ()) -> dict:
    return {
        "securitiesAccount": {
            "positions": [
                {"longQuantity": quantity, "instrument": {"assetType": "OPTION", "symbol": LOWER}},
                {
                    "shortQuantity": 2 * quantity,
                    "instrument": {"assetType": "OPTION", "symbol": CENTER},
                },
                {"longQuantity": quantity, "instrument": {"assetType": "OPTION", "symbol": UPPER}},
                *extra,
            ]
        }
    }


def flat_snapshot() -> dict:
    return {"securitiesAccount": {"positions": []}}


def entry_payload(
    *,
    order_id: str | None = "55",
    status: str = "FILLED",
    quantity: int = 1,
    fill_time: str = FILL_TIME_STR,
    upper_price: float = 0.64,
    filled_quantity: int | None = None,
    include_activity: bool = True,
) -> dict:
    def leg(leg_id: int, symbol: str, instruction: str, qty: int) -> dict:
        return {
            "legId": leg_id,
            "instruction": instruction,
            "quantity": qty,
            "instrument": {"assetType": "OPTION", "symbol": symbol},
        }

    payload: dict = {
        "status": status,
        "orderType": "NET_DEBIT",
        "quantity": quantity,
        "filledQuantity": quantity if filled_quantity is None else filled_quantity,
        "remainingQuantity": 0,
        "orderLegCollection": [
            leg(1, LOWER, "BUY_TO_OPEN", quantity),
            leg(2, CENTER, "SELL_TO_OPEN", 2 * quantity),
            leg(3, UPPER, "BUY_TO_OPEN", quantity),
        ],
    }
    if include_activity:
        payload["orderActivityCollection"] = [
            {
                "executionLegs": [
                    {"legId": 1, "price": 0.05, "quantity": quantity, "time": fill_time},
                    {"legId": 2, "price": 0.14, "quantity": 2 * quantity, "time": fill_time},
                    {"legId": 3, "price": upper_price, "quantity": quantity, "time": fill_time},
                ]
            }
        ]
    if order_id is not None:
        payload["orderId"] = order_id
    return payload


def closing_payload(*, order_id: str = "OP1", quantity: int = 1) -> dict:
    def leg(leg_id: int, symbol: str, instruction: str, qty: int) -> dict:
        return {
            "legId": leg_id,
            "instruction": instruction,
            "quantity": qty,
            "instrument": {"assetType": "OPTION", "symbol": symbol},
        }

    return {
        "orderId": order_id,
        "status": "FILLED",
        "orderType": "NET_CREDIT",
        "quantity": quantity,
        "filledQuantity": quantity,
        "remainingQuantity": 0,
        "orderLegCollection": [
            leg(1, LOWER, "SELL_TO_CLOSE", quantity),
            leg(2, CENTER, "BUY_TO_CLOSE", 2 * quantity),
            leg(3, UPPER, "SELL_TO_CLOSE", quantity),
        ],
        "orderActivityCollection": [
            {
                "executionLegs": [
                    {
                        "legId": 1,
                        "price": 0.05,
                        "quantity": quantity,
                        "time": "2026-06-25T15:00:00Z",
                    },
                    {
                        "legId": 2,
                        "price": 0.14,
                        "quantity": 2 * quantity,
                        "time": "2026-06-25T15:00:00Z",
                    },
                    {
                        "legId": 3,
                        "price": 1.24,
                        "quantity": quantity,
                        "time": "2026-06-25T15:00:00Z",
                    },
                ]
            }
        ],
    }


def working_payload(*, order_id: str = "55", quantity: int = 1) -> dict:
    payload = entry_payload(order_id=order_id, status="WORKING", quantity=quantity)
    payload["filledQuantity"] = 0
    payload["remainingQuantity"] = quantity
    payload["orderActivityCollection"] = []
    return payload


def candidate_snapshot(**overrides) -> dict:
    base = {
        "direction": "CALL",
        "wing_width": 50,
        "center_strike": 6050.0,
        "lower_strike": 6000.0,
        "upper_strike": 6100.0,
        "lower_symbol": LOWER,
        "center_symbol": CENTER,
        "upper_symbol": UPPER,
    }
    base.update(overrides)
    return base


def entry_intent(**overrides) -> dict:
    base = {
        "id": 3,
        "underlying": "SPX",
        "trade_date": TODAY,
        "side": "ENTRY",
        "status": "FILLED",
        "broker_order_id": "55",
        "trade_id": None,
        "quantity": 1,
        "raw_broker_payload": entry_payload(),
        "candidate_snapshot": candidate_snapshot(),
    }
    base.update(overrides)
    return base


def open_trade(**overrides) -> dict:
    base = {
        "id": 7,
        "underlying": "SPX",
        "trade_date": TODAY,
        "direction": "CALL",
        "wing_width": 50,
        "center_strike": 6050.0,
        "lower_strike": 6000.0,
        "upper_strike": 6100.0,
        "entry_price": FILL_PRICE,
        "entry_time": FILL_TIME_UTC,
        "lower_symbol": LOWER,
        "center_symbol": CENTER,
        "upper_symbol": UPPER,
        "quantity": 1,
        "status": "OPEN",
        "peak_value": FILL_PRICE,
        "metadata": {},
    }
    base.update(overrides)
    return base


class MemoryTrades:
    def __init__(self, *rows: dict) -> None:
        self.rows = [copy.deepcopy(r) for r in rows]
        self.insert_calls: list[dict] = []
        self.close_calls: list[tuple] = []
        self.get_trades_for_date_hook = None

    async def get_open_trades(self, underlying: str) -> list[dict]:
        return [
            copy.deepcopy(r)
            for r in self.rows
            if r.get("underlying") == underlying and r.get("status", "OPEN") == "OPEN"
        ]

    async def get_trades_for_date(self, trade_date: dt.date, underlying: str) -> list[dict]:
        if self.get_trades_for_date_hook is not None:
            await self.get_trades_for_date_hook()
        return [
            copy.deepcopy(r)
            for r in self.rows
            if r.get("underlying") == underlying and r.get("trade_date") == trade_date
        ]

    async def insert_trade(self, trade: dict) -> int:
        self.insert_calls.append(copy.deepcopy(trade))
        tid = max((int(r["id"]) for r in self.rows), default=6) + 1
        self.rows.append({**copy.deepcopy(trade), "id": tid, "status": "OPEN"})
        return tid

    async def close_trade(
        self, trade_id, exit_price, exit_time, exit_reason, pnl, peak_value, metadata=None
    ) -> bool:
        self.close_calls.append((trade_id, exit_price, exit_reason, pnl))
        for row in self.rows:
            if row["id"] == trade_id and row.get("status") == "OPEN":
                row.update(
                    status="CLOSED",
                    exit_price=exit_price,
                    exit_time=exit_time,
                    exit_reason=exit_reason,
                    pnl=pnl,
                    peak_value=peak_value,
                    metadata={**(row.get("metadata") or {}), **(metadata or {})},
                )
                return True
        return False


class MemoryIntents:
    """In-memory intent table. Optionally mirrors the SQL terminal/execution guards."""

    def __init__(self, *rows: dict, guard: bool = False) -> None:
        self.rows = [copy.deepcopy(r) for r in rows]
        self.guard = guard
        self.updates: list[tuple] = []
        self.links: list[tuple] = []
        self.status_override = None

    async def intents_for_day(self, underlying: str, trade_date: dt.date) -> list[dict]:
        return [
            copy.deepcopy(r)
            for r in self.rows
            if r.get("underlying") == underlying and r.get("trade_date") == trade_date
        ]

    async def active_exit_intents_for_trades(
        self, underlying: str, trade_ids: list[int]
    ) -> list[dict]:
        return [
            copy.deepcopy(r)
            for r in self.rows
            if r.get("underlying") == underlying
            and r.get("side") == "EXIT"
            and r.get("trade_id") in trade_ids
            and r.get("status") not in TERMINAL
        ]

    @staticmethod
    def _has_execution(payload) -> bool:
        if not isinstance(payload, dict):
            return False
        text = repr(payload)
        try:
            if float(payload.get("filledQuantity") or 0) > 0:
                return True
        except (TypeError, ValueError):
            return True
        for child in payload.get("childOrderStrategies") or []:
            if isinstance(child, dict) and child.get("status") == "FILLED":
                return True
        return bool(text and False)

    async def update_broker_status(self, intent_id: int, status: str, payload=None):
        self.updates.append((intent_id, status, copy.deepcopy(payload)))
        row = next((r for r in self.rows if r["id"] == intent_id), None)
        if row is None:
            return IntentStatusUpdate(False, None)
        if self.status_override is not None:
            return self.status_override
        if self.guard:
            old_status = row.get("status")
            old_payload = row.get("raw_broker_payload")
            if (
                old_status in TERMINAL | {"REPLACED"}
                and status != old_status
                and status != "FILLED"
            ):
                return IntentStatusUpdate(False, old_status)
            if (
                self._has_execution(old_payload)
                and payload is not None
                and not self._has_execution(payload)
            ):
                return IntentStatusUpdate(False, old_status)
        row["status"] = status
        if payload is not None:
            row["raw_broker_payload"] = copy.deepcopy(payload)
        return IntentStatusUpdate(True, status)

    async def link_trade(self, intent_id: int, trade_id: int) -> None:
        self.links.append((intent_id, trade_id))
        for row in self.rows:
            if row["id"] == intent_id:
                row["trade_id"] = trade_id


class RecordingNotifier:
    def __init__(self, retry_hook=None, resolve_hook=None) -> None:
        self.notifications: list[tuple[str, float]] = []
        self.resolutions: list[str] = []
        self.retry_hook = retry_hook
        self.resolve_hook = resolve_hook

    async def notify_critical(self, condition: str) -> bool:
        self.notifications.append((condition, time.monotonic()))
        return True

    async def retry_pending_resolutions(self) -> None:
        if self.retry_hook is not None:
            await self.retry_hook()

    async def resolve_critical(self, condition: str) -> bool:
        self.resolutions.append(condition)
        if self.resolve_hook is not None:
            await self.resolve_hook(condition)
        return True


def schwab_double(snapshot: dict, orders: list[dict]) -> AsyncMock:
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = snapshot
    schwab.get_todays_orders.return_value = orders
    return schwab


async def monitor_worker() -> None:
    await asyncio.Event().wait()


def track_worker(monitor: ActiveMonitor, trade_id: int = 7):
    worker = asyncio.create_task(monitor_worker())
    monitor.track(trade_id, worker)
    return worker


async def cleanup_tasks(*tasks):
    for task in tasks:
        if task is not None and not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# Defect probes (asserted safety invariant; these fail on current production)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_defect_startup_accepts_canceled_execution_on_flat_broker():
    """A CANCELED order with filledQuantity>0 is unresolved execution at startup."""
    order = {**entry_payload(order_id="99"), "status": "CANCELED"}
    schwab = schwab_double(flat_snapshot(), [order])
    trades = MemoryTrades()
    intents = MemoryIntents()
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [],
            intents,
            trades,
            trade_date=TODAY,
            allow_repair=True,
        )


@pytest.mark.asyncio
async def test_defect_startup_accepts_durable_canceled_execution_with_flat_broker():
    """Durable intent payload with execution evidence must not be ignored at startup."""
    canceled_exec = {**entry_payload(order_id="99"), "status": "CANCELED"}
    intent = entry_intent(
        id=4,
        broker_order_id="99",
        status="CANCELED",
        raw_broker_payload=canceled_exec,
    )
    schwab = schwab_double(flat_snapshot(), [])
    trades = MemoryTrades()
    intents = MemoryIntents(intent)
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [],
            intents,
            trades,
            trade_date=TODAY,
            allow_repair=True,
        )


@pytest.mark.asyncio
async def test_defect_startup_exit_repair_skips_competing_unresolved_entry_intent():
    """Repairing a filled exit must still refuse a competing unresolved entry intent."""
    exit_intent = {
        "id": 8,
        "underlying": "SPX",
        "trade_date": TODAY,
        "side": "EXIT",
        "status": "FILLED",
        "broker_order_id": "OP1",
        "trade_id": 7,
        "quantity": 1,
        "raw_broker_payload": closing_payload(order_id="OP1"),
        "candidate_snapshot": {"exit_reason": "profit_take"},
    }
    competing = entry_intent(
        id=9,
        broker_order_id="BOT2",
        status="SUBMITTED",
        trade_id=None,
        raw_broker_payload={},
    )
    schwab = schwab_double(flat_snapshot(), [closing_payload(order_id="OP1")])
    trades = MemoryTrades(open_trade())
    intents = MemoryIntents(exit_intent, competing)
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            await trades.get_open_trades("SPX"),
            intents,
            trades,
            trade_date=TODAY,
            allow_repair=True,
        )


@pytest.mark.asyncio
async def test_defect_startup_ignores_unknown_working_order_without_legs():
    """An actionable unknown working order with unreadable legs must refuse startup."""
    schwab = schwab_double(flat_snapshot(), [{"orderId": "99", "status": "WORKING"}])
    trades = MemoryTrades()
    intents = MemoryIntents()
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [],
            intents,
            trades,
            trade_date=TODAY,
            allow_repair=True,
        )


@pytest.mark.asyncio
async def test_defect_runtime_ignores_known_id_in_terminal_multi_node_tree():
    """A CANCELED multi-node order tree naming the FILLED order id contradicts it."""
    trade = open_trade()
    intents = MemoryIntents(entry_intent(trade_id=7))
    parent = {
        "orderId": "55",
        "status": "CANCELED",
        "filledQuantity": 0,
        "orderLegCollection": entry_payload()["orderLegCollection"],
        "childOrderStrategies": [
            {
                "orderId": "56",
                "status": "CANCELED",
                "filledQuantity": 0,
                "orderLegCollection": closing_payload()["orderLegCollection"],
            }
        ],
    }
    schwab = schwab_double(butterfly_snapshot(), [parent])
    trades = MemoryTrades(trade)
    monitor = ActiveMonitor()
    monitor.track(7, asyncio.current_task())
    with pytest.raises(RuntimeError):
        await _reconcile_broker_state(
            schwab,
            "SPX",
            None,
            intents,
            trades,
            None,
            TODAY,
            allow_repair=False,
            active_monitor=monitor,
            active_entry=ActiveEntry(),
        )


@pytest.mark.asyncio
async def test_defect_runtime_clears_gate_after_observed_working_order_omitted(monkeypatch):
    """A previously observed unresolved working order cannot be forgotten by omission."""
    working = working_payload(order_id="99")
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = flat_snapshot()
    schwab.get_todays_orders.side_effect = [[working], []]
    trades = MemoryTrades()
    intents = MemoryIntents()
    gate = BrokerStateGate()
    passes = 0

    async def fake_sleep(_seconds):
        nonlocal passes
        passes += 1
        if passes >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    set_readiness(None)
    try:
        with pytest.raises(asyncio.CancelledError):
            await broker_reconciler_loop(schwab, "SPX", trades, intents, gate)
        assert gate.unsafe
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
    finally:
        set_readiness(None)


@pytest.mark.asyncio
async def test_defect_runtime_clears_gate_when_hazard_appears_during_closed_trades_read(
    monkeypatch,
):
    """A broker hazard introduced during the closed-trades DB await must not be accepted."""
    trade = open_trade()
    trades = MemoryTrades(trade)
    intents = MemoryIntents()
    monitor = ActiveMonitor()
    worker = track_worker(monitor, 7)
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = flat_snapshot()
    schwab.get_todays_orders.return_value = [closing_payload(order_id="OP1")]
    hazard = working_payload(order_id="HAZ")
    seen_states = []

    async def closed_read_hook():
        schwab.get_todays_orders.return_value = [hazard]

    trades.get_trades_for_date_hook = closed_read_hook
    gate = BrokerStateGate()
    gate.set_unsafe("prior failure")
    set_readiness("broker_reconciliation_unsafe")

    async def fake_sleep(_seconds):
        seen_states.append((gate.unsafe, readiness_snapshot()))
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    try:
        with pytest.raises(asyncio.CancelledError):
            await broker_reconciler_loop(
                schwab,
                "SPX",
                trades,
                intents,
                gate,
                active_monitor=monitor,
            )
        assert seen_states == [(True, (False, "broker_reconciliation_unsafe"))]
    finally:
        await cleanup_tasks(worker)
        set_readiness(None)


@pytest.mark.asyncio
async def test_defect_runtime_resolves_and_clears_when_monitor_dies_during_notification(
    monkeypatch,
):
    """A monitor lost during awaited notification retries must not yield a resolved gate."""
    trade = open_trade()
    intents = MemoryIntents(entry_intent(trade_id=7))
    schwab = schwab_double(butterfly_snapshot(), [entry_payload()])
    trades = MemoryTrades(trade)
    monitor = ActiveMonitor()
    worker = track_worker(monitor, 7)

    async def kill_monitor():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    notifier = RecordingNotifier(retry_hook=kill_monitor)
    gate = BrokerStateGate()
    gate.set_unsafe("prior failure")
    set_readiness("broker_reconciliation_unsafe")

    async def fake_sleep(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    try:
        with pytest.raises(asyncio.CancelledError):
            await broker_reconciler_loop(
                schwab,
                "SPX",
                trades,
                intents,
                gate,
                critical_notifier=notifier,
                active_monitor=monitor,
            )
        assert gate.unsafe
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
        assert notifier.resolutions == []
    finally:
        await cleanup_tasks(worker)
        set_readiness(None)


@pytest.mark.asyncio
async def test_defect_canceled_execution_overwritten_by_conflicting_filled_payload():
    """Later FILLED broker evidence must not silently replace differing confirmed executions."""
    from butterfly_guy.scripts.run_live import _sync_runtime_intents

    old_canceled = {**entry_payload(order_id="55", upper_price=0.64), "status": "CANCELED"}
    new_filled = entry_payload(order_id="55", upper_price=0.74)  # net 0.51 vs 0.41
    intent = entry_intent(status="CANCELED", raw_broker_payload=old_canceled)
    intents = MemoryIntents(intent, guard=True)

    async def read_intents():
        return await intents.intents_for_day("SPX", TODAY)

    with pytest.raises(RuntimeError):
        await _sync_runtime_intents(
            intents,
            read_intents,
            await read_intents(),
            {"55": new_filled},
            "SPX",
        )


# ---------------------------------------------------------------------------
# Positive safety experiments
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_unmanaged_open_position_rejected():
    schwab = schwab_double(butterfly_snapshot(), [entry_payload()])
    trades = MemoryTrades(open_trade())
    intents = MemoryIntents(entry_intent(trade_id=7))
    notifier = RecordingNotifier()
    with pytest.raises(RuntimeError, match="unmanaged"):
        await _reconcile_broker_state(
            schwab,
            "SPX",
            None,
            intents,
            trades,
            notifier,
            TODAY,
            allow_repair=False,
            active_entry=ActiveEntry(),
            active_monitor=ActiveMonitor(),
        )
    assert notifier.notifications and notifier.notifications[0][0] == "reconciliation_failure"


@pytest.mark.asyncio
async def test_runtime_delayed_ack_working_order_is_pending_not_unsafe():
    entry = ActiveEntry()
    entry.begin(3)
    entry.bind_order("55")
    intent = entry_intent(
        status="SUBMITTING",
        broker_order_id=None,
        raw_broker_payload={},
    )
    schwab = schwab_double(flat_snapshot(), [working_payload(order_id="55")])
    trades = MemoryTrades()
    intents = MemoryIntents(intent)
    accepted = await _assert_broker_state_matches_db(
        schwab,
        "SPX",
        [],
        intents,
        trades,
        trade_date=TODAY,
        allow_repair=False,
        active_entry=entry,
        active_monitor=ActiveMonitor(),
    )
    assert accepted is not None and accepted.pending_entry


@pytest.mark.asyncio
async def test_runtime_rejects_missing_and_contradictory_order_ids():
    # Missing id on an actionable working order.
    order = working_payload(order_id=None)
    schwab = schwab_double(flat_snapshot(), [order])
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [],
            MemoryIntents(),
            MemoryTrades(),
            trade_date=TODAY,
            allow_repair=False,
        )
    # Contradictory node ids.
    bad = working_payload(order_id="55")
    bad["order_id"] = "56"
    bad["status"] = "CANCELED"
    bad["filledQuantity"] = 0
    bad["orderActivityCollection"] = []
    schwab2 = schwab_double(flat_snapshot(), [bad])
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab2,
            "SPX",
            [],
            MemoryIntents(),
            MemoryTrades(),
            trade_date=TODAY,
            allow_repair=False,
        )


@pytest.mark.asyncio
async def test_runtime_rejects_mixed_actionable_child_orders():
    parent = {
        "orderId": "55",
        "status": "CANCELED",
        "filledQuantity": 0,
        "orderLegCollection": entry_payload()["orderLegCollection"],
        "childOrderStrategies": [working_payload(order_id="56")],
    }
    schwab = schwab_double(flat_snapshot(), [parent])
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [],
            MemoryIntents(),
            MemoryTrades(),
            trade_date=TODAY,
            allow_repair=False,
        )


@pytest.mark.asyncio
async def test_runtime_rejects_canceled_order_with_executed_quantity():
    order = {**entry_payload(order_id="99"), "status": "CANCELED"}
    schwab = schwab_double(flat_snapshot(), [order])
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [],
            MemoryIntents(),
            MemoryTrades(),
            trade_date=TODAY,
            allow_repair=False,
        )


@pytest.mark.asyncio
async def test_runtime_positions_visible_before_filled_history_starts_deadline(monkeypatch):
    entry = ActiveEntry()
    owner_task = asyncio.create_task(asyncio.Event().wait())
    try:
        # The owner task owns the attempt.
        owner_task.cancel()
        await asyncio.gather(owner_task, return_exceptions=True)

        async def owner():
            aid = entry.begin(3)
            entry.bind_order("55", attempt_id=aid)
            await asyncio.Event().wait()

        owner_task = asyncio.create_task(owner())
        await asyncio.sleep(0)
        intent = entry_intent(
            status="SUBMITTING",
            broker_order_id=None,
            raw_broker_payload={},
        )
        schwab = schwab_double(butterfly_snapshot(), [working_payload(order_id="55")])
        trades = MemoryTrades()
        intents = MemoryIntents(intent)
        called = []

        async def fake_wait(intent_id, order_id, *, attempt_id):
            snap = entry.snapshot()
            called.append((intent_id, order_id, snap.first_fill_observed_at, snap.deadline))
            raise TimeoutError("deadline")

        monkeypatch.setattr(entry, "wait_for_persistence", fake_wait)
        with pytest.raises(TimeoutError):
            await _reconcile_broker_state(
                schwab,
                "SPX",
                None,
                intents,
                trades,
                None,
                TODAY,
                allow_repair=False,
                active_entry=entry,
                active_monitor=ActiveMonitor(),
            )
        assert len(called) == 1
        intent_id, order_id, first, deadline = called[0]
        assert (intent_id, order_id) == (3, "55")
        assert first is not None and deadline == pytest.approx(
            first + ENTRY_PERSIST_TIMEOUT_SECONDS
        )
    finally:
        await cleanup_tasks(owner_task)


@pytest.mark.asyncio
async def test_runtime_monitor_cancel_during_closed_trade_read_rejected():
    trade = open_trade()
    trades = MemoryTrades(trade)
    intents = MemoryIntents()
    monitor = ActiveMonitor()
    worker = track_worker(monitor, 7)

    async def cancel_worker():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    trades.get_trades_for_date_hook = cancel_worker
    schwab = schwab_double(flat_snapshot(), [closing_payload(order_id="OP1")])
    with pytest.raises(RuntimeError, match="monitor"):
        await _reconcile_broker_state(
            schwab,
            "SPX",
            None,
            intents,
            trades,
            None,
            TODAY,
            allow_repair=False,
            active_monitor=monitor,
            active_entry=ActiveEntry(),
        )
    await cleanup_tasks(worker)


@pytest.mark.asyncio
async def test_rapid_close_during_entry_handoff_is_accepted_without_db_write():
    trade = open_trade()
    trades = MemoryTrades(trade)
    intents = MemoryIntents(entry_intent(trade_id=7))
    entry = ActiveEntry()
    monitor = ActiveMonitor()
    worker = track_worker(monitor, 7)
    allow_clear = asyncio.Event()
    handoff_started = asyncio.Event()

    async def owner():
        aid = entry.begin(3)
        entry.bind_order("55", attempt_id=aid)
        handoff_started.set()
        await allow_clear.wait()
        monitor.track(7, worker)
        entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=aid)

    owner_task = asyncio.create_task(owner())
    await asyncio.wait_for(handoff_started.wait(), timeout=1)
    real_wait = entry.wait_for_persistence
    waiting = asyncio.Event()

    async def signal_wait(intent_id, order_id, *, attempt_id):
        waiting.set()
        return await real_wait(intent_id, order_id, attempt_id=attempt_id)

    entry.wait_for_persistence = signal_wait  # type: ignore[method-assign]
    schwab = schwab_double(
        flat_snapshot(),
        [entry_payload(order_id="55"), closing_payload(order_id="OP1")],
    )
    reconcile = asyncio.create_task(
        _reconcile_broker_state(
            schwab,
            "SPX",
            None,
            intents,
            trades,
            None,
            TODAY,
            allow_repair=False,
            active_entry=entry,
            active_monitor=monitor,
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=1)
        allow_clear.set()
        acceptance = await asyncio.wait_for(reconcile, timeout=2)
        assert acceptance is not None
        assert acceptance.monitor == (7, worker)
        assert trades.insert_calls == [] and trades.close_calls == []
    finally:
        allow_clear.set()
        await cleanup_tasks(reconcile, owner_task, worker)


@pytest.mark.asyncio
async def test_startup_repairs_unlinked_entry_and_rejects_duplicates():
    schwab = schwab_double(butterfly_snapshot(), [entry_payload()])
    trades = MemoryTrades(open_trade())
    intents = MemoryIntents(entry_intent(trade_id=None))
    await _assert_broker_state_matches_db(
        schwab,
        "SPX",
        await trades.get_open_trades("SPX"),
        intents,
        trades,
        trade_date=TODAY,
        allow_repair=True,
    )
    assert trades.insert_calls == []
    assert intents.links == [(3, 7)]

    duplicate = MemoryIntents(
        entry_intent(id=3, broker_order_id="55", trade_id=None),
        entry_intent(id=4, broker_order_id="55", trade_id=None),
    )
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            await trades.get_open_trades("SPX"),
            duplicate,
            trades,
            trade_date=TODAY,
            allow_repair=True,
        )


@pytest.mark.asyncio
async def test_active_entry_deadline_late_completion_and_owner_replacement(monkeypatch):
    now = 100.0
    monkeypatch.setattr("butterfly_guy.execution.order_manager.monotonic", lambda: now)
    entry = ActiveEntry()
    aid = entry.begin(42)
    entry.bind_order("ORD1", attempt_id=aid)
    entry.observe_fill(42, order_id="ORD1", attempt_id=aid)
    now = 110.0  # deadline exactly reached
    final = entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=aid)
    assert final.outcome is EntryOutcome.TIMED_OUT
    assert final.deadline_expired is True
    assert final.completed_on_time is False

    new_id = entry.begin(43)
    entry.bind_order("ORD43", attempt_id=new_id)
    old_id = entry.begin(44)  # replacement of still-active attempt
    replacement = entry.get_attempt(new_id)
    assert replacement.outcome is EntryOutcome.REPLACED
    assert entry.attempt_id == old_id
    assert not await entry.wait_for_persistence(43, "ORD43")
    entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=old_id)
    assert entry.snapshot() is None


@pytest.mark.asyncio
async def test_actual_ten_second_deadline_and_fifteen_second_interval(monkeypatch):
    """Uses the real 10s entry persistence deadline and 15s reconciler interval."""
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    trade = open_trade()
    intent = entry_intent(trade_id=7)
    schwab = schwab_double(butterfly_snapshot(), [entry_payload(order_id="55")])
    trades = MemoryTrades(trade)
    intents = MemoryIntents(intent)
    entry = ActiveEntry()
    monitor = ActiveMonitor()
    gate = BrokerStateGate()
    stop = asyncio.Event()
    owner_started = asyncio.Event()
    second_notification = asyncio.Event()
    notifier = RecordingNotifier()
    original_notify = notifier.notify_critical

    async def notify(condition):
        result = await original_notify(condition)
        if len(notifier.notifications) >= 2:
            second_notification.set()
        return result

    notifier.notify_critical = notify  # type: ignore[method-assign]
    set_readiness(None)

    async def owner():
        aid = entry.begin(3)
        entry.bind_order("55", attempt_id=aid)
        owner_started.set()
        await stop.wait()

    owner_task = asyncio.create_task(owner())
    reconciler = None
    try:
        await asyncio.wait_for(owner_started.wait(), timeout=1)
        started = time.monotonic()
        reconciler = asyncio.create_task(
            broker_reconciler_loop(
                schwab,
                "SPX",
                trades,
                intents,
                gate,
                interval_seconds=15,
                critical_notifier=notifier,
                active_monitor=monitor,
                active_entry=entry,
            )
        )
        await asyncio.wait_for(second_notification.wait(), timeout=45)
        elapsed_first = notifier.notifications[0][1] - started
        delta = notifier.notifications[1][1] - notifier.notifications[0][1]
        assert 9.0 <= elapsed_first <= 14.0, elapsed_first
        assert 14.0 <= delta <= 19.0, delta
        assert gate.unsafe
        assert readiness_snapshot()[1] == "broker_reconciliation_unsafe"
        assert monitor.trade_id is None
        assert not owner_task.done() and not owner_task.cancelled()
        assert notifier.notifications[0][0] == "reconciliation_failure"
        assert notifier.notifications[1][0] == "reconciliation_failure"
    finally:
        stop.set()
        await cleanup_tasks(reconciler, owner_task)
        entry.clear()
        set_readiness(None)


# ---------------------------------------------------------------------------
# OrderManager normal / post-cancel paths with real active ownership
# ---------------------------------------------------------------------------


def _settings(**overrides) -> ExecutionSettings:
    defaults = dict(
        price_ladder_step=0.05,
        price_ladder_steps=4,
        retry_interval_seconds=2,
        order_timeout_seconds=300,
        paper_trading=False,
        paper_fill_buffer=0.0,
        paper_slippage_per_spread=0.0,
        paper_commission_per_contract=0.0,
        paper_min_oi_per_leg=0,
    )
    defaults.update(overrides)
    return ExecutionSettings(**defaults)


def _candidate() -> ButterflyCandidate:
    exp = TODAY

    def q(strike: float) -> OptionQuote:
        return OptionQuote(
            symbol=f"SPXW_{strike}",
            underlying="SPX",
            expiration=exp,
            strike=strike,
            option_type="PUT",
            bid=1.0,
            ask=1.2,
            mark=1.1,
        )

    candidate = ButterflyCandidate(
        direction="PUT",
        wing_width=50,
        center_strike=5950.0,
        lower_strike=5900.0,
        upper_strike=6000.0,
        cost=2.5,
        max_profit=10.0,
        reward_risk=5.0,
        lower_be=5905.0,
        upper_be=5995.0,
        distance_from_spot=0.5,
        spot_price=5950.0,
        lower_quote=q(5900.0),
        center_quote=q(5950.0),
        upper_quote=q(6000.0),
    )
    candidate.lower_symbol = candidate.lower_quote.symbol
    candidate.center_symbol = candidate.center_quote.symbol
    candidate.upper_symbol = candidate.upper_quote.symbol
    return candidate


def _chain(expiration: dt.date) -> dict:
    def row(strike: float, mark: float) -> list[dict]:
        return [{"symbol": f"SPXW_{strike}", "mark": mark, "bid": mark - 0.1, "ask": mark + 0.1}]

    return {
        "putExpDateMap": {
            f"{expiration}:0": {
                "5900.0": row(5900.0, 1.1),
                "5950.0": row(5950.0, 1.5),
                "6000.0": row(6000.0, 2.4),
            }
        }
    }


async def _order_manager(settings: ExecutionSettings):
    schwab = MagicMock()
    schwab.get_option_chain = AsyncMock(side_effect=lambda _s, exp: _chain(exp))
    schwab.place_order = AsyncMock(return_value="ORD1")
    schwab.cancel_order = AsyncMock()
    schwab.get_order_status = AsyncMock(return_value=entry_payload(order_id="ORD1"))
    schwab.get_todays_orders = AsyncMock(return_value=[])
    schwab.get_account_snapshot = AsyncMock(return_value=flat_snapshot())
    builder = MagicMock()
    builder.build_butterfly_open = MagicMock(return_value={})
    builder.build_butterfly_close = MagicMock(return_value={})
    om = OrderManager(settings, schwab, builder, "SPX")
    om.active_entry = ActiveEntry()
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    om.intent_queries.mark_broker_order_id.return_value = IntentStatusUpdate(True, "SUBMITTED")
    om.intent_queries.update_broker_status.side_effect = lambda _, status, *args: (
        IntentStatusUpdate(True, status)
    )
    return om, schwab


@pytest.mark.asyncio
async def test_normal_and_post_cancel_entry_paths_keep_attempt_until_handoff(monkeypatch):
    from butterfly_guy.execution import order_manager as om_mod

    monkeypatch.setattr(om_mod, "session_date", lambda: TODAY)
    monkeypatch.setattr(om_mod, "get_0dte_expiration", lambda: TODAY)
    for post_cancel, retry in ((False, 2), (True, 0)):
        om, schwab = await _call_order_manager(_settings(retry_interval_seconds=retry))
        result = await om.execute_single_attempt(_call_candidate(), 2.5)
        assert result is not None
        assert result["intent_id"] == 42
        assert bool(result.get("post_cancel")) is post_cancel
        assert schwab.cancel_order.await_count == int(post_cancel)
        snap = om.active_entry.snapshot()
        assert snap is not None and snap.is_active
        assert snap.order_id == "ORD1" and snap.order_id_persisted
        assert snap.first_fill_observed_at is not None and snap.deadline is not None
        assert snap.deadline - snap.first_fill_observed_at == pytest.approx(
            ENTRY_PERSIST_TIMEOUT_SECONDS
        )
        final = om.active_entry.clear(outcome=EntryOutcome.SUCCEEDED)
        assert final is not None and final.outcome is EntryOutcome.SUCCEEDED


@pytest.mark.asyncio
async def test_runtime_stale_working_observation_does_not_reopen_filled_intent():
    trade = open_trade()
    intents = MemoryIntents(entry_intent(trade_id=7))
    schwab = schwab_double(butterfly_snapshot(), [working_payload(order_id="55")])
    trades = MemoryTrades(trade)
    monitor = ActiveMonitor()
    monitor.track(7, asyncio.current_task())
    with pytest.raises(RuntimeError):
        await _reconcile_broker_state(
            schwab,
            "SPX",
            None,
            intents,
            trades,
            None,
            TODAY,
            allow_repair=False,
            active_monitor=monitor,
            active_entry=ActiveEntry(),
        )
    assert intents.rows[0]["status"] == "FILLED"
    assert not any(update[1] == "WORKING" for update in intents.updates)


@pytest.mark.parametrize("conflict", ["durable-fill", "executed-cancel", "late-refusal"])
async def test_entry_must_not_report_unfilled_after_execution(conflict):
    from butterfly_guy.execution.order_manager import AmbiguousOrderError, PartialFillError

    om, broker = await _order_manager(_settings())
    empty = {**working_payload(order_id="ORD1"), "status": "CANCELED"}
    first = (
        entry_payload(order_id="ORD1", status="CANCELED")
        if (conflict == "executed-cancel")
        else empty
    )
    broker.get_order_status.side_effect = [first, empty]
    calls = []

    async def update(_, status, payload=None):
        calls.append(status)
        if conflict == "durable-fill" or (conflict == "late-refusal" and len(calls) == 3):
            return IntentStatusUpdate(False, "FILLED")
        return IntentStatusUpdate(True, status)

    om.intent_queries.update_broker_status.side_effect = update
    with pytest.raises((AmbiguousOrderError, PartialFillError)):
        await om.execute_single_attempt(_candidate(), 2.5)
    assert broker.place_order.await_count == 1
    assert om.active_entry.latest_snapshot().outcome is EntryOutcome.FAILED


@pytest.mark.parametrize("case", ["flat", "extra", "mixed", "date", "blank"])
async def test_startup_refuses_unaccounted_fill_before_repair(case):
    payload = entry_payload()
    if case == "mixed":
        payload["childOrderStrategies"] = [working_payload(order_id="foreign")]
    if case == "date":
        payload = entry_payload(fill_time="2026-06-24T14:31:00Z")
    if case == "blank":
        payload["orderId"] = " "
    broker = schwab_double(
        flat_snapshot() if case == "flat" else butterfly_snapshot(),
        [entry_payload(order_id="foreign")] if case == "extra" else [],
    )
    trades = MemoryTrades()
    intents = MemoryIntents(entry_intent(raw_broker_payload=payload))
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(broker, "SPX", [], intents, trades, TODAY)
    assert not trades.insert_calls and not intents.links


async def test_closed_trade_generic_evidence_is_the_exit():
    from butterfly_guy.execution.order_manager import parse_broker_fill

    entry = parse_broker_fill(entry_payload(), 1)
    exit_fill = parse_broker_fill(closing_payload(), 1)
    metadata = {
        "entry_broker_fill_evidence": entry.evidence,
        "broker_fill_evidence": exit_fill.evidence,
        "exit_broker_fill_evidence": exit_fill.evidence,
        "exit_order_id": "OP1",
    }
    trades = MemoryTrades(
        open_trade(
            status="CLOSED",
            metadata=metadata,
            exit_time=exit_fill.execution_time,
            exit_price=exit_fill.net_fill_price,
        )
    )
    broker = schwab_double(flat_snapshot(), [entry_payload(), closing_payload()])
    intents = MemoryIntents(entry_intent(trade_id=7))
    for startup in (True, False):
        await _assert_broker_state_matches_db(broker, "SPX", [], intents, trades, TODAY, startup)
    trades.rows[0]["metadata"]["entry_broker_fill_evidence"] = exit_fill.evidence
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(broker, "SPX", [], intents, trades, TODAY, False)


@pytest.mark.parametrize("completed", [109, 110])
async def test_owner_cleanup_during_sync_preserves_original_deadline(monkeypatch, completed):
    clock = [100]
    monkeypatch.setattr("butterfly_guy.execution.order_manager.monotonic", lambda: clock[0])
    entry = ActiveEntry()
    entry.begin(3)
    entry.bind_order("55")
    trades = MemoryTrades()
    monitor = ActiveMonitor()
    broker = schwab_double(butterfly_snapshot(), [entry_payload()])
    intents = MemoryIntents(entry_intent(status="SUBMITTED", raw_broker_payload=None))
    update = intents.update_broker_status

    async def finish(*args):
        assert entry.snapshot().deadline == 110
        trades.rows.append(open_trade())
        intents.rows[0]["trade_id"] = 7
        monitor.track(7, asyncio.current_task())
        clock[0] = completed
        entry.complete(3, "55")
        return await update(*args)

    intents.update_broker_status = finish

    async def check():
        await _assert_broker_state_matches_db(
            broker,
            "SPX",
            None,
            intents,
            trades,
            TODAY,
            False,
            entry,
            monitor,
        )

    if completed == 110:
        with pytest.raises(TimeoutError):
            await check()
    await check()


@pytest.mark.parametrize("repairable", [False, True])
async def test_startup_defers_recovery_until_monitor_and_keeps_manual_gate(monkeypatch, repairable):
    set_readiness(None)
    from butterfly_guy.scripts.run_live import _startup_live_rows

    gate = BrokerStateGate()
    notifier = RecordingNotifier()
    trades = MemoryTrades(open_trade())
    payload = entry_payload()
    if not repairable:
        payload.pop("orderId")
    intents = MemoryIntents(entry_intent(raw_broker_payload=payload))
    broker = schwab_double(butterfly_snapshot(), [])
    monitor = ActiveMonitor()
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    try:
        adopted = await _startup_live_rows(
            broker, "SPX", TODAY, [open_trade()], intents, trades, gate, notifier,
        )
        assert adopted == [open_trade()]
        assert gate.unsafe and not notifier.resolutions
        assert gate.requires_review is not repairable
        assert intents.links == ([(3, 7)] if repairable else [])
        monitor.track(7, asyncio.current_task())
        # Even subsequent valid evidence must not auto-clear a manual hold.
        intents.rows[0].update(trade_id=7, raw_broker_payload=entry_payload())
        with pytest.raises(asyncio.CancelledError):
            await broker_reconciler_loop(
                broker, "SPX", trades, intents, gate, critical_notifier=notifier,
                active_monitor=monitor,
            )
        assert gate.unsafe is not repairable
        assert bool(notifier.resolutions) == repairable
        if not repairable:
            assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
            assert notifier.notifications
    finally:
        set_readiness(None)


async def test_manage_only_rejects_foreign_working_order():
    from butterfly_guy.scripts.run_live import _startup_live_rows

    gate = BrokerStateGate()
    broker = schwab_double(butterfly_snapshot(), [working_payload(order_id="99")])
    intents = MemoryIntents(entry_intent())
    try:
        with pytest.raises(RuntimeError, match="unknown active"):
            await _startup_live_rows(
                broker, "SPX", TODAY, [open_trade()], intents, MemoryTrades(open_trade()),
                gate, RecordingNotifier(),
            )
        assert gate.unsafe and not intents.links
    finally:
        set_readiness(None)


@pytest.mark.parametrize("recovered", [False, True])
async def test_gate_revision_stops_admitted_walk_even_if_cleared(monkeypatch, recovered):
    from butterfly_guy.execution.order_manager import EntryWalkStoppedError
    from butterfly_guy.scripts.run_live import entry_loop

    om, broker = await _order_manager(_settings())
    gate = BrokerStateGate()

    async def insert(**kwargs):
        gate.set_unsafe("new order")
        if recovered:
            gate.clear()
        return 42

    om.intent_queries.create_intent.side_effect = insert

    async def admitted():
        with pytest.raises(EntryWalkStoppedError, match="safety gate"):
            await om.execute_single_attempt(_candidate(), 2.5, entry_can_submit=lambda: True)
        raise asyncio.CancelledError

    service = MagicMock(attempt_entry=admitted)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    with pytest.raises(asyncio.CancelledError):
        await entry_loop(service, MagicMock(), broker_gate=gate, active_entry=om.active_entry)
    broker.place_order.assert_not_awaited()
    om.intent_queries.cancel_unsent_entry.assert_awaited_once_with(42)


async def test_durable_execution_appearing_during_prechecks_prevents_submit():
    from butterfly_guy.execution.order_manager import AmbiguousOrderError

    om, broker = await _order_manager(_settings())
    om.intent_queries.intents_for_day.return_value = [entry_intent()]
    with pytest.raises(AmbiguousOrderError):
        await om.execute_single_attempt(_candidate(), 2.5)
    broker.place_order.assert_not_awaited()
    om.intent_queries.cancel_unsent_entry.assert_awaited_once_with(42)


async def test_completed_ack_during_history_requires_fresh_ownership():
    entry, monitor = ActiveEntry(), ActiveMonitor()
    broker = schwab_double(flat_snapshot(), [])
    trades, intents = MemoryTrades(), MemoryIntents()

    async def complete():
        if entry.latest_snapshot() is not None:
            return [entry_payload()]
        entry.begin(3)
        entry.bind_order("55")
        entry.observe_fill(3)
        trades.rows.append(open_trade())
        intents.rows.append(entry_intent(trade_id=7))
        monitor.track(7, asyncio.current_task())
        entry.complete(3, "55")
        broker.get_account_snapshot.return_value = butterfly_snapshot()
        return [working_payload()]

    broker.get_todays_orders.side_effect = complete
    accepted = await _assert_broker_state_matches_db(
        broker, "SPX", None, intents, trades, TODAY, False, entry, monitor,
        unresolved_working=set(),
    )
    assert accepted.monitor == monitor.ownership and not accepted.pending_entry
    assert broker.get_todays_orders.await_count == 2


async def test_persistence_deadline_latches_while_reconciler_is_asleep(monkeypatch):
    set_readiness(None)
    from butterfly_guy.scripts.run_live import entry_loop

    gate, entry = BrokerStateGate(), ActiveEntry()
    waiting = asyncio.Event()

    async def persist():
        entry.begin(3)
        entry.bind_order("55")
        entry.observe_fill(3)
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("butterfly_guy.execution.order_manager.ENTRY_PERSIST_TIMEOUT_SECONDS", .02)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    task = asyncio.create_task(entry_loop(
        MagicMock(attempt_entry=persist), MagicMock(), broker_gate=gate, active_entry=entry,
    ))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        await asyncio.sleep(.05)
        assert gate.unsafe and not task.done()
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
        assert entry.snapshot().is_expired()
    finally:
        await cleanup_tasks(task)
        set_readiness(None)


# ---------------------------------------------------------------------------
# P0/P1 remediation regressions (reproduced from independent review probes)
# ---------------------------------------------------------------------------


def _matched_entry_payload(candidate=None, *, order_id: str = "55", **kwargs) -> dict:
    """Entry payload whose leg symbols match the given candidate."""
    cand = candidate or _candidate()
    payload = entry_payload(order_id=order_id, **kwargs)
    for sym, leg in zip(
        (cand.lower_symbol, cand.center_symbol, cand.upper_symbol),
        payload["orderLegCollection"],
        strict=True,
    ):
        leg["instrument"]["symbol"] = sym
    return payload


def _call_candidate() -> ButterflyCandidate:
    def q(strike: float, symbol: str) -> OptionQuote:
        return OptionQuote(symbol, "SPX", TODAY, strike, "CALL", 1.0, 1.2, 1.1)

    c = ButterflyCandidate(
        direction="CALL",
        wing_width=50,
        center_strike=6050.0,
        lower_strike=6000.0,
        upper_strike=6100.0,
        cost=1.0,
        max_profit=49.0,
        reward_risk=49.0,
        lower_be=6001.0,
        upper_be=6099.0,
        distance_from_spot=0.5,
        spot_price=6050.0,
        lower_quote=q(6000.0, LOWER),
        center_quote=q(6050.0, CENTER),
        upper_quote=q(6100.0, UPPER),
    )
    c.lower_symbol, c.center_symbol, c.upper_symbol = LOWER, CENTER, UPPER
    return c


def _call_chain(expiration: dt.date) -> dict:
    def row(symbol: str, mark: float) -> list[dict]:
        return [{"symbol": symbol, "mark": mark, "bid": mark - 0.1, "ask": mark + 0.1}]

    return {
        "callExpDateMap": {
            f"{expiration}:0": {
                "6000.0": row(LOWER, 2.9),
                "6050.0": row(CENTER, 1.5),
                "6100.0": row(UPPER, 1.0),
            }
        }
    }


async def _call_order_manager(settings: ExecutionSettings | None = None):
    om, schwab = await _order_manager(settings or _settings())
    schwab.get_option_chain = AsyncMock(side_effect=lambda _s, exp: _call_chain(exp))
    schwab.get_order_status = AsyncMock(return_value=entry_payload(order_id="ORD1"))
    return om, schwab


@pytest.mark.asyncio
@pytest.mark.parametrize("real_fill", [False, True], ids=["stale_flat", "held_positions"])
@pytest.mark.parametrize("pause_point", ["after_commit", "before_commit"])
async def test_p0_admission_race_blocks_second_entry(monkeypatch, real_fill, pause_point):
    """Order 55 observed FILLED by reconciler during step-2 admission blocks order 56."""
    from butterfly_guy.execution import order_manager as om_mod
    from butterfly_guy.scripts import run_live as rl

    set_readiness(None)
    monkeypatch.setattr(om_mod, "session_date", lambda: TODAY)
    monkeypatch.setattr(om_mod, "get_0dte_expiration", lambda: TODAY)
    monkeypatch.setattr(rl, "session_date", lambda: TODAY)
    monkeypatch.setattr(rl, "is_market_open", lambda: True)

    cand = _call_candidate()
    filled_55 = entry_payload(order_id="55")
    canceled_55 = {
        **filled_55,
        "status": "CANCELED",
        "filledQuantity": 0,
        "remainingQuantity": 1,
        "orderActivityCollection": [],
    }

    intents_db = MemoryIntents()
    next_intent_id = 1
    trades_db = MemoryTrades()
    risk_count = 0
    gate = BrokerStateGate()
    monitor = ActiveMonitor()
    entry = ActiveEntry()

    schwab = MagicMock()
    schwab.get_option_chain = AsyncMock(side_effect=lambda _s, exp: _call_chain(exp))
    schwab.get_account_snapshot = AsyncMock(return_value=flat_snapshot())
    schwab.get_todays_orders = AsyncMock(return_value=[canceled_55])
    schwab.cancel_order = AsyncMock()
    placed: list[str] = []

    async def place_order(_spec):
        oid = str(55 + len(placed))
        placed.append(oid)
        return oid

    async def order_status(oid: str):
        return canceled_55 if oid == "55" else entry_payload(order_id=oid)

    schwab.place_order = AsyncMock(side_effect=place_order)
    schwab.get_order_status = AsyncMock(side_effect=order_status)

    builder = MagicMock()
    builder.build_butterfly_open = MagicMock(return_value={"orderType": "NET_DEBIT"})
    om = OrderManager(
        _settings(entry_pricing="mid_walk", price_ladder_steps=4, retry_interval_seconds=0),
        schwab,
        builder,
        "SPX",
        active_entry=entry,
    )

    rec_paused = asyncio.Event()
    rec_release = asyncio.Event()
    rec_task: asyncio.Task | None = None

    class _RaceIntents:
        async def create_intent(self, **kwargs):
            nonlocal next_intent_id
            iid = next_intent_id
            next_intent_id += 1
            intents_db.rows.append({
                "id": iid,
                "underlying": kwargs["underlying"],
                "trade_date": kwargs["trade_date"],
                "side": kwargs["side"],
                "status": "SUBMITTING",
                "broker_order_id": None,
                "limit_price": kwargs["limit_price"],
                "quantity": kwargs["quantity"],
                "order_spec": kwargs["order_spec"],
                "candidate_snapshot": kwargs["candidate_snapshot"],
                "raw_broker_payload": None,
                "trade_id": None,
            })
            return iid

        async def mark_broker_order_id(self, intent_id: int, order_id: str):
            for row in intents_db.rows:
                if row["id"] == intent_id:
                    row["broker_order_id"] = order_id
                    if row["status"] == "SUBMITTING":
                        row["status"] = "SUBMITTED"
                    return IntentStatusUpdate(True, row["status"])
            return IntentStatusUpdate(False, None)

        async def active_broker_order_ids(self, underlying, trade_date, exclude_intent_id=None):
            return {
                str(r["broker_order_id"])
                for r in intents_db.rows
                if r.get("broker_order_id")
                and r["id"] != exclude_intent_id
                and r["status"] not in TERMINAL
            }

        async def active_exit_intents_for_trades(self, underlying, trade_ids):
            return []

        async def cancel_unsent_entry(self, intent_id: int):
            for row in intents_db.rows:
                if row["id"] == intent_id and row["broker_order_id"] is None:
                    row["status"] = "CANCELED"

        async def append_execution_observation(self, intent_id: int, obs):
            return None

        async def mark_unknown(self, intent_id: int, error: str):
            return IntentStatusUpdate(False, None)

        async def link_trade(self, intent_id: int, trade_id: int):
            await intents_db.link_trade(intent_id, trade_id)

        async def update_broker_status(self, intent_id: int, status: str, payload=None):
            return await intents_db.update_broker_status(intent_id, status, payload)

        async def intents_for_day(self, underlying: str, trade_date: dt.date):
            nonlocal rec_task
            rows = await intents_db.intents_for_day(underlying, trade_date)
            # Trigger reconciler during the final pre-submit snapshot for step 2.
            if (
                asyncio.current_task() is entry_task
                and len(rows) == 2
                and rec_task is None
            ):
                schwab.get_todays_orders.return_value = [filled_55]
                if real_fill:
                    schwab.get_account_snapshot.return_value = butterfly_snapshot()
                rec_task = asyncio.create_task(
                    rl.broker_reconciler_loop(
                        schwab, "SPX", trades_db, rec_intents, gate,
                        active_entry=entry, active_monitor=monitor,
                    )
                )
                await asyncio.wait_for(rec_paused.wait(), 2)
            return rows

    class _RecIntents:
        async def intents_for_day(self, underlying, trade_date):
            return await intents_db.intents_for_day(underlying, trade_date)

        async def active_exit_intents_for_trades(self, underlying, trade_ids):
            return []

        async def update_broker_status(self, intent_id, status, payload=None):
            if status == "FILLED" and pause_point == "before_commit":
                rec_paused.set()
                await rec_release.wait()
            res = await intents_db.update_broker_status(intent_id, status, payload)
            if status == "FILLED" and pause_point == "after_commit":
                rec_paused.set()
                await rec_release.wait()
            return res

    om.intent_queries = _RaceIntents()
    rec_intents = _RecIntents()
    initial_rev = gate.revision

    async def attempt_entry():
        nonlocal risk_count
        for _step in range(2):
            fill = await om.execute_single_attempt(
                cand, 0.9, wait_seconds=0, entry_can_submit=lambda: True,
            )
            if fill is not None:
                tid = await trades_db.insert_trade(open_trade())
                await om.intent_queries.link_trade(fill["intent_id"], tid)
                risk_count += 1
                return MagicMock(trade_id=tid), cand
        return None

    async def monitor_loop(*_args):
        await asyncio.Event().wait()

    pos = MagicMock(monitor_loop=monitor_loop)
    pos.config.execution.paper_trading = False
    service = MagicMock(attempt_entry=attempt_entry)
    entry_task = asyncio.create_task(
        rl.entry_loop(service, pos, broker_gate=gate, active_entry=entry, active_monitor=monitor)
    )
    try:
        await asyncio.wait_for(entry_task, 3)
    except Exception:
        pass
    finally:
        rec_release.set()
        if rec_task is not None:
            await asyncio.sleep(0.05)
        await cleanup_tasks(rec_task, entry_task)
        try:
            assert len(placed) == 1, f"Expected 1 submission, got {placed}"
            assert gate.unsafe is True
            assert gate.revision > initial_rev
            assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
            assert monitor.trade_id is None
            assert len(trades_db.rows) == 0
            assert risk_count == 0
            row_55 = next(r for r in intents_db.rows if r["broker_order_id"] == "55")
            assert row_55["status"] == "FILLED"
            assert row_55["trade_id"] is None
        finally:
            set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["broker_only_fill", "prior_canceled_fill", "valid_closed"])
async def test_p0_entry_precheck_prior_execution(monkeypatch, mode):
    """Fresh OrderManager blocks broker-only and unlinked fills, allows valid closed trade."""
    from butterfly_guy.execution import order_manager as om_mod

    monkeypatch.setattr(om_mod, "session_date", lambda: TODAY)
    monkeypatch.setattr(om_mod, "get_0dte_expiration", lambda: TODAY)

    om, schwab = await _call_order_manager()
    om._sent_order_ids.clear()  # fresh process / empty sent set
    om.intent_queries.active_broker_order_ids = AsyncMock(return_value=set())
    cand = _call_candidate()
    prior_fill = entry_payload(order_id="99")

    if mode == "broker_only_fill":
        om.intent_queries.intents_for_day = AsyncMock(return_value=[])
        schwab.get_todays_orders = AsyncMock(return_value=[prior_fill])
    elif mode == "prior_canceled_fill":
        om.intent_queries.intents_for_day = AsyncMock(return_value=[
            entry_intent(id=9, broker_order_id="99", status="CANCELED", trade_id=None,
                         raw_broker_payload=working_payload(order_id="99"))
        ])
        schwab.get_todays_orders = AsyncMock(return_value=[prior_fill])
    else:
        om.intent_queries.intents_for_day = AsyncMock(return_value=[
            entry_intent(id=9, broker_order_id="99", status="FILLED", trade_id=7,
                         raw_broker_payload=prior_fill)
        ])
        schwab.get_todays_orders = AsyncMock(return_value=[prior_fill, closing_payload()])
        schwab.get_order_status = AsyncMock(return_value=entry_payload(order_id="ORD1"))

    if mode == "valid_closed":
        result = await om.execute_single_attempt(cand, 2.5)
        assert result is not None
        assert schwab.place_order.await_count == 1
    else:
        with pytest.raises(AmbiguousOrderError):
            await om.execute_single_attempt(cand, 2.5)
        schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_p0_order_has_execution_activity_semantics():
    """FILL activity without executionLegs is execution; CANCELED activity is not."""
    from butterfly_guy.execution.order_manager import order_has_execution

    base = {
        "orderId": "55",
        "status": "CANCELED",
        "filledQuantity": 0,
        "remainingQuantity": 1,
    }
    assert order_has_execution({
        **base,
        "orderActivityCollection": [
            {"activityType": "EXECUTION", "executionType": "FILL", "quantity": 1,
             "orderRemainingQuantity": 0}
        ],
    }) is True
    assert order_has_execution({
        **base,
        "orderActivityCollection": [
            {"activityType": "EXECUTION", "executionType": "CANCELED", "quantity": 1,
             "orderRemainingQuantity": 0}
        ],
    }) is False
    assert order_has_execution({
        **base,
        "orderActivityCollection": [
            {"activityType": "EXECUTION", "executionType": "CANCELED", "quantity": 1,
             "orderRemainingQuantity": 0,
             "executionLegs": entry_payload()["orderActivityCollection"][0]["executionLegs"]}
        ],
    }) is False
    # Malformed shapes must fail closed (True).
    for bad in (
        {**base, "orderActivityCollection": "bad"},
        {**base, "orderActivityCollection": ["bad"]},
        {**base, "orderActivityCollection": [{"quantity": "bad"}]},
        {**base, "orderActivityCollection": [{"executionType": 123}]},
        {**base, "orderActivityCollection": [{"activityType": 123}]},
        {**base, "filledQuantity": True},
        {**base, "filledQuantity": None},
        {**base, "filledQuantity": "0"},
        {**base, "filledQuantity": "bad"},
        {**base, "filledQuantity": -1},
        {**base, "orderActivityCollection": [{"quantity": "0"}]},
        {**base, "orderActivityCollection": [{"quantity": None}]},
        {
            **base,
            "orderActivityCollection": [
                {"activityType": "CANCEL", "executionType": "FILL", "quantity": 1}
            ],
        },
        {
            **base,
            "orderActivityCollection": [
                {
                    "activityType": "CANCEL",
                    "executionType": "FILL",
                    "quantity": 1,
                    "executionLegs": entry_payload()["orderActivityCollection"][0]["executionLegs"],
                }
            ],
        },
        {
            **base,
            "orderActivityCollection": [
                {"activityType": "CANCEL", "executionType": 123}
            ],
        },
        {
            **base,
            "orderActivityCollection": [
                {"activityType": 123, "executionType": "CANCELED"}
            ],
        },
    ):
        assert order_has_execution(bad) is True, f"Expected True for {bad}"

    from butterfly_guy.execution.order_manager import parse_broker_fill

    contradictory = entry_payload(order_id="55")
    contradictory["orderActivityCollection"][0].update(
        activityType="CANCEL", executionType="FILL", quantity=1
    )
    with pytest.raises(BrokerFillError, match="contradictory"):
        parse_broker_fill(contradictory, 1, "55")


@pytest.mark.asyncio
async def test_p0_fill_activity_without_legs_halts_entry_poll(monkeypatch):
    """CANCELED with FILL activity and no executionLegs halts on poll before empty cancel."""
    from butterfly_guy.execution import order_manager as om_mod

    monkeypatch.setattr(om_mod, "session_date", lambda: TODAY)
    monkeypatch.setattr(om_mod, "get_0dte_expiration", lambda: TODAY)

    om, schwab = await _call_order_manager(_settings(retry_interval_seconds=2))
    canceled_base = {
        **entry_payload(order_id="ORD1"),
        "status": "CANCELED",
        "filledQuantity": 0,
        "remainingQuantity": 1,
    }
    first = {
        **canceled_base,
        "orderActivityCollection": [
            {"activityType": "EXECUTION", "executionType": "FILL", "quantity": 1,
             "orderRemainingQuantity": 0}
        ],
    }
    second = {**canceled_base, "orderActivityCollection": []}
    schwab.get_order_status = AsyncMock(side_effect=[first, second])
    with pytest.raises(PartialFillError):
        await om.execute_single_attempt(_call_candidate(), 2.5)
    schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["wrong_symbol", "wrong_sign", "wrong_day", "cancel_only"])
async def test_p1_direct_booking_rejects_mismatched_execution(monkeypatch, mode):
    """Direct entry poll rejects wrong symbol, wrong sign, wrong day, or cancel-only activity."""
    from butterfly_guy.execution import order_manager as om_mod

    monkeypatch.setattr(om_mod, "session_date", lambda: TODAY)
    monkeypatch.setattr(om_mod, "get_0dte_expiration", lambda: TODAY)

    om, schwab = await _call_order_manager(_settings(retry_interval_seconds=2))
    cand = _call_candidate()
    payload = entry_payload(order_id="ORD1")
    if mode == "wrong_symbol":
        payload["orderLegCollection"][0]["instrument"]["symbol"] = "SPXW  260625C05990000"
    elif mode == "wrong_sign":
        payload["orderLegCollection"][0]["instruction"] = "SELL_TO_OPEN"
    elif mode == "wrong_day":
        payload = entry_payload(order_id="ORD1", fill_time="2026-06-24T14:01:00Z")
    elif mode == "cancel_only":
        payload["orderActivityCollection"][0]["activityType"] = "EXECUTION"
        payload["orderActivityCollection"][0]["executionType"] = "CANCELED"
    schwab.get_order_status = AsyncMock(return_value=payload)
    with pytest.raises(BrokerFillError):
        await om.execute_single_attempt(cand, 2.5)
    schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel_only", "over_limit"])
async def test_p1_recovery_rejects_cancel_only_and_over_limit_entry(mode):
    """Startup & runtime recovery reject cancel-only activity and fills above stored limit."""
    payload = entry_payload(upper_price=2.0) if mode == "over_limit" else entry_payload()
    if mode == "cancel_only":
        payload["orderActivityCollection"][0].update(
            activityType="EXECUTION", executionType="CANCELED",
        )
    intent = entry_intent(raw_broker_payload=payload, limit_price=1.0)
    schwab = schwab_double(butterfly_snapshot(), [])
    trades = MemoryTrades()
    intents = MemoryIntents(intent)
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [], intents, trades, TODAY, allow_repair=True,
        )
    assert trades.insert_calls == []


@pytest.mark.asyncio
async def test_p1_position_first_deadline_starts_before_history_completes(monkeypatch):
    """Matching positions for bound order start the nonrenewable deadline before history returns."""
    from butterfly_guy.execution import order_manager as om_mod
    from butterfly_guy.scripts import run_live as rl

    set_readiness(None)
    monkeypatch.setattr(om_mod, "ENTRY_PERSIST_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(rl, "session_date", lambda: TODAY)

    entry = ActiveEntry()
    gate = BrokerStateGate()
    entry.begin(3)
    entry.bind_order("55")
    entry.on_expiry = lambda _iid: (
        gate.set_unsafe("Entry persistence deadline expired"),
        set_readiness("broker_reconciliation_unsafe"),
    )

    history_entered = asyncio.Event()
    release_history = asyncio.Event()

    async def blocked_history():
        history_entered.set()
        await release_history.wait()
        return [entry_payload()]

    schwab = schwab_double(butterfly_snapshot(), [])
    schwab.get_todays_orders = AsyncMock(side_effect=blocked_history)
    intents = MemoryIntents(
        entry_intent(status="SUBMITTED", raw_broker_payload=None, trade_id=None)
    )
    trades = MemoryTrades()

    task = asyncio.create_task(
        rl.broker_reconciler_loop(schwab, "SPX", trades, intents, gate, active_entry=entry)
    )
    try:
        await asyncio.wait_for(history_entered.wait(), 2)
        assert entry.snapshot().deadline is not None
        await asyncio.sleep(0.1)
        assert gate.unsafe is True
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
    finally:
        release_history.set()
        await cleanup_tasks(task)
        entry.clear()
        set_readiness(None)


@pytest.mark.asyncio
async def test_p1_entry_error_latches_before_unlock_io(monkeypatch):
    """Recognized entry ambiguity degrades gate and readiness BEFORE advisory unlock I/O."""
    from butterfly_guy.execution import order_manager as om_mod
    from butterfly_guy.scripts import run_live as rl
    from butterfly_guy.services import trade_service as ts_mod
    from tests.test_trade_service import _filled_live_entry, _patch_filled_entry

    set_readiness(None)
    f = _filled_live_entry()
    s = f.service
    f.best.lower_symbol, f.best.center_symbol, f.best.upper_symbol = LOWER, CENTER, UPPER
    f.best.lower_quote = f.best.center_quote = f.best.upper_quote = None
    f.best.wing_width, f.best.lower_strike, f.best.center_strike, f.best.upper_strike = (
        50, 6000.0, 6050.0, 6100.0,
    )
    s.config.strategy.max_cost_per_width[50] = 1.0
    s.schwab.get_todays_orders.return_value = []
    s.schwab.get_account_snapshot.return_value = flat_snapshot()
    s.schwab.place_order.return_value = "55"
    s.schwab.get_order_status.return_value = {**entry_payload(order_id="55"), "status": "CANCELED"}
    entry = ActiveEntry()
    q = AsyncMock()
    q.create_intent.return_value = 3
    q.mark_broker_order_id.return_value = IntentStatusUpdate(True, "SUBMITTED")
    q.update_broker_status.side_effect = lambda _, st, *a: IntentStatusUpdate(True, st)
    q.active_broker_order_ids.return_value = set()
    q.intents_for_day.return_value = []
    q.append_execution_observation.return_value = None
    q.mark_unknown.return_value = IntentStatusUpdate(True, "UNKNOWN_ABORTED")
    builder = MagicMock()
    builder.build_butterfly_open.return_value = {}
    mgr = OrderManager(s.config.execution, s.schwab, builder, "SPX", q, active_entry=entry)
    mgr._fetch_live_spread = AsyncMock(return_value=om_mod.LiveSpread(0.8, 0.9, 1.0))
    s.order_manager = mgr

    gate = BrokerStateGate()
    observed_at_unlock: list[tuple[bool, tuple[bool, str | None]]] = []

    async def capture_unlock(*_args, **_kwargs):
        observed_at_unlock.append((gate.unsafe, readiness_snapshot()))

    s._release_entry_lock = AsyncMock(side_effect=capture_unlock)
    s._release_entry_lock_quietly = AsyncMock(side_effect=capture_unlock)
    s._acquire_entry_lock.return_value[0].is_closed.return_value = False

    monkeypatch.setattr(om_mod, "session_date", lambda: TODAY)
    monkeypatch.setattr(om_mod, "get_0dte_expiration", lambda: TODAY)
    monkeypatch.setattr(ts_mod, "session_date", lambda: TODAY)
    monkeypatch.setattr(ts_mod, "get_0dte_expiration", lambda: TODAY)
    monkeypatch.setattr(rl, "session_date", lambda: TODAY)
    monkeypatch.setattr(rl, "is_market_open", lambda: True)

    with _patch_filled_entry(f.selection):
        pos = MagicMock()
        pos.config.execution.paper_trading = False
        task = asyncio.create_task(
            rl.entry_loop(s, pos, broker_gate=gate, active_entry=entry)
        )
        try:
            with pytest.raises(rl.LiveTradingHaltedError):
                await asyncio.wait_for(task, 3)
            assert observed_at_unlock, "expected unlock hook to run"
            assert observed_at_unlock[0][0] is True
            assert observed_at_unlock[0][1][0] is False
        finally:
            await cleanup_tasks(task)
            set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["retry", "resolve"])
async def test_p1_recovery_rechecks_broker_after_async_notification(monkeypatch, mode):
    """Unknown working order 99 appearing during retry/resolve blocks gate clear and alerts."""
    from butterfly_guy.scripts import run_live as rl

    set_readiness(None)
    set_readiness("broker_reconciliation_unsafe")
    gate = BrokerStateGate()
    gate.set_unsafe("startup")
    gate.startup_pending = True

    schwab = schwab_double(flat_snapshot(), [])
    intents = MemoryIntents()
    trades = MemoryTrades()
    sent_resolutions: list[str] = []
    notifications: list[str] = []

    class _HazardNotifier:
        async def notify_critical(self, condition: str):
            notifications.append(condition)
            return True

        async def retry_pending_resolutions(self):
            if mode == "retry":
                schwab.get_todays_orders.return_value = [working_payload(order_id="99")]

        async def resolve_critical(self, condition: str):
            sent_resolutions.append(condition)
            if mode == "resolve":
                schwab.get_todays_orders.return_value = [working_payload(order_id="99")]
            return True

    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(rl, "session_date", lambda: TODAY)
    monkeypatch.setattr(asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await rl.broker_reconciler_loop(
            schwab, "SPX", trades, intents, gate, critical_notifier=_HazardNotifier(),
        )
    try:
        assert gate.unsafe is True
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
        assert notifications == ["reconciliation_failure"]
        if mode == "retry":
            assert sent_resolutions == []
        else:
            assert sent_resolutions == ["reconciliation_failure"]
    finally:
        set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_repair", [True, False], ids=["startup", "runtime"])
async def test_p1_shared_operator_exit_rejected_for_two_closed_trades(allow_repair):
    """Two distinct CLOSED trades cannot both prove exit using the same operator order OP1."""
    from butterfly_guy.execution.order_manager import parse_broker_fill

    exit_order = closing_payload(order_id="OP1")
    xf = parse_broker_fill(exit_order, 1)
    orders = [exit_order]
    intent_rows = []
    trade_rows = []
    for idx, oid in enumerate(("55", "56"), start=1):
        ep = entry_payload(order_id=oid)
        ef = parse_broker_fill(ep, 1)
        orders.append(ep)
        intent_rows.append(entry_intent(
            id=idx, broker_order_id=oid, status="FILLED", trade_id=idx, raw_broker_payload=ep,
        ))
        trade_rows.append({
            **open_trade(id=idx),
            "status": "CLOSED",
            "exit_price": xf.net_fill_price,
            "exit_time": xf.execution_time,
            "exit_reason": "operator",
            "pnl": xf.net_fill_price - ef.net_fill_price,
            "metadata": {
                "entry_order_id": oid,
                "entry_broker_fill_evidence": ef.evidence,
                "exit_order_id": "OP1",
                "broker_fill_evidence": xf.evidence,
                "exit_broker_fill_evidence": xf.evidence,
            },
        })
    schwab = schwab_double(flat_snapshot(), orders)
    trades = MemoryTrades(*trade_rows)
    intents = MemoryIntents(*intent_rows)
    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [] if allow_repair else None, intents, trades, TODAY,
            allow_repair=allow_repair,
        )


@pytest.mark.asyncio
async def test_p1_two_full_working_operator_closes_rejected():
    """Two concurrent working operator orders each closing the full fly exceed held quantity."""
    monitor = ActiveMonitor()
    worker = track_worker(monitor, 7)
    try:
        close_97 = {
            **closing_payload(order_id="97"),
            "status": "WORKING",
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderActivityCollection": [],
        }
        close_98 = {**close_97, "orderId": "98"}
        schwab = schwab_double(butterfly_snapshot(), [entry_payload(), close_97, close_98])
        trades = MemoryTrades(open_trade())
        intents = MemoryIntents(entry_intent(trade_id=7))
        with pytest.raises(RuntimeError, match="exceed"):
            await _assert_broker_state_matches_db(
                schwab, "SPX", None, intents, trades, TODAY,
                allow_repair=False, active_monitor=monitor,
            )
    finally:
        await cleanup_tasks(worker)


@pytest.mark.asyncio
async def test_p1_disjoint_working_operator_closes_allowed():
    """Two concurrent working operator closes on disjoint legs stay within held quantities."""
    monitor = ActiveMonitor()
    worker = track_worker(monitor, 7)
    try:
        close_97 = {
            "orderId": "97",
            "status": "WORKING",
            "orderType": "LIMIT",
            "quantity": 1,
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderLegCollection": [{
                "legId": 1,
                "instruction": "SELL_TO_CLOSE",
                "quantity": 1,
                "instrument": {"assetType": "OPTION", "symbol": LOWER},
            }],
            "orderActivityCollection": [],
        }
        close_98 = {
            "orderId": "98",
            "status": "WORKING",
            "orderType": "LIMIT",
            "quantity": 1,
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderLegCollection": [{
                "legId": 1,
                "instruction": "SELL_TO_CLOSE",
                "quantity": 1,
                "instrument": {"assetType": "OPTION", "symbol": UPPER},
            }],
            "orderActivityCollection": [],
        }
        schwab = schwab_double(butterfly_snapshot(), [entry_payload(), close_97, close_98])
        trades = MemoryTrades(open_trade())
        intents = MemoryIntents(entry_intent(trade_id=7))
        accepted = await _assert_broker_state_matches_db(
            schwab, "SPX", None, intents, trades, TODAY,
            allow_repair=False, active_monitor=monitor,
        )
        assert accepted.monitor == monitor.ownership
    finally:
        await cleanup_tasks(worker)


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_repair", [True, False], ids=["startup", "runtime"])
async def test_p1_single_closed_trade_with_operator_exit_allowed(allow_repair):
    """Positive control: a single CLOSED trade with its operator exit passes both checks."""
    from butterfly_guy.execution.order_manager import parse_broker_fill

    exit_order = closing_payload(order_id="OP1")
    xf = parse_broker_fill(exit_order, 1)
    ep = entry_payload(order_id="55")
    ef = parse_broker_fill(ep, 1)
    schwab = schwab_double(flat_snapshot(), [ep, exit_order])
    intents = MemoryIntents(entry_intent(
        id=1, broker_order_id="55", status="FILLED", trade_id=1, raw_broker_payload=ep,
    ))
    trades = MemoryTrades({
        **open_trade(id=1),
        "status": "CLOSED",
        "exit_price": xf.net_fill_price,
        "exit_time": xf.execution_time,
        "exit_reason": "operator",
        "pnl": xf.net_fill_price - ef.net_fill_price,
        "metadata": {
            "entry_order_id": "55",
            "entry_broker_fill_evidence": ef.evidence,
            "exit_order_id": "OP1",
            "broker_fill_evidence": xf.evidence,
            "exit_broker_fill_evidence": xf.evidence,
        },
    })
    await _assert_broker_state_matches_db(
        schwab, "SPX", [] if allow_repair else None, intents, trades, TODAY,
        allow_repair=allow_repair,
    )
