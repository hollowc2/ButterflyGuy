"""Independent review 2026-12-15, Phase 1 (live safety): findings 01, 07 and 15.

docs/reviews/2026-12-15-remediation-tracker.md records the verification of each finding.
"""

import asyncio
import datetime as dt
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.schwab_client import BrokerStateUnknownError, SchwabClientWrapper
from butterfly_guy.execution.order_manager import AmbiguousOrderError, broker_option_positions
from butterfly_guy.services.position_service import ExitPersistenceError
from tests.test_order_manager import make_candidate, make_order_manager, make_settings
from tests.test_spx_live_test import (
    CENTER,
    FLAT,
    HELD,
    LOWER,
    UPPER,
    live_service,
    manual_close_order,
    run_live_monitor,
)
from tests.test_trade_service import _filled_live_entry, _lock_service, _patch_filled_entry

LEG = {"instrument": {"assetType": "OPTION", "symbol": LOWER}, "longQuantity": 1}


# --- Finding 01: an incomplete broker response is unknown, never flat ---------------


@pytest.mark.parametrize(
    "snapshot",
    [
        {},
        {"securitiesAccount": {}},
        {"securitiesAccount": None},
        {"securitiesAccount": {"type": "MARGIN"}},  # no positions and no balances
        {"securitiesAccount": {"positions": None, "currentBalances": {}}},
        {"securitiesAccount": {"positions": {}}},
        {"securitiesAccount": {"positions": ["not a position"]}},
        {"securitiesAccount": {"positions": [{"longQuantity": 1}]}},
        {"securitiesAccount": {"positions": [{"instrument": {"symbol": LOWER}}]}},
        {"securitiesAccount": {"positions": [
            {"instrument": {"assetType": "OPTION"}, "longQuantity": 1}
        ]}},
        {"securitiesAccount": {"positions": [
            {"instrument": {"assetType": "OPTION", "symbol": LOWER}}
        ]}},
        {"securitiesAccount": {"positions": [
            {"instrument": {"assetType": "OPTION", "symbol": LOWER}, "longQuantity": "x"}
        ]}},
        {"securitiesAccount": {"positions": [
            {"instrument": {"assetType": "OPTION", "symbol": LOWER}, "longQuantity": True}
        ]}},
        [],
    ],
    ids=[
        "empty", "empty-account", "null-account", "no-positions-no-balances",
        "null-positions", "positions-not-list", "entry-not-dict", "no-instrument",
        "no-asset-type", "option-without-symbol", "no-quantity", "bad-quantity",
        "bool-quantity", "not-a-dict",
    ],
)
def test_incomplete_account_snapshot_is_unknown_not_flat(snapshot):
    with pytest.raises(BrokerStateUnknownError):
        broker_option_positions(snapshot, "SPX")


@pytest.mark.parametrize(
    "snapshot",
    [
        {"securitiesAccount": {"positions": []}},
        # Schwab leaves `positions` out of an account that holds none.
        {"securitiesAccount": {"type": "MARGIN", "currentBalances": {"equity": 1.0}}},
        {"securitiesAccount": {"positions": [
            {"instrument": {"assetType": "EQUITY", "symbol": "SPY"}, "longQuantity": 5},
            {"instrument": {"assetType": "OPTION", "symbol": "XSP 261030P00590000"},
             "longQuantity": 1},
        ]}},
    ],
    ids=["explicit-empty", "omitted-on-complete-account", "other-holdings"],
)
def test_complete_account_without_spx_options_is_flat(snapshot):
    assert broker_option_positions(snapshot, "SPX") == {}


def test_complete_account_snapshot_still_reports_held_legs():
    assert broker_option_positions(HELD, "SPX") == {LOWER: 1, CENTER: -2, UPPER: 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"error": "x"}, None, "[]"])
async def test_non_list_order_history_is_unknown_not_empty(payload):
    schwab = SchwabClientWrapper.__new__(SchwabClientWrapper)
    schwab._client = MagicMock()
    schwab._account_hash = "hash"
    schwab._retry = AsyncMock(return_value=MagicMock(json=MagicMock(return_value=payload)))

    with pytest.raises(BrokerStateUnknownError):
        await schwab.get_orders_for_day(dt.date(2026, 10, 30))


