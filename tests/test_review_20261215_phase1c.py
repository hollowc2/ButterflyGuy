"""Independent review 2026-12-15, Phase 1C: Codex's review of Phase 1B (01D, 01E, 02C, 07B, 07D).

docs/reviews/2026-12-15-remediation-tracker.md records each verdict and reproduction. The
ownership tests run the real position monitor against the real OrderManager on one
simulated Schwab account, as in Phase 1B.
"""

import datetime as dt
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.core.metrics import set_readiness
from butterfly_guy.data.schwab_client import BrokerStateUnknownError
from butterfly_guy.services.position_service import ExitPersistenceError
from tests.test_order_manager import make_order_manager, make_settings
from tests.test_review_20261215_phase1b import (
    FILL_TIME,
    _closing,
    _exit_reason,
    _handoffs,
    _persisting,
    _reads,
    _run,
    _TradeStore,
    real_exit_service,
)
from tests.test_spx_live_test import (
    CENTER,
    ENTRY_TIME,
    FLAT,
    HELD,
    LOWER,
    UPPER,
    manual_close_order,
    symbol_candidate,
)


def _opening(order_id, status="FILLED", time="2026-10-30T14:00:00Z"):
    """The bot's own entry order for trade 500."""
    order = _closing(order_id, time=time, status=status)
    for leg in order["orderLegCollection"]:
        leg["instruction"] = leg["instruction"].replace("_TO_CLOSE", "_TO_OPEN")
    return order


def _unfilled(order):
    """The same order, never executed (Schwab: filledQuantity 0, no executions)."""
    order = {**order, "filledQuantity": 0, "remainingQuantity": 1}
    order.pop("orderActivityCollection", None)
    return order


def _ladder_broker(service, filled_order_ids=()):
    """Exit orders rest until the bot cancels them; *filled_order_ids* fill when sent."""
    cancelled: set[str] = set()
    service.schwab.place_order = AsyncMock(side_effect=["ORD1", "ORD2", "ORD3"])
    service.schwab.cancel_order = AsyncMock(side_effect=cancelled.add)

    def status(order_id):
        if order_id in filled_order_ids:
            return manual_close_order("FILLED", order_id)
        return {"orderId": order_id, "status": "CANCELED" if order_id in cancelled else "WORKING"}

    service.schwab.get_order_status = AsyncMock(side_effect=status)
    service.order_manager.settings = make_settings()  # no fill wait: cancel at once


def _intents(*order_ids):
    """A durable intent store that already holds these bot orders (an earlier process's)."""
    queries = AsyncMock()
    queries.create_intent.return_value = 10
    queries.intents_for_day.return_value = [
        {"id": i, "broker_order_id": order_id, "status": "CANCELED"}
        for i, order_id in enumerate(order_ids, 1)
    ]
    return queries


# --- 01D: the bot's own orders are never operator evidence --------------------------


@pytest.mark.asyncio
async def test_own_cancelled_exit_shown_working_later_is_not_an_operator_takeover():
    """Codex's reproduction, no operator anywhere.

    The bot sends ORD1, cancels it and Schwab confirms CANCELED; a transient flat read
    interrupts the ladder; the next ladder run sees history still listing ORD1 WORKING.
    """
    set_readiness(None)
    service = real_exit_service(
        _reads(HELD, HELD, FLAT, HELD),
        _reads([], [], [], [_closing("ORD1", status="WORKING")],
               [_unfilled(_closing("ORD1", status="CANCELED"))]),
    )
    _ladder_broker(service, filled_order_ids={"ORD2"})

    await _run(service)

    assert _handoffs(service) == []
    assert service.schwab.place_order.await_count == 2  # ORD1, then ORD2 once history agreed
    assert _exit_reason(service) == "trailing_drawdown"
    set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [
        _closing("ORD1", status="WORKING"),  # a bot exit history still lists as working
        _opening("ORD0", status="WORKING"),  # the bot's entry listed as working
        _closing("ORD1"),  # a bot closing fill the ladder never adopted
        {**_closing("ORD1"), "status": "NEW_STATE"},
    ],
    ids=["exit-working", "entry-working", "unadopted-fill", "unmapped"],
)
async def test_a_bot_order_from_before_a_restart_blocks_but_never_hands_off(order):
    """The previous process's orders are known from their durable intents."""
    set_readiness(None)
    service = real_exit_service(_reads(HELD), _reads([order]))
    service.order_manager.intent_queries = _intents("ORD0", "ORD1")

    telegram = await _run(service)

    assert _handoffs(service) == []
    service.schwab.place_order.assert_not_awaited()
    assert telegram.await_count == 1 and "bot order" in telegram.await_args_list[0].args[0]
    set_readiness(None)


