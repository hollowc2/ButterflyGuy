"""Independent review 2026-12-15, Phase 1B: Codex's re-review of findings 01, 02 and 07.

docs/reviews/2026-12-15-remediation-tracker.md records each verdict and reproduction.
The finding 01 tests run the real position monitor against the real OrderManager, both
reading one simulated Schwab account, so the exit ladder's own broker check is exercised.
"""

import dataclasses
import datetime as dt
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.schemas import TradeRecord
from butterfly_guy.data.schwab_client import BrokerStateUnknownError
from butterfly_guy.execution.order_manager import (
    AmbiguousOrderError,
    LiveSpread,
    broker_option_positions,
)
from butterfly_guy.services.position_service import ExitPersistenceError
from tests.test_order_manager import make_order_manager, make_settings
from tests.test_position_monitoring import EXPIRATION, _candidate
from tests.test_spx_live_test import (
    CENTER,
    ENTRY_TIME,
    FLAT,
    HELD,
    LOWER,
    UPPER,
    _restarted_trade,
    live_service,
    manual_close_order,
    run_live_monitor,
    symbol_candidate,
)

TRADE_CANDIDATE = dataclasses.replace(
    _candidate(), lower_symbol=LOWER, center_symbol=CENTER, upper_symbol=UPPER
)


def _trade(**changes):
    return TradeRecord(
        trade_id=500, trade_date=EXPIRATION, direction="PUT", entry_price=0.30,
        entry_time=ENTRY_TIME, lower_symbol=LOWER, center_symbol=CENTER, upper_symbol=UPPER,
        **changes,
    )


def _reads(first, *rest):
    """Successive broker reads: each value in turn, then the last one forever."""
    values = [first, *rest]

    def read(*_):
        return values.pop(0) if len(values) > 1 else values[0]

    return read


def real_exit_service(snapshots, orders):
    """The live monitor and a real OrderManager sharing one simulated Schwab account.

    Only the exit quote is stubbed. The bot's own exit order fills at 0.50 when sent.
    """
    service = live_service([], [])
    service.schwab.get_account_snapshot.side_effect = snapshots
    service.schwab.get_todays_orders.side_effect = orders
    service.schwab.place_order = AsyncMock(return_value="ORD1")
    service.schwab.get_order_status = AsyncMock(
        return_value=manual_close_order("FILLED", "ORD1")
    )
    om, _ = make_order_manager(make_settings(retry_interval_seconds=5))
    om.schwab = service.schwab
    om._fetch_live_spread = AsyncMock(return_value=LiveSpread(bid=0.45, mark=0.50, ask=0.55))
    service.order_manager = om
    return service


async def _run(service, polls=12, trade=None):
    return await run_live_monitor(
        service, polls=polls, trade=trade or _trade(), candidate=TRADE_CANDIDATE
    )


def _handoffs(service):
    return [
        call.args[1]["operator_exit"]
        for call in service.trade_queries.merge_metadata.await_args_list
        if "operator_exit" in call.args[1]
    ]


def _exit_reason(service):
    return service.trade_queries.close_trade.await_args.args[3]


def _closing(order_id="TOS1", time="2026-10-30T15:00:00Z", status="FILLED"):
    order = manual_close_order(status, order_id)
    for execution in order["orderActivityCollection"][0]["executionLegs"]:
        execution["time"] = time
    return order


def _with_status(status, *, child=False):
    order = manual_close_order("WORKING", "TOS1")
    order.update(filledQuantity=0, remainingQuantity=1, orderActivityCollection=[])
    if child:
        child_order = {**manual_close_order(status, "TOS2")}
        if status != "FILLED":
            child_order.update(filledQuantity=0, remainingQuantity=1, orderActivityCollection=[])
        order["childOrderStrategies"] = [child_order]
        order["status"] = "REPLACED"
        if status is None:
            del order["childOrderStrategies"][0]["status"]
    elif status is None:
        del order["status"]
    else:
        order["status"] = status
        if status == "FILLED":
            order.update(
                filledQuantity=1,
                remainingQuantity=0,
                orderActivityCollection=manual_close_order("FILLED", "TOS1")[
                    "orderActivityCollection"
                ],
            )
    return order


