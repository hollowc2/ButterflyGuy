"""Startup-only recovery regression tests for R06 and R10.

Exercises the confirmed TradeService crash window where an OPEN trade is inserted
before linking its FILLED entry intent fails, plus strict identity checks,
duplicate/competing intent rejection, durable post-repair verification, repeated
startup idempotency, risk count synchronization, runtime repair prohibition, and
existing exit repair.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
from unittest.mock import AsyncMock, Mock

import pytest

from butterfly_guy.core.config import RiskSettings
from butterfly_guy.data.schemas import TradeRecord
from butterfly_guy.execution.order_manager import ActiveEntry
from butterfly_guy.risk.risk_engine import RiskEngine
from butterfly_guy.scripts.run_live import (
    ActiveMonitor,
    _assert_broker_state_matches_db,
    _sync_startup_risk_pnl,
)

TODAY = dt.date(2026, 6, 25)
LOWER = "SPXW  260625C06000000"
CENTER = "SPXW  260625C06050000"
UPPER = "SPXW  260625C06100000"
FILL_TIME_STR = "2026-06-25T14:31:00Z"
FILL_TIME_UTC = dt.datetime(2026, 6, 25, 14, 31, 0, tzinfo=dt.timezone.utc)
FILL_TIME_ET = dt.datetime(2026, 6, 25, 10, 31, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4)))
# 1*0.05 - 2*0.14 + 1*0.64 = +0.41 debit
FILL_PRICE = 0.41
TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}


def _butterfly_snapshot(quantity: int = 1, extra: tuple[dict, ...] = ()) -> dict:
    return {
        "securitiesAccount": {
            "positions": [
                {
                    "longQuantity": quantity,
                    "instrument": {"assetType": "OPTION", "symbol": LOWER},
                },
                {
                    "shortQuantity": 2 * quantity,
                    "instrument": {"assetType": "OPTION", "symbol": CENTER},
                },
                {
                    "longQuantity": quantity,
                    "instrument": {"assetType": "OPTION", "symbol": UPPER},
                },
                *extra,
            ]
        }
    }


def _flat_snapshot() -> dict:
    return {"securitiesAccount": {"positions": []}}


def _entry_order_payload(
    *,
    order_id: str | None = "BOT1",
    order_type: str = "NET_DEBIT",
    quantity: int = 1,
    lower_symbol: str | None = LOWER,
    center_symbol: str | None = CENTER,
    upper_symbol: str | None = UPPER,
    outer_instruction: str = "BUY_TO_OPEN",
    center_instruction: str = "SELL_TO_OPEN",
    fill_time: str = FILL_TIME_STR,
    upper_price: float = 0.64,
    status: str = "FILLED",
) -> dict:
    def _leg(leg_id: int, symbol: str | None, instruction: str, qty: int) -> dict:
        leg: dict = {"legId": leg_id, "instruction": instruction, "quantity": qty}
        if symbol is not None:
            leg["instrument"] = {"assetType": "OPTION", "symbol": symbol}
        return leg

    payload: dict = {
        "status": status,
        "orderType": order_type,
        "quantity": quantity,
        "filledQuantity": quantity,
        "remainingQuantity": 0,
        "orderLegCollection": [
            _leg(1, lower_symbol, outer_instruction, quantity),
            _leg(2, center_symbol, center_instruction, 2 * quantity),
            _leg(3, upper_symbol, outer_instruction, quantity),
        ],
        "orderActivityCollection": [
            {
                "executionLegs": [
                    {"legId": 1, "price": 0.05, "quantity": quantity, "time": fill_time},
                    {"legId": 2, "price": 0.14, "quantity": 2 * quantity, "time": fill_time},
                    {"legId": 3, "price": upper_price, "quantity": quantity, "time": fill_time},
                ]
            }
        ],
    }
    if order_id is not None:
        payload["orderId"] = order_id
    return payload


def _exit_order_payload(*, order_id: str = "EXIT1", quantity: int = 1) -> dict:
    return _entry_order_payload(
        order_id=order_id,
        order_type="NET_CREDIT",
        quantity=quantity,
        outer_instruction="SELL_TO_CLOSE",
        center_instruction="BUY_TO_CLOSE",
        fill_time="2026-06-25T15:00:00Z",
        upper_price=1.24,  # 1*0.05 - 2*0.14 + 1*1.24 = +1.01 credit
    )


def _candidate_snapshot(**overrides) -> dict:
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


def _entry_intent(
    *,
    intent_id: int = 3,
    broker_order_id: str | None = "BOT1",
    trade_id: int | None = None,
    status: str = "FILLED",
    underlying: str = "SPX",
    trade_date: dt.date = TODAY,
    quantity: int | None = 1,
    payload: dict | None = None,
    snapshot: dict | None = None,
) -> dict:
    return {
        "id": intent_id,
        "underlying": underlying,
        "trade_date": trade_date,
        "side": "ENTRY",
        "status": status,
        "broker_order_id": broker_order_id,
        "trade_id": trade_id,
        "quantity": quantity,
        "raw_broker_payload": (
            _entry_order_payload(order_id=broker_order_id, quantity=quantity or 1)
            if payload is None
            else payload
        ),
        "candidate_snapshot": _candidate_snapshot() if snapshot is None else snapshot,
    }


def _open_trade(**overrides) -> dict:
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


def _fill_evidence(*, upper_price: float = 0.64, quantity: int = 1) -> dict:
    return {
        "status": "FILLED",
        "order_type": "NET_DEBIT",
        "requested_quantity": float(quantity),
        "filled_quantity": float(quantity),
        "remaining_quantity": 0.0,
        "executions": [
            {"instruction": "BUY_TO_OPEN", "quantity": float(quantity), "price": 0.05,
             "time": FILL_TIME_UTC.isoformat()},
            {"instruction": "SELL_TO_OPEN", "quantity": float(2 * quantity), "price": 0.14,
             "time": FILL_TIME_UTC.isoformat()},
            {"instruction": "BUY_TO_OPEN", "quantity": float(quantity), "price": upper_price,
             "time": FILL_TIME_UTC.isoformat()},
        ],
    }


class _MemoryTrades:
    def __init__(self, *rows: dict) -> None:
        self.rows = [copy.deepcopy(r) for r in rows]
        self._next_id = max((int(r["id"]) for r in self.rows), default=6) + 1
        self.insert_calls: list[dict] = []
        self.close_calls: list[tuple] = []
        self.get_open_error: Exception | None = None
        self.get_open_calls = 0

    async def get_open_trades(self, underlying: str) -> list[dict]:
        self.get_open_calls += 1
        if self.get_open_error is not None:
            raise self.get_open_error
        return [
            copy.deepcopy(r)
            for r in self.rows
            if r.get("underlying") == underlying and r.get("status", "OPEN") == "OPEN"
        ]

    async def get_trades_for_date(self, trade_date: dt.date, underlying: str) -> list[dict]:
        return [
            copy.deepcopy(r)
            for r in self.rows
            if r.get("underlying") == underlying and r.get("trade_date") == trade_date
        ]

    async def insert_trade(self, trade: dict) -> int:
        self.insert_calls.append(copy.deepcopy(trade))
        trade_id = self._next_id
        self._next_id += 1
        self.rows.append({**copy.deepcopy(trade), "id": trade_id, "status": "OPEN"})
        return trade_id

    async def close_trade(
        self, trade_id: int, exit_price: float, exit_time: dt.datetime,
        exit_reason: str, pnl: float, peak_value: float, metadata: dict | None = None,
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


class _MemoryIntents:
    def __init__(self, *rows: dict) -> None:
        self.rows = [copy.deepcopy(r) for r in rows]
        self.link_calls: list[tuple[int, int]] = []
        self.status_updates: list[tuple[int, str]] = []
        self.link_error: Exception | None = None
        self.link_noop = False
        self.link_wrong_trade_id: int | None = None
        self.on_link = None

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

    async def update_broker_status(self, intent_id: int, status: str, payload: dict) -> None:
        self.status_updates.append((intent_id, status))
        for row in self.rows:
            if row["id"] == intent_id:
                row["status"] = status
                row["raw_broker_payload"] = copy.deepcopy(payload)

    async def link_trade(self, intent_id: int, trade_id: int) -> None:
        self.link_calls.append((intent_id, trade_id))
        if self.link_error is not None:
            raise self.link_error
        if self.on_link is not None:
            self.on_link()
        if self.link_noop:
            return
        persisted = self.link_wrong_trade_id if self.link_wrong_trade_id is not None else trade_id
        for row in self.rows:
            if row["id"] == intent_id:
                row["trade_id"] = persisted


class _MemoryRiskQueries:
    def __init__(self) -> None:
        self.state = {
            "trade_count": 0,
            "realized_pnl": 0.0,
            "halted": False,
            "max_loss_hit": False,
        }
        pool = Mock(execute=AsyncMock(side_effect=self._execute))
        self.db = Mock(pool=pool)

    async def _execute(self, query: str, *args):
        if "SET trade_count" in query:
            self.state["trade_count"] = args[0]

    async def get_or_create(self, trade_date, underlying):
        return dict(self.state)

    async def set_trade_count(self, trade_date, underlying, count):
        self.state["trade_count"] = count

    async def set_realized_pnl(self, trade_date, underlying, pnl, halted=False):
        self.state["realized_pnl"] = pnl
        if halted:
            self.state["halted"] = True

    async def get_weekly_pnl(self, underlying, session_date):
        return 0.0

    async def get_recent_closed_pnls(self, underlying, limit):
        return []


def _schwab(snapshot: dict, orders: list[dict]) -> AsyncMock:
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = snapshot
    schwab.get_todays_orders.return_value = orders
    return schwab


@pytest.mark.asyncio
async def test_startup_repairs_missing_link_on_existing_open_trade_and_allows_runtime():
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload()])
    trades = _MemoryTrades(_open_trade())
    intents = _MemoryIntents(_entry_intent(trade_id=None))

    await _assert_broker_state_matches_db(
        schwab, "SPX", await trades.get_open_trades("SPX"),
        intents, trades, trade_date=TODAY, allow_repair=True,
    )

    assert trades.insert_calls == []
    assert intents.link_calls == [(3, 7)]
    assert intents.rows[0]["trade_id"] == 7

    # Runtime reconciliation now passes cleanly once the monitor tracks trade 7.
    monitor = ActiveMonitor()
    monitor.track(7, asyncio.current_task())
    await _assert_broker_state_matches_db(
        schwab, "SPX", await trades.get_open_trades("SPX"),
        intents, trades, trade_date=TODAY, allow_repair=False,
        monitored_trade_id=monitor.trade_id,
        active_entry=ActiveEntry(),
        active_monitor=monitor,
    )
    assert trades.insert_calls == []
    assert intents.link_calls == [(3, 7)]


@pytest.mark.asyncio
async def test_startup_repairs_missing_link_with_equivalent_tz_and_closed_prior_trade():
    exit_order = _entry_order_payload(
        order_id="EXIT0", order_type="NET_CREDIT", outer_instruction="SELL_TO_CLOSE",
        center_instruction="BUY_TO_CLOSE", fill_time="2026-06-25T14:00:00Z", upper_price=1.24,
    )
    earlier_closed = _open_trade(
        exit_time=dt.datetime(2026, 6, 25, 14, 0, tzinfo=dt.timezone.utc),
        exit_price=1.01, metadata={"exit_order_id": "EXIT0"},
        id=6, status="CLOSED", entry_time=dt.datetime(2026, 6, 25, 13, 40, tzinfo=dt.timezone.utc)
    )
    earlier_intent = _entry_intent(
        intent_id=2, broker_order_id="BOT0", trade_id=6,
        payload=_entry_order_payload(order_id="BOT0", fill_time="2026-06-25T13:40:00Z"),
    )
    open_trade = _open_trade(id=7, entry_time=FILL_TIME_ET, metadata={
        "broker_fill_evidence": _fill_evidence(),
        "entry_broker_fill_evidence": _fill_evidence(),
    })
    unlinked = _entry_intent(intent_id=3, broker_order_id="BOT1", trade_id=None)
    schwab = _schwab(_butterfly_snapshot(), [exit_order, _entry_order_payload()])
    trades = _MemoryTrades(earlier_closed, open_trade)
    intents = _MemoryIntents(earlier_intent, unlinked)

    await _assert_broker_state_matches_db(
        schwab, "SPX", await trades.get_open_trades("SPX"),
        intents, trades, trade_date=TODAY, allow_repair=True,
    )

    assert trades.insert_calls == []
    assert intents.link_calls == [(3, 7)]
    assert intents.rows[0]["trade_id"] == 6
    assert intents.rows[1]["trade_id"] == 7


@pytest.mark.asyncio
async def test_startup_repeated_and_risk_count_never_double_increment():
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload()])
    trades = _MemoryTrades(_open_trade())
    intents = _MemoryIntents(_entry_intent(trade_id=None))
    risk_q = _MemoryRiskQueries()
    risk = RiskEngine(RiskSettings(max_daily_loss=500.0), risk_q, underlying="SPX")

    for _ in range(2):
        open_rows = await trades.get_open_trades("SPX")
        await _assert_broker_state_matches_db(
            schwab, "SPX", open_rows, intents, trades, trade_date=TODAY, allow_repair=True,
        )
        today_trades = await trades.get_trades_for_date(TODAY, "SPX")
        await risk.sync_trade_count(len(today_trades), TODAY)
        recovered = TradeRecord(
            trade_id=open_rows[0]["id"],
            trade_date=TODAY,
            entry_price=open_rows[0]["entry_price"],
            quantity=open_rows[0]["quantity"],
        )
        await _sync_startup_risk_pnl(risk, 0.0, recovered, TODAY)

    assert trades.insert_calls == []
    assert intents.link_calls == [(3, 7)]
    assert risk_q.state["trade_count"] == 1
    assert risk_q.state["realized_pnl"] == 0.0
    assert risk._committed_exposure[TODAY] == pytest.approx(FILL_PRICE * 100)


@pytest.mark.asyncio
async def test_missing_open_repair_link_failure_then_next_startup_links_without_duplicate():
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload()])
    trades = _MemoryTrades()
    intents = _MemoryIntents(_entry_intent(trade_id=None))
    intents.link_error = ConnectionError("link dropped")

    with pytest.raises(ConnectionError, match="link dropped"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [], intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert len(trades.insert_calls) == 1
    assert intents.rows[0]["trade_id"] is None
    assert len(trades.rows) == 1

    # Second startup sees the inserted OPEN trade and links it without inserting again.
    intents.link_error = None
    await _assert_broker_state_matches_db(
        schwab, "SPX", await trades.get_open_trades("SPX"),
        intents, trades, trade_date=TODAY, allow_repair=True,
    )

    assert len(trades.insert_calls) == 1
    assert intents.rows[0]["trade_id"] == trades.rows[0]["id"]
    assert intents.link_calls == [(3, trades.rows[0]["id"]), (3, trades.rows[0]["id"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["raise", "noop", "wrong_id", "reread_fail", "new_unresolved"])
async def test_startup_existing_open_link_requires_verified_durable_state(mode):
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload()])
    trades = _MemoryTrades(_open_trade())
    intents = _MemoryIntents(_entry_intent(trade_id=None))
    if mode == "raise":
        intents.link_error = RuntimeError("db write failed")
    elif mode == "noop":
        intents.link_noop = True
    elif mode == "wrong_id":
        intents.link_wrong_trade_id = 99
    elif mode == "reread_fail":
        def fail_reread():
            trades.get_open_error = RuntimeError("read lost")
        intents.on_link = fail_reread
    elif mode == "new_unresolved":
        def add_competing():
            intents.rows.append(
                _entry_intent(intent_id=4, broker_order_id="BOT2", status="SUBMITTING", payload={})
            )
        intents.on_link = add_competing

    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == [(3, 7)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setup",
    [
        "duplicate_linked_to_open",
        "linked_plus_unlinked",
        "two_unlinked",
        "duplicate_order_id",
        "duplicate_linked_to_closed",
    ],
)
async def test_startup_rejects_duplicate_entry_links_and_order_ids(setup):
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload()])
    trades = _MemoryTrades(_open_trade())
    if setup == "duplicate_linked_to_open":
        intents = _MemoryIntents(
            _entry_intent(intent_id=3, broker_order_id="BOT1", trade_id=7),
            _entry_intent(
                intent_id=4, broker_order_id="BOT2", trade_id=7,
                payload=_entry_order_payload(order_id="BOT2"),
            ),
        )
    elif setup == "linked_plus_unlinked":
        intents = _MemoryIntents(
            _entry_intent(intent_id=3, broker_order_id="BOT1", trade_id=7),
            _entry_intent(
                intent_id=4, broker_order_id="BOT2", trade_id=None,
                payload=_entry_order_payload(order_id="BOT2"),
            ),
        )
    elif setup == "two_unlinked":
        intents = _MemoryIntents(
            _entry_intent(intent_id=3, broker_order_id="BOT1", trade_id=None),
            _entry_intent(
                intent_id=4, broker_order_id="BOT2", trade_id=None,
                payload=_entry_order_payload(order_id="BOT2"),
            ),
        )
    elif setup == "duplicate_order_id":
        intents = _MemoryIntents(
            _entry_intent(intent_id=3, broker_order_id="BOT1", trade_id=None),
            _entry_intent(intent_id=4, broker_order_id="BOT1", trade_id=6),
        )
    else:
        trades.rows.append(_open_trade(id=6, status="CLOSED"))
        intents = _MemoryIntents(
            _entry_intent(intent_id=2, broker_order_id="BOT0", trade_id=6),
            _entry_intent(
                intent_id=3, broker_order_id="BOT1", trade_id=6,
                payload=_entry_order_payload(order_id="BOT1"),
            ),
        )

    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    [
        "missing_order_id",
        "blank_order_id",
        "contradictory_order_id",
        "contradictory_snake_order_id",
        "wrong_underlying",
        "wrong_trade_date",
        "wrong_direction",
        "wrong_wing_width",
        "wrong_center_strike",
        "wrong_lower_strike",
        "wrong_upper_strike",
        "wrong_quantity",
        "missing_quantity",
        "bool_quantity",
        "swapped_leg_symbol",
        "missing_payload_symbol",
        "wrong_order_type",
        "closing_leg_instruction",
        "wrong_entry_price",
        "wrong_entry_time",
        "naive_entry_time",
        "wrong_metadata_intent_id",
        "wrong_metadata_order_id",
        "wrong_metadata_fill_evidence",
        "wrong_broker_ratio",
    ],
)
async def test_startup_existing_open_repair_rejects_conflicting_identity(problem):
    trade = _open_trade()
    intent = _entry_intent(trade_id=None)
    orders = [_entry_order_payload()]
    snapshot = _butterfly_snapshot()

    if problem == "missing_order_id":
        intent["broker_order_id"] = None
    elif problem == "blank_order_id":
        intent["broker_order_id"] = "   "
    elif problem == "contradictory_order_id":
        intent["raw_broker_payload"]["orderId"] = "BOT_OTHER"
        orders = []
    elif problem == "contradictory_snake_order_id":
        intent["raw_broker_payload"]["order_id"] = "BOT_OTHER"
        orders = []
    elif problem == "wrong_underlying":
        intent["underlying"] = "XSP"
    elif problem == "wrong_trade_date":
        intent["trade_date"] = TODAY - dt.timedelta(days=1)
    elif problem == "wrong_direction":
        intent["candidate_snapshot"]["direction"] = "PUT"
    elif problem == "wrong_wing_width":
        intent["candidate_snapshot"]["wing_width"] = 25
    elif problem == "wrong_center_strike":
        intent["candidate_snapshot"]["center_strike"] = 6045.0
    elif problem == "wrong_lower_strike":
        intent["candidate_snapshot"]["lower_strike"] = 5995.0
    elif problem == "wrong_upper_strike":
        intent["candidate_snapshot"]["upper_strike"] = 6105.0
    elif problem == "wrong_quantity":
        trade["quantity"] = 2
        snapshot = _butterfly_snapshot(quantity=2)
    elif problem == "missing_quantity":
        intent["quantity"] = None
    elif problem == "bool_quantity":
        intent["quantity"] = True
    elif problem == "swapped_leg_symbol":
        intent["candidate_snapshot"]["lower_symbol"] = UPPER
        intent["candidate_snapshot"]["upper_symbol"] = LOWER
    elif problem == "missing_payload_symbol":
        intent["raw_broker_payload"] = _entry_order_payload(lower_symbol=None)
        orders = []
    elif problem == "wrong_order_type":
        intent["raw_broker_payload"] = _entry_order_payload(order_type="NET_CREDIT")
        orders = []
    elif problem == "closing_leg_instruction":
        intent["raw_broker_payload"] = _entry_order_payload(
            outer_instruction="SELL_TO_CLOSE", center_instruction="BUY_TO_CLOSE",
        )
        orders = []
    elif problem == "wrong_entry_price":
        trade["entry_price"] = 0.51
    elif problem == "wrong_entry_time":
        trade["entry_time"] = FILL_TIME_UTC + dt.timedelta(seconds=1)
    elif problem == "naive_entry_time":
        trade["entry_time"] = FILL_TIME_UTC.replace(tzinfo=None)
    elif problem == "wrong_metadata_intent_id":
        trade["metadata"] = {"broker_reconciled_entry_intent_id": 99}
    elif problem == "wrong_metadata_order_id":
        trade["metadata"] = {"entry_order_id": "BOT_OTHER"}
    elif problem == "wrong_metadata_fill_evidence":
        trade["metadata"] = {"entry_broker_fill_evidence": _fill_evidence(upper_price=0.74)}
    elif problem == "wrong_broker_ratio":
        snapshot = _butterfly_snapshot()
        snapshot["securitiesAccount"]["positions"][1]["shortQuantity"] = 1

    schwab = _schwab(snapshot, orders)
    trades = _MemoryTrades(trade)
    intents = _MemoryIntents(intent)

    # Ensure test setup keeps the intent in intents_for_day even when testing underlying/date.
    intents.intents_for_day = AsyncMock(return_value=[copy.deepcopy(intent)])

    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broker_order_id", "payload_order_id", "match"),
    [
        (None, "BOT1", "order id"),
        ("  ", "BOT1", "order id"),
        ("BOT1", "BOT2", "contradicts|order id"),
    ],
    ids=["missing", "blank", "contradictory"],
)
async def test_startup_missing_open_repair_rejects_bad_order_identity(
    broker_order_id, payload_order_id, match
):
    schwab = _schwab(_butterfly_snapshot(), [])
    trades = _MemoryTrades()
    intent = _entry_intent(
        broker_order_id=broker_order_id,
        trade_id=None,
        payload=_entry_order_payload(order_id=payload_order_id),
    )
    intents = _MemoryIntents(intent)

    with pytest.raises(RuntimeError, match=match):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [], intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []


@pytest.mark.asyncio
async def test_startup_rejects_already_linked_entry_with_missing_or_contradictory_order_id():
    schwab = _schwab(_butterfly_snapshot(), [])
    trades = _MemoryTrades(_open_trade())

    for intent in (
        _entry_intent(trade_id=7, broker_order_id=None),
        _entry_intent(
            trade_id=7, broker_order_id="BOT1",
            payload=_entry_order_payload(order_id="BOT2"),
        ),
    ):
        intents = _MemoryIntents(intent)
        with pytest.raises(RuntimeError, match="order id"):
            await _assert_broker_state_matches_db(
                schwab, "SPX", await trades.get_open_trades("SPX"),
                intents, trades, trade_date=TODAY, allow_repair=True,
            )


@pytest.mark.asyncio
async def test_startup_rejects_stored_payload_order_id_contradicting_broker_order():
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload(order_id="BOT1")])
    trades = _MemoryTrades(_open_trade())
    intent = _entry_intent(
        trade_id=None,
        broker_order_id="BOT1",
        payload=_entry_order_payload(order_id="BOT_OTHER"),
    )
    intents = _MemoryIntents(intent)

    with pytest.raises(RuntimeError, match="contradict"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []


@pytest.mark.asyncio
async def test_startup_rejects_conflicting_terminal_broker_status_over_filled_intent():
    schwab = _schwab(
        _butterfly_snapshot(),
        [{**_entry_order_payload(status="CANCELED"), "filledQuantity": 0,
          "orderActivityCollection": []}],
    )
    trades = _MemoryTrades(_open_trade())
    intents = _MemoryIntents(_entry_intent(trade_id=None))

    with pytest.raises(RuntimeError, match="conflicts|FILLED"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SUBMITTING", "SUBMITTED", "UNKNOWN_ABORTED", "REPLACED"])
@pytest.mark.parametrize("has_open_trade", [False, True], ids=["missing-open", "existing-open"])
async def test_startup_rejects_competing_unresolved_entry_intent_before_repair(
    status, has_open_trade
):
    orders = [_entry_order_payload(order_id="BOT1")]
    if status == "REPLACED":
        orders.append({
            **_entry_order_payload(order_id="BOT2", status=status), "filledQuantity": 0,
            "orderActivityCollection": [],
        })
    schwab = _schwab(_butterfly_snapshot(), orders)
    trades = _MemoryTrades(_open_trade()) if has_open_trade else _MemoryTrades()
    competing = _entry_intent(
        intent_id=4,
        broker_order_id="BOT2" if status in {"SUBMITTED", "REPLACED"} else None,
        status=status,
        payload={},
    )
    intents = _MemoryIntents(_entry_intent(trade_id=None), competing)

    with pytest.raises(RuntimeError, match="entry intent"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []


@pytest.mark.asyncio
async def test_startup_rejects_cross_date_unresolved_exit_intent_before_linking():
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload()])
    trades = _MemoryTrades(_open_trade())
    competing_exit = {
        "id": 9,
        "underlying": "SPX",
        "trade_date": TODAY - dt.timedelta(days=1),
        "side": "EXIT",
        "status": "UNKNOWN_ABORTED",
        "broker_order_id": None,
        "trade_id": 7,
        "quantity": 1,
    }
    intents = _MemoryIntents(_entry_intent(trade_id=None), competing_exit)

    with pytest.raises(RuntimeError, match="exit intent"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=True,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []


@pytest.mark.asyncio
async def test_runtime_never_links_or_inserts_unlinked_filled_entry_with_open_trade():
    schwab = _schwab(_butterfly_snapshot(), [_entry_order_payload()])
    trades = _MemoryTrades(_open_trade())
    intents = _MemoryIntents(_entry_intent(trade_id=None))
    monitor = ActiveMonitor()
    monitor.track(7, asyncio.current_task())

    with pytest.raises(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab, "SPX", await trades.get_open_trades("SPX"),
            intents, trades, trade_date=TODAY, allow_repair=False,
            monitored_trade_id=monitor.trade_id,
            active_entry=ActiveEntry(),
            active_monitor=monitor,
        )

    assert trades.insert_calls == []
    assert intents.link_calls == []
    assert intents.rows[0]["trade_id"] is None


@pytest.mark.asyncio
async def test_startup_existing_exit_repair_remains_intact():
    schwab = _schwab(_flat_snapshot(), [_exit_order_payload(order_id="EXIT1")])
    trades = _MemoryTrades(_open_trade())
    exit_intent = {
        "id": 8,
        "underlying": "SPX",
        "trade_date": TODAY,
        "side": "EXIT",
        "status": "SUBMITTED",
        "broker_order_id": "EXIT1",
        "trade_id": 7,
        "quantity": 1,
        "raw_broker_payload": _exit_order_payload(order_id="EXIT1"),
        "candidate_snapshot": {"exit_reason": "profit_take"},
    }
    intents = _MemoryIntents(exit_intent)

    await _assert_broker_state_matches_db(
        schwab, "SPX", await trades.get_open_trades("SPX"),
        intents, trades, trade_date=TODAY, allow_repair=True,
    )

    assert trades.insert_calls == []
    assert intents.link_calls == []
    assert len(trades.close_calls) == 1
    assert trades.close_calls[0][0] == 7
    assert trades.close_calls[0][1] == pytest.approx(1.01)
    assert trades.rows[0]["status"] == "CLOSED"