@pytest.mark.asyncio
async def test_final_bot_orders_leave_the_exit_with_the_bot():
    service = real_exit_service(
        _reads(HELD),
        _reads([_opening("ORD0"), _unfilled(_closing("ORD1", status="CANCELED"))]),
    )
    service.order_manager.intent_queries = _intents("ORD0", "ORD1")

    await _run(service)

    assert _handoffs(service) == []
    service.schwab.place_order.assert_awaited_once()
    assert _exit_reason(service) == "trailing_drawdown"


@pytest.mark.asyncio
async def test_unreadable_bot_intents_are_unknown_not_operator_evidence():
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = HELD
    schwab.get_todays_orders.return_value = [_closing("ORD1", status="WORKING")]
    om.intent_queries = MagicMock(intents_for_day=AsyncMock(side_effect=ConnectionError("db")))

    with pytest.raises(BrokerStateUnknownError, match="intents"):
        await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)


# --- 01E: incomplete or mixed closing evidence blocks a bot order --------------------


def _missing_instruction():
    order = _closing()
    del order["orderLegCollection"][1]["instruction"]
    return order


def _mixed():
    order = _closing()
    order["orderLegCollection"][2]["instruction"] = "BUY_TO_OPEN"
    return order


def _opening_child():
    order = _closing()
    order["childOrderStrategies"] = [{
        **_opening("TOS2", time="2026-10-30T15:00:00Z"), "orderId": "TOS2",
    }]
    return order


def _unreadable_legs(status):
    order = _closing(status=status)
    for leg in order["orderLegCollection"]:
        del leg["instrument"]
    return order


INCOMPLETE = [
    _missing_instruction(),
    _mixed(),  # e.g. a roll: closes part of the fly and opens something else
    _opening_child(),
    _unreadable_legs("WORKING"),
    _unreadable_legs("FILLED"),
    _opening("TOS3", time="2026-10-30T15:00:00Z"),  # the operator added to a held leg
]
INCOMPLETE_IDS = [
    "missing-instruction", "close-and-open", "opening-child", "unreadable-working",
    "unreadable-filled", "operator-opening-fill",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", INCOMPLETE, ids=INCOMPLETE_IDS)
async def test_unclear_operator_order_on_held_legs_blocks_without_a_handoff(order):
    set_readiness(None)
    service = real_exit_service(_reads(HELD), _reads([order]))

    telegram = await _run(service)

    service.schwab.place_order.assert_not_awaited()
    assert _handoffs(service) == []
    assert telegram.await_count == 1  # surfaced for reconciliation
    service.trade_queries.close_trade.assert_not_awaited()
    set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [
        _unfilled(_unreadable_legs("CANCELED")),  # final, never executed: changed nothing
        {**_mixed(), "orderActivityCollection": [{"executionLegs": [
            {"legId": 1, "price": 1.0, "quantity": 1, "time": "2026-10-30T13:00:00Z"}
        ]}]},  # executed before this trade's entry
    ],
    ids=["unexecuted-unreadable", "before-entry"],
)
async def test_harmless_unclear_orders_leave_the_exit_with_the_bot(order):
    service = real_exit_service(_reads(HELD), _reads([order]))

    await _run(service)

    assert _handoffs(service) == []
    service.schwab.place_order.assert_awaited_once()


# --- 07B: an execution without a broker order id is never "already saved" ----------


@pytest.mark.asyncio
async def test_exit_without_an_order_id_is_not_recovered_from_a_matching_row():
    """Codex: an empty id on the fill and on the row matched each other."""
    row = {
        "id": 500, "status": "CLOSED", "exit_price": 0.50, "exit_time": FILL_TIME,
        "exit_reason": "trailing_drawdown", "metadata": {"exit_order_id": ""},
    }
    store = _TradeStore(row=row)
    service = _persisting(store)
    service.schwab.get_order_status = AsyncMock(
        return_value={**manual_close_order("FILLED", "ORD1"), "orderId": None}
    )
    service.schwab.place_order = AsyncMock(return_value="")

    with pytest.raises(ExitPersistenceError):
        await _run(service)

    service.schwab.place_order.assert_awaited_once()
    assert store.realized == 0.0