def _handoffs(service):
    return [
        call.args[1]["operator_exit"]
        for call in service.trade_queries.merge_metadata.await_args_list
        if "operator_exit" in call.args[1]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "snapshot,orders",
    [({}, []), ({"securitiesAccount": {}}, []), (HELD, {"error": "x"})],
    ids=["empty-account", "empty-securities-account", "non-list-orders"],
)
async def test_unknown_broker_state_keeps_bot_exit_ownership_and_alerts(snapshot, orders):
    """The review's reproduction: {} + [] used to hand the exit to the operator for good."""
    set_readiness(None)
    service = live_service([snapshot] * 6, [orders] * 6)
    if isinstance(orders, dict):
        service.schwab.get_todays_orders.side_effect = BrokerStateUnknownError("orders")

    telegram = await run_live_monitor(service, polls=12)

    assert _handoffs(service) == []
    events = [c.args[0] for c in service.decision_queries.log_event.await_args_list]
    assert "exit_handed_to_operator" not in events
    assert "manual_exit_signal_suppressed" not in events
    # The bot still owns and attempts its exit (its own pre-submit check re-reads Schwab).
    assert service.order_manager.execute_exit.await_count > 0
    service.trade_queries.close_trade.assert_not_awaited()
    assert sum("exit check:" in c.args[0] for c in telegram.await_args_list) == 1
    assert sum("EXIT ORDER FAILED" in c.args[0] for c in telegram.await_args_list) == 1
    assert readiness_snapshot() == (False, "broker_state_unknown")
    set_readiness(None)


@pytest.mark.asyncio
async def test_position_visibility_delay_after_entry_is_not_an_operator_handoff():
    """Schwab can list the fill's order before the account shows the new legs."""
    set_readiness(None)
    service = live_service([FLAT] + [HELD] * 5, [[]] * 6)

    telegram = await run_live_monitor(service, polls=12)

    assert _handoffs(service) == []
    assert service.order_manager.execute_exit.await_count > 0
    assert not any("exit check:" in c.args[0] for c in telegram.await_args_list)
    assert sum("EXIT ORDER FAILED" in c.args[0] for c in telegram.await_args_list) == 1
    assert readiness_snapshot() == (True, None)


@pytest.mark.asyncio
async def test_flat_legs_with_an_operator_closing_fill_still_hand_off():
    """Leg-by-leg closes in ToS are real operator evidence: the exit is theirs."""
    leg_close = manual_close_order()
    leg_close["orderLegCollection"] = leg_close["orderLegCollection"][:1]
    service = live_service([FLAT] * 6, [[leg_close]] * 6)

    await run_live_monitor(service, polls=12)

    assert len(_handoffs(service)) == 1
    service.order_manager.execute_exit.assert_not_awaited()
    service.trade_queries.close_trade.assert_not_awaited()
    set_readiness(None)


@pytest.mark.asyncio
async def test_exit_conflict_check_never_reads_an_unknown_account_as_an_operator_close():
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = {}
    candidate = make_candidate(5900, 5950, 6000, 3)
    candidate.lower_symbol, candidate.center_symbol, candidate.upper_symbol = (
        LOWER, CENTER, UPPER,
    )

    with pytest.raises(BrokerStateUnknownError):
        await om._operator_exit_conflict(candidate, 1, None)


@pytest.mark.asyncio
async def test_entry_flatness_check_blocks_on_an_unknown_account():
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {}}

    assert await om._assert_broker_flat_before_entry() is False


# --- Finding 07: a confirmed exit fill must reach the database or stop for recovery ---


def _bot_fill():
    return {
        "order_id": "ORD1",
        "fill_price": 0.50,
        "fill_time": dt.datetime(2026, 10, 30, 15, 0, tzinfo=dt.timezone.utc),
        "ladder_steps": [{"step": 0, "filled": True}],
        "broker_fill_evidence": {"status": "FILLED"},
    }


def _closed_row(exit_price):
    return {
        "id": 500, "status": "CLOSED", "exit_price": exit_price,
        "exit_reason": "trailing_drawdown", "exit_time": _bot_fill()["fill_time"],
        "metadata": {"exit_order_id": "ORD1"},
    }


@pytest.mark.asyncio
async def test_exit_fill_persistence_is_retried_without_another_order():
    service = live_service([HELD] * 6, [[]] * 6)
    service.order_manager.execute_exit.return_value = _bot_fill()
    service.trade_queries.close_trade = AsyncMock(side_effect=[ConnectionError("db"), True])

    await run_live_monitor(service, polls=12)

    service.order_manager.execute_exit.assert_awaited_once()
    assert service.trade_queries.close_trade.await_count == 2
    # Phase 1B: the P&L rides in the guarded close, so a retry cannot double it.
    assert service.trade_queries.close_trade.await_args.kwargs["pnl_dollars"] == pytest.approx(
        20.0
    )
    service.risk_engine.record_pnl.assert_not_awaited()