# --- Finding 01A: a transient position discrepancy never hands the exit away ----------


@pytest.mark.asyncio
async def test_transient_flat_read_before_an_exit_blocks_it_then_the_bot_exit_recovers():
    """Codex's reproduction: expected fly, exit signal, one flat read, then the fly again."""
    set_readiness(None)
    service = real_exit_service(_reads(HELD, FLAT, HELD), _reads([]))

    telegram = await _run(service)

    assert _handoffs(service) == []
    service.schwab.place_order.assert_awaited_once()  # the bot's own exit, after recovery
    assert _exit_reason(service) == "trailing_drawdown"
    telegram.assert_not_awaited()
    assert readiness_snapshot() == (True, None)


@pytest.mark.asyncio
async def test_persistent_position_mismatch_alerts_sends_nothing_then_recovers():
    """Legs that stay wrong are surfaced; the bot exits once Schwab shows the fly again."""
    set_readiness(None)
    lower_missing = {"securitiesAccount": {
        "positions": HELD["securitiesAccount"]["positions"][1:]
    }}

    def snapshot():  # Schwab catches up only after the operator has been alerted
        return lower_missing if readiness_snapshot() == (True, None) else HELD

    service = real_exit_service(snapshot, _reads([]))

    telegram = await _run(service, polls=20)

    assert telegram.await_count == 1  # one reconciliation alert for the repeated problem
    assert "held legs no longer match" in telegram.await_args_list[0].args[0]
    assert _handoffs(service) == []
    service.schwab.place_order.assert_awaited_once()  # nothing while the legs were wrong
    assert _exit_reason(service) == "trailing_drawdown"
    assert readiness_snapshot() == (True, None)  # the exit resolves the alert
    set_readiness(None)


@pytest.mark.asyncio
async def test_flat_account_without_operator_orders_is_not_a_takeover_at_the_ladder():
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = []
    with pytest.raises(BrokerStateUnknownError, match="no operator order explains"):
        await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)
    schwab.place_order.assert_not_called()


# --- Finding 01B: closing-order evidence wins over stale positions --------------------


@pytest.mark.asyncio
async def test_filled_operator_close_with_stale_positions_never_gets_a_bot_order():
    """Codex's reproduction: the operator's close filled, the account still lists the fly."""
    set_readiness(None)
    service = real_exit_service(
        _reads(HELD, HELD, HELD, FLAT), _reads([], [_closing()])
    )

    await _run(service)

    service.schwab.place_order.assert_not_awaited()
    assert len(_handoffs(service)) == 1
    assert _exit_reason(service) == "manual_close"  # adopted once positions caught up
    assert service.trade_queries.close_trade.await_args.args[1] == pytest.approx(0.50)
    set_readiness(None)


@pytest.mark.asyncio
async def test_monitor_hands_off_on_a_filled_close_while_positions_are_stale():
    service = real_exit_service(_reads(HELD), _reads([_closing()]))

    await _run(service, polls=3)

    service.schwab.place_order.assert_not_awaited()
    assert len(_handoffs(service)) == 1
    service.trade_queries.close_trade.assert_not_awaited()  # waits for the legs to clear


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operator",
    [
        _closing(status="WORKING"),
        _closing(status="PENDING_CANCEL"),
        {**_with_status("FILLED", child=True)},  # an edited order whose replacement filled
    ],
    ids=["working", "cancel-pending", "replacement-filled"],
)
async def test_genuine_operator_order_at_exit_time_hands_off_without_a_bot_order(operator):
    service = real_exit_service(_reads(HELD), _reads([], [operator]))

    await _run(service, polls=3)

    service.schwab.place_order.assert_not_awaited()
    assert len(_handoffs(service)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [
        _closing(time="2026-10-30T13:00:00Z"),  # closed an earlier fly on the same legs
        {**_closing(), "orderLegCollection": [
            {**leg, "instrument": {"symbol": "SPXW  261030P05800000"}}
            for leg in _closing()["orderLegCollection"]
        ]},
    ],
    ids=["before-this-entry", "other-legs"],
)
async def test_historical_or_unrelated_closing_orders_leave_the_exit_with_the_bot(order):
    service = real_exit_service(_reads(HELD), _reads([order]))

    await _run(service)

    assert _handoffs(service) == []
    service.schwab.place_order.assert_awaited_once()
    assert _exit_reason(service) == "trailing_drawdown"


