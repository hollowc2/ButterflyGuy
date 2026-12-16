"""Independent review 2026-12-15, Phase 1B: Codex's re-review of findings 01, 02 and 07.

docs/reviews/2026-12-15-remediation-tracker.md records each verdict and reproduction.
The finding 01 tests run the real position monitor against the real OrderManager, both
reading one simulated Schwab account, so the exit ladder's own broker check is exercised.
"""

import dataclasses
from unittest.mock import AsyncMock

import pytest

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.schemas import TradeRecord
from butterfly_guy.data.schwab_client import BrokerStateUnknownError
from butterfly_guy.execution.order_manager import LiveSpread, broker_option_positions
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
    if child:
        order["childOrderStrategies"] = [{**manual_close_order(status, "TOS2")}]
        order["status"] = "REPLACED"
        if status is None:
            del order["childOrderStrategies"][0]["status"]
    elif status is None:
        del order["status"]
    else:
        order["status"] = status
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
        await om._operator_exit_conflict(symbol_candidate(), 1, set(), ENTRY_TIME)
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
@pytest.mark.parametrize("status", ["FILLED", "CANCELED", "REJECTED", "EXPIRED", "REPLACED"])
async def test_final_orders_do_not_block_a_live_entry(status):
    om, schwab = make_order_manager(make_settings())
    schwab.get_todays_orders.return_value = [_with_status(status)]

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
        await om._operator_exit_conflict(symbol_candidate(), 1, set(), ENTRY_TIME)


@pytest.mark.asyncio
async def test_closing_fill_without_a_readable_time_is_unknown_not_operator_evidence():
    order = _closing()
    for execution in order["orderActivityCollection"][0]["executionLegs"]:
        del execution["time"]
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = HELD
    schwab.get_todays_orders.return_value = [order]

    with pytest.raises(BrokerStateUnknownError):
        await om._operator_exit_conflict(symbol_candidate(), 1, set(), ENTRY_TIME)
    with pytest.raises(BrokerStateUnknownError):  # no entry time: cannot rule out history
        await om._operator_exit_conflict(symbol_candidate(), 1, set(), None)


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
async def test_operator_exit_conflict_ignores_the_bots_own_orders():
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = HELD
    schwab.get_todays_orders.return_value = [_closing("ORD1", status="WORKING")]

    assert await om._operator_exit_conflict(symbol_candidate(), 1, {"ORD1"}, ENTRY_TIME) is None
    assert await om._operator_exit_conflict(symbol_candidate(), 1, {"ORD9"}, ENTRY_TIME)