@pytest.mark.asyncio
async def test_exit_fill_whose_close_committed_before_a_lost_reply_is_not_an_error():
    service = live_service([HELD] * 6, [[]] * 6)
    fill = _bot_fill()
    fill["fill_price"] = 0.48765  # stored as NUMERIC(10,4)
    service.order_manager.execute_exit.return_value = fill
    service.trade_queries.close_trade = AsyncMock(side_effect=[ConnectionError("db"), False])
    service.trade_queries.get_trades_for_date = AsyncMock(return_value=[_closed_row(0.4877)])

    await run_live_monitor(service, polls=12)

    service.order_manager.execute_exit.assert_awaited_once()
    # Phase 1B: the first statement committed the P&L with the close; none is added now.
    service.risk_engine.record_pnl.assert_not_awaited()
    service.risk_engine.clear_committed_exposure.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "close_trade,rows",
    [
        (AsyncMock(side_effect=ConnectionError("db down")), []),
        (AsyncMock(return_value=False), []),
        (AsyncMock(return_value=False), [_closed_row(0.95)]),  # closed by someone else
    ],
    ids=["db-down", "no-open-row", "closed-differently"],
)
async def test_unpersisted_exit_fill_stops_the_monitor_for_reconciliation(close_trade, rows):
    set_readiness(None)
    service = live_service([HELD] * 6, [[]] * 6)
    service.order_manager.execute_exit.return_value = _bot_fill()
    service.trade_queries.close_trade = close_trade
    service.trade_queries.get_trades_for_date = AsyncMock(return_value=rows)

    with pytest.raises(ExitPersistenceError):
        await run_live_monitor(service, polls=12)

    service.order_manager.execute_exit.assert_awaited_once()  # never a second exit order
    service.risk_engine.record_pnl.assert_not_awaited()
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


@pytest.mark.asyncio
async def test_unpersisted_manual_close_fill_stops_the_monitor_for_reconciliation():
    set_readiness(None)
    service = live_service([HELD, FLAT], [[manual_close_order("WORKING")], [manual_close_order()]])
    service.trade_queries.close_trade = AsyncMock(side_effect=ConnectionError("db down"))
    service.trade_queries.get_trades_for_date = AsyncMock(return_value=[])

    with pytest.raises(ExitPersistenceError):
        await run_live_monitor(service, polls=12)

    service.order_manager.execute_exit.assert_not_awaited()
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


# --- Finding 15: the session entry lock is released on every exceptional path --------


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError("lock query"), asyncio.CancelledError()])
async def test_failed_lock_query_returns_its_connection(error):
    service, conn = _lock_service(None)
    pool = service.trade_queries.db.pool
    pool.acquire = AsyncMock(return_value=conn)
    conn.fetchval = AsyncMock(side_effect=error)

    with pytest.raises(type(error)):
        await service._acquire_entry_lock("SPX", dt.date(2026, 10, 30))

    pool.release.assert_awaited_once_with(conn)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError("risk db"), asyncio.CancelledError()])
async def test_failed_risk_recheck_under_the_lock_releases_it(error):
    f = _filled_live_entry()
    f.risk_engine.can_trade.side_effect = [(True, "ok"), error]  # fails only under the lock

    with _patch_filled_entry(f.selection), pytest.raises(type(error)):
        await f.service.attempt_entry()

    f.order_manager.execute_single_attempt.assert_not_awaited()
    f.service._release_entry_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_entry_order_releases_the_lock():
    f = _filled_live_entry()
    f.order_manager.execute_single_attempt.side_effect = asyncio.CancelledError()

    with _patch_filled_entry(f.selection), pytest.raises(asyncio.CancelledError):
        await f.service.attempt_entry()

    f.service._release_entry_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_any_failure_recording_a_broker_fill_is_an_ambiguous_order():
    """A fill the DB never saw must halt for reconciliation, not count as an entry error."""
    f = _filled_live_entry()
    fill = dict(f.order_manager.execute_single_attempt.return_value)
    del fill["fill_time"]
    f.order_manager.execute_single_attempt.return_value = fill

    with _patch_filled_entry(f.selection), pytest.raises(
        AmbiguousOrderError, match="broker fill was not fully persisted"
    ):
        await f.service.attempt_entry()

    f.trade_queries.insert_trade.assert_not_awaited()
    f.service._release_entry_lock.assert_awaited_once()