@pytest.mark.asyncio
async def test_historical_close_cannot_explain_flat_legs():
    set_readiness(None)
    service = real_exit_service(_reads(FLAT), _reads([_closing(time="2026-10-30T13:00:00Z")]))

    await _run(service)

    assert _handoffs(service) == []
    service.schwab.place_order.assert_not_awaited()
    service.trade_queries.close_trade.assert_not_awaited()
    set_readiness(None)


# --- Finding 01C: unknown order statuses and incomplete accounts prove nothing ---------


UNKNOWN_STATUS_ORDERS = [
    _with_status(None),
    _with_status(""),
    _with_status("NEW_STATE"),
    _with_status("AWAITING_MANUAL_REVIEW"),
    _with_status(None, child=True),
    _with_status("NEW_STATE", child=True),
]
UNKNOWN_STATUS_IDS = [
    "missing", "empty", "unmapped", "unmapped-schwab", "missing-child", "unmapped-child",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", UNKNOWN_STATUS_ORDERS, ids=UNKNOWN_STATUS_IDS)
async def test_unknown_order_status_on_the_legs_blocks_the_exit_without_a_handoff(order):
    set_readiness(None)
    service = real_exit_service(_reads(HELD), _reads([order]))

    telegram = await _run(service)

    service.schwab.place_order.assert_not_awaited()
    assert _handoffs(service) == []
    assert telegram.await_count == 1
    assert "broker state unknown" in telegram.await_args_list[0].args[0]
    set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", UNKNOWN_STATUS_ORDERS, ids=UNKNOWN_STATUS_IDS)
async def test_unknown_order_status_anywhere_blocks_a_live_entry(order):
    om, schwab = make_order_manager(make_settings())
    schwab.get_todays_orders.return_value = [order]

    assert await om._entry_blocked_by_working_orders() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PARTIAL_FILL", "PENDING_CANCEL", "WORKING"])
async def test_active_order_anywhere_blocks_a_live_entry(status):
    om, schwab = make_order_manager(make_settings())
    schwab.get_todays_orders.return_value = [_with_status(status)]

    assert await om._entry_blocked_by_working_orders() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CANCELED", "REJECTED", "EXPIRED", "REPLACED"])
async def test_final_orders_do_not_block_a_live_entry(status):
    om, schwab = make_order_manager(make_settings())
    schwab.get_todays_orders.return_value = [_with_status(status)]

    assert await om._entry_blocked_by_working_orders() is False


@pytest.mark.asyncio
async def test_filled_order_blocks_unless_paired_with_linked_prior_entry():
    om, schwab = make_order_manager(make_settings())
    schwab.get_todays_orders.return_value = [_with_status("FILLED")]

    with pytest.raises(AmbiguousOrderError, match="Unaccounted broker execution"):
        await om._entry_blocked_by_working_orders()

    om.intent_queries = AsyncMock()
    om.intent_queries.active_broker_order_ids.return_value = set()
    om.intent_queries.intents_for_day.return_value = [
        {"broker_order_id": "ENT1", "side": "ENTRY", "status": "FILLED", "trade_id": 7}
    ]
    assert await om._entry_blocked_by_working_orders() is False


@pytest.mark.parametrize(
    "account",
    [
        {"currentBalances": {}},  # Codex's example
        {"type": "MARGIN", "currentBalances": {}},
        {"currentBalances": {"equity": 1.0}},
        {"type": "", "currentBalances": {"equity": 1.0}},
        {"type": "MARGIN", "currentBalances": {"equity": None}},
        {"type": "MARGIN", "currentBalances": {"equity": "1.0"}},
        {"type": "MARGIN", "currentBalances": {"equity": float("nan")}},
        {"type": "MARGIN", "currentBalances": {"equity": True}},
        {"type": "MARGIN", "currentBalances": []},
    ],
)
def test_account_without_positions_needs_its_type_and_a_real_balance_to_be_flat(account):
    with pytest.raises(BrokerStateUnknownError):
        broker_option_positions({"securitiesAccount": account}, "SPX")


@pytest.mark.parametrize(
    "balances", [{"equity": 1.0}, {"liquidationValue": 0}, {"liquidationValue": 25.5}]
)
def test_complete_account_without_positions_is_flat(balances):
    assert broker_option_positions(
        {"securitiesAccount": {"type": "MARGIN", "currentBalances": balances}}, "SPX"
    ) == {}


@pytest.mark.asyncio
async def test_incomplete_account_blocks_entry_and_exit():
    incomplete = {"securitiesAccount": {"currentBalances": {}}}
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = incomplete

    assert await om._assert_broker_flat_before_entry() is False
    with pytest.raises(BrokerStateUnknownError):
        await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)