@pytest.mark.asyncio
async def test_operator_close_without_an_order_id_is_escalated_not_adopted():
    set_readiness(None)
    close = manual_close_order()
    del close["orderId"]
    service = real_exit_service(_reads(HELD, FLAT), _reads([_closing(status="WORKING")], [close]))

    telegram = await _run(service, polls=12)

    service.schwab.place_order.assert_not_awaited()
    service.trade_queries.close_trade.assert_not_awaited()
    assert any("no broker order id" in c.args[0] for c in telegram.await_args_list)
    set_readiness(None)


# --- 07D: a startup-repaired exit is counted once by startup P&L, every restart ------


@pytest.mark.asyncio
async def test_repaired_exit_is_counted_once_by_each_startup_pnl_sync():
    from butterfly_guy.scripts.run_live import (
        _repair_filled_exit_intent,
        _startup_realized_pnl,
    )

    rows = {500: {
        "id": 500, "status": "OPEN", "entry_price": 0.30, "peak_value": 0.60, "quantity": 1,
        "pnl": None, "metadata": {},
    }}

    async def close_trade(trade_id, exit_price, exit_time, reason, pnl, peak, metadata=None,
                          **kwargs):
        assert not kwargs  # startup repair does not book risk P&L itself
        row = rows[trade_id]
        if row["status"] != "OPEN":
            return False
        row.update(status="CLOSED", pnl=pnl, metadata={**row["metadata"], **metadata})
        return True

    trade_queries = MagicMock(close_trade=AsyncMock(side_effect=close_trade))
    intent = {
        "id": 9, "quantity": 1, "broker_order_id": "ORD7",
        "raw_broker_payload": manual_close_order("FILLED", "ORD7"),
        "candidate_snapshot": {"exit_reason": "trailing_drawdown"},
    }
    await _repair_filled_exit_intent(intent, rows[500], trade_queries)

    assert rows[500]["metadata"]["exit_order_id"] == "ORD7"
    # Startup SETs realized P&L from the closed rows, so a second restart counts it again
    # exactly once, and the repair cannot run twice on a CLOSED row.
    assert _startup_realized_pnl(list(rows.values())) == pytest.approx(20.0)
    assert _startup_realized_pnl(list(rows.values())) == pytest.approx(20.0)
    with pytest.raises(RuntimeError, match="did not close exactly one OPEN trade"):
        await _repair_filled_exit_intent(intent, rows[500], trade_queries)


def test_order_identity_fixtures_name_the_fly_legs():
    """Guards the fixtures above: the unclear orders really touch trade 500's legs."""
    for order in INCOMPLETE[:3]:
        assert {leg["instrument"]["symbol"] for leg in order["orderLegCollection"]} == {
            LOWER, CENTER, UPPER,
        }
    assert dt.datetime.fromisoformat("2026-10-30T15:00:00+00:00") > ENTRY_TIME


# --- 02C: the DB gate says "not flat" (3) apart from "could not check" (1) -----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,code",
    [
        ({"ok": True, "schema_at_head": True, "paper_trades": 0}, 0),
        ({"ok": False, "schema_at_head": True, "open_spx_trades": 1, "paper_trades": 0}, 3),
        ({"ok": False, "schema_at_head": True, "nonterminal_spx_intents": 1,
          "paper_trades": 0}, 3),
        ({"ok": False, "schema_at_head": False}, 1),  # not a flatness answer
        ({"ok": False, "schema_at_head": True, "paper_trades": 2}, 1),
    ],
    ids=["flat", "open-trade", "open-intent", "schema", "paper-rows"],
)
async def test_live_db_check_exit_code_separates_not_flat_from_failure(
    monkeypatch, result, code
):
    from butterfly_guy.core.config import AppConfig
    from butterfly_guy.scripts import spx_live_db

    monkeypatch.setattr(spx_live_db, "load_config", lambda _path: AppConfig())
    monkeypatch.setattr(
        spx_live_db, "connect_read_only", AsyncMock(return_value=MagicMock(close=AsyncMock()))
    )
    monkeypatch.setattr(spx_live_db, "check", AsyncMock(return_value=result))

    assert await spx_live_db._main(["check", "--db", "butterfly_guy_spx_live"]) == code