@pytest.mark.asyncio
async def test_closing_fill_without_a_readable_time_is_unknown_not_operator_evidence():
    order = _closing()
    for execution in order["orderActivityCollection"][0]["executionLegs"]:
        del execution["time"]
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = HELD
    schwab.get_todays_orders.return_value = [order]

    with pytest.raises(BrokerStateUnknownError):
        await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)
    with pytest.raises(BrokerStateUnknownError):  # no entry time: cannot rule out history
        await om._operator_exit_conflict(symbol_candidate(), 1, None)


# --- Legitimate handoffs stay with the operator, across restarts too ------------------


@pytest.mark.asyncio
async def test_legitimate_handoff_survives_a_restart_with_the_real_exit_ladder():
    first = real_exit_service(_reads(HELD), _reads([], [_closing(status="WORKING")]))
    await _run(first, polls=3)
    first.schwab.place_order.assert_not_awaited()
    metadata = {}
    for call in first.trade_queries.merge_metadata.await_args_list:
        metadata.update(call.args[1])
    assert metadata["operator_exit"]["reason"]

    # The operator cancels their order; the bot restarts with the fly still held.
    trade = _restarted_trade(metadata)
    assert trade.operator_exit is True
    second = real_exit_service(_reads(HELD), _reads([_closing(status="CANCELED")]))
    await _run(second, trade=trade)

    second.schwab.place_order.assert_not_awaited()
    assert _handoffs(second) == []  # restored, not re-announced
    second.trade_queries.close_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_operator_exit_conflict_never_takes_the_bots_own_order_for_the_operator():
    """Phase 1C (Codex 01D): a bot order still listed working blocks; it never hands off.

    Phase 1B ignored the bot's own working order outright, which would send a second
    exit beside it.
    """
    om, schwab = make_order_manager(make_settings())
    om._sent_order_ids.add("ORD1")
    schwab.get_account_snapshot.return_value = HELD
    schwab.get_todays_orders.return_value = [_closing("ORD1", status="WORKING")]

    with pytest.raises(BrokerStateUnknownError, match="bot order"):
        await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)
    schwab.get_todays_orders.return_value = [_closing("ORD9", status="WORKING")]
    assert await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)


# --- Finding 07: a filled exit is saved once, with its realized P&L, or stops ----------

FILL_TIME = dt.datetime(2026, 10, 30, 15, 0, tzinfo=dt.timezone.utc)  # manual_close_order's


class _TradeStore:
    """Trade 500's row and its day's realized P&L, as close_trade's one statement sees them.

    *fail*: that many statements raise without committing. *lose_ack*: that many commit
    (row and P&L together) and then raise, as a connection lost before the reply would.
    *reads_fail*: read-backs raise too.
    """

    def __init__(self, row=None, fail=0, lose_ack=0, reads_fail=False):
        self.row = row or {"id": 500, "status": "OPEN", "metadata": {}}
        self.realized = 0.0
        self.fail, self.lose_ack, self.reads_fail = fail, lose_ack, reads_fail
        self.statements = 0

    async def close_trade(
        self, trade_id, exit_price, exit_time, exit_reason, pnl, peak_value,
        metadata=None, *, pnl_dollars=None, max_daily_loss=None,
    ):
        self.statements += 1
        if self.fail:
            self.fail -= 1
            raise ConnectionError("db unavailable")
        closed = trade_id == self.row["id"] and self.row["status"] == "OPEN"
        if closed:
            self.row.update(
                status="CLOSED", exit_price=round(exit_price, 4), exit_time=exit_time,
                exit_reason=exit_reason, pnl=pnl,
                metadata={**self.row["metadata"], **(metadata or {})},
            )
            self.realized += pnl_dollars or 0.0
        if self.lose_ack:
            self.lose_ack -= 1
            raise ConnectionError("reply lost")
        return closed

    async def get_trades_for_date(self, *_):
        if self.reads_fail:
            raise ConnectionError("db unavailable")
        return [{**self.row, "metadata": json.dumps(self.row["metadata"])}]  # as asyncpg


def _closed_by(order_id, *, reason="trailing_drawdown", time=FILL_TIME, price=0.50):
    return {
        "id": 500, "status": "CLOSED", "exit_price": price, "exit_time": time,
        "exit_reason": reason, "metadata": {"exit_order_id": order_id},
    }


def _persisting(store, snapshots=None, orders=None):
    service = real_exit_service(snapshots or _reads(HELD), orders or _reads([]))
    service.trade_queries.close_trade = store.close_trade
    service.trade_queries.get_trades_for_date = store.get_trades_for_date
    return service


@pytest.fixture(autouse=False)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(
        "butterfly_guy.services.position_service.EXIT_PERSIST_RETRY_SECONDS", 0.0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "store",
    [_TradeStore(fail=1), _TradeStore(lose_ack=1), _TradeStore(fail=1, lose_ack=1)],
    ids=["transient-failure", "commit-then-lost-reply", "failure-then-lost-reply"],
)
async def test_bot_exit_fill_is_saved_once_with_its_pnl_once(store):
    service = _persisting(store)

    await _run(service)

    service.schwab.place_order.assert_awaited_once()  # one exit order, never resubmitted
    assert store.row["status"] == "CLOSED"
    assert store.row["exit_reason"] == "trailing_drawdown"
    assert store.row["metadata"]["exit_order_id"] == "ORD1"
    assert store.realized == pytest.approx(20.0)  # (0.50 - 0.30) * 100, exactly once
    service.risk_engine.record_pnl.assert_not_awaited()  # it is part of the close
    service.risk_engine.clear_committed_exposure.assert_called_once_with(EXPIRATION)


@pytest.mark.asyncio
async def test_exit_already_saved_by_this_execution_is_accepted_without_more_pnl():
    store = _TradeStore(row=_closed_by("ORD1"))
    service = _persisting(store)

    await _run(service)

    service.schwab.place_order.assert_awaited_once()
    assert store.realized == 0.0  # recorded with that earlier commit, never again
    assert store.statements == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        # Codex's reproduction: same trade and price, an operator close five minutes later.
        _closed_by("TOS1", reason="manual_close", time=FILL_TIME + dt.timedelta(minutes=5)),
        _closed_by("TOS1"),  # only the execution identity differs
        _closed_by("ORD1", reason="manual_close"),
        _closed_by("ORD1", time=FILL_TIME + dt.timedelta(seconds=1)),
        _closed_by("ORD1", price=0.55),
        {**_closed_by("ORD1"), "metadata": {}},  # closed before exits carried an identity
    ],
    ids=["codex", "order-id", "reason", "time", "price", "no-identity"],
)
async def test_a_different_close_of_the_trade_is_never_adopted(row):
    set_readiness(None)
    store = _TradeStore(row=row)
    service = _persisting(store)

    with pytest.raises(ExitPersistenceError, match="does not hold this exit"):
        await _run(service)

    service.schwab.place_order.assert_awaited_once()
    assert store.realized == 0.0
    service.risk_engine.clear_committed_exposure.assert_not_called()
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


@pytest.mark.asyncio
async def test_persistent_db_failure_stops_for_reconciliation_without_pnl(no_retry_wait):
    set_readiness(None)
    store = _TradeStore(fail=99)
    service = _persisting(store)

    with pytest.raises(ExitPersistenceError):
        await _run(service)

    service.schwab.place_order.assert_awaited_once()
    assert store.statements == 3
    assert store.realized == 0.0
    set_readiness(None)


@pytest.mark.asyncio
async def test_committed_close_with_every_reply_lost_still_holds_its_pnl(no_retry_wait):
    """No window between the durable close and the risk P&L: they commit together."""
    set_readiness(None)
    store = _TradeStore(lose_ack=99, reads_fail=True)
    service = _persisting(store)

    with pytest.raises(ExitPersistenceError):
        await _run(service)

    service.schwab.place_order.assert_awaited_once()
    assert store.row["status"] == "CLOSED"
    assert store.realized == pytest.approx(20.0)  # once, despite three statements
    set_readiness(None)


@pytest.mark.asyncio
async def test_duplicate_recovery_of_one_fill_records_its_pnl_once():
    store = _TradeStore()
    service = live_service([], [])
    service.trade_queries.close_trade = store.close_trade
    service.trade_queries.get_trades_for_date = store.get_trades_for_date

    for _ in range(2):
        await service._close_filled_trade(
            _trade(), 0.50, FILL_TIME, "trailing_drawdown", 0.20, 0.60, metadata={},
            order_id="ORD1",
        )

    assert store.realized == pytest.approx(20.0)
    assert store.row["metadata"]["exit_order_id"] == "ORD1"


@pytest.mark.asyncio
async def test_operator_close_after_a_lost_reply_is_adopted_with_pnl_once():
    store = _TradeStore(lose_ack=1)
    service = _persisting(
        store, _reads(HELD, FLAT), _reads([_closing(status="WORKING")], [_closing()])
    )

    await _run(service)

    service.schwab.place_order.assert_not_awaited()
    assert store.row["exit_reason"] == "manual_close"
    assert store.row["metadata"]["exit_order_id"] == "TOS1"
    assert store.realized == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_paper_exit_after_a_lost_reply_is_adopted_with_pnl_once():
    store = _TradeStore(lose_ack=1)
    service = live_service([], [])
    service.config.execution.paper_trading = True
    service.order_manager.execute_exit.return_value = {
        "order_id": "PAPER", "fill_price": 0.50,
        "fill_time": dt.datetime(2026, 10, 30, 15, 0, 0, 123456, tzinfo=dt.timezone.utc),
    }
    service.trade_queries.close_trade = store.close_trade
    service.trade_queries.get_trades_for_date = store.get_trades_for_date

    await _run(service)

    service.order_manager.execute_exit.assert_awaited_once()
    assert store.row["metadata"]["exit_order_id"] == "PAPER"
    assert store.realized == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_close_with_pnl_is_one_guarded_statement():
    from butterfly_guy.db.queries import TradeQueries

    pool = MagicMock(fetchval=AsyncMock(return_value=True), execute=AsyncMock())
    queries = TradeQueries(MagicMock(pool=pool), instance_role="live")

    assert await queries.close_trade(
        500, 0.50, FILL_TIME, "trailing_drawdown", 0.20, 0.60,
        metadata={"exit_order_id": "ORD1"}, pnl_dollars=20.0, max_daily_loss=500.0,
    ) is True

    pool.execute.assert_not_awaited()
    sql, *params = pool.fetchval.await_args.args
    assert "WHERE id = $1 AND status = 'OPEN'" in sql
    assert "INSERT INTO daily_risk_state" in sql and "FROM closed" in sql
    assert params[7:] == [20.0, 500.0]
    assert json.loads(params[6])["exit_order_id"] == "ORD1"
