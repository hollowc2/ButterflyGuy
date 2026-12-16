"""Independent review 2026-12-15, Phase 1D: Codex's review of Phase 1C (01H, 01I, 01J, 07).

docs/reviews/2026-12-15-remediation-tracker.md records each verdict and reproduction.
The 01H tests rerun Codex's delayed-history experiment: the real position monitor and
OrderManager, mid_walk pricing, a simulated clock, and a simulated Schwab account whose
order history lags the cancels its order-status endpoint has already confirmed.
"""

import asyncio
import datetime as dt
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.schemas import TradeRecord
from butterfly_guy.data.schwab_client import BrokerStateUnknownError
from butterfly_guy.execution.order_manager import LiveSpread, operator_exit_evidence
from tests.test_order_manager import make_order_manager, make_settings
from tests.test_position_monitoring import EXPIRATION
from tests.test_review_20261215_phase1b import (
    TRADE_CANDIDATE,
    _closing,
    _handoffs,
    _reads,
    _run,
    _trade,
    real_exit_service,
)
from tests.test_review_20261215_phase1c import _unfilled
from tests.test_spx_live_test import (
    CENTER,
    ENTRY_TIME,
    FLAT,
    HELD,
    LOWER,
    UPPER,
    live_service,
    manual_close_order,
    symbol_candidate,
)

START = dt.datetime(2026, 10, 30, 15, 0, tzinfo=dt.timezone.utc)
BID, MARK, ASK = 0.30, 0.50, 0.70


class _Sim:
    """Simulated clock and Schwab account (Codex's 01H experiment).

    An exit order fills when its credit limit is at or below the bid; otherwise it rests
    until cancelled, and the order-status endpoint confirms the cancel at once. Order
    history lists a cancelled order as still WORKING for *stale_reads* more reads.
    """

    def __init__(self, stale_reads=1, *, stale_without_id=False, max_sleeps=2000):
        self.t = 0.0
        self.status: dict[str, str] = {}
        self.stale: dict[str, int] = {}
        self.stale_reads = stale_reads
        self.stale_without_id = stale_without_id
        self.limits: list[float] = []
        self.sleeps = 0
        self.max_sleeps = max_sleeps

    def monotonic(self):
        return self.t

    def now(self):
        return START + dt.timedelta(seconds=self.t)

    async def sleep(self, seconds=0, *_):
        self.sleeps += 1
        if self.sleeps > self.max_sleeps:
            raise asyncio.CancelledError
        self.t += float(seconds)

    def build_close(self, _candidate, limit, _quantity):
        return {"limit": limit}

    async def place_order(self, spec):
        order_id = f"ORD{len(self.limits) + 1}"
        self.limits.append(spec["limit"])
        self.status[order_id] = "FILLED" if spec["limit"] <= BID + 1e-9 else "WORKING"
        return order_id

    async def cancel_order(self, order_id):
        if self.status[order_id] == "WORKING":
            self.status[order_id] = "CANCELED"
            self.stale[order_id] = self.stale_reads

    async def get_order_status(self, order_id):
        if self.status[order_id] == "FILLED":
            return manual_close_order("FILLED", order_id)
        return {"orderId": order_id, "status": self.status[order_id]}

    async def get_todays_orders(self):
        orders = []
        for order_id, status in self.status.items():
            if self.stale.get(order_id, 0) > 0:
                self.stale[order_id] -= 1
                order = _unfilled(_closing(order_id, status="WORKING"))
                if self.stale_without_id:
                    del order["orderId"]
                orders.append(order)
            elif status == "FILLED":
                orders.append(_closing(order_id))
            else:
                orders.append(_unfilled(_closing(order_id, status=status)))
        return orders


def _sim_service(sim, **settings):
    from tests.test_position_monitoring import _quotes

    service = live_service([], [])
    service._extract_quotes = MagicMock(return_value=_quotes())  # a quote on every poll
    service.config.position_data.poll_interval_seconds = 2
    service.schwab.get_account_snapshot.side_effect = None
    service.schwab.get_account_snapshot.return_value = HELD
    service.schwab.get_todays_orders.side_effect = sim.get_todays_orders
    service.schwab.place_order = AsyncMock(side_effect=sim.place_order)
    service.schwab.cancel_order = AsyncMock(side_effect=sim.cancel_order)
    service.schwab.get_order_status = AsyncMock(side_effect=sim.get_order_status)
    om, _ = make_order_manager(make_settings(
        exit_pricing="mid_walk", price_ladder_steps=4, price_ladder_step=0.05,
        retry_interval_seconds=20, order_timeout_seconds=300, **settings,
    ))
    om.schwab = service.schwab
    om.builder.build_butterfly_close.side_effect = sim.build_close
    om._fetch_live_spread = AsyncMock(return_value=LiveSpread(bid=BID, mark=MARK, ask=ASK))
    service.order_manager = om
    return service


async def _run_sim(service, sim):
    with patch(
        "butterfly_guy.services.position_service.is_market_open", return_value=True
    ), patch(
        "butterfly_guy.services.position_service.session_date", return_value=EXPIRATION
    ), patch(
        "butterfly_guy.services.position_service.get_0dte_expiration", return_value=EXPIRATION
    ), patch("butterfly_guy.services.position_service.asyncio.sleep", new=sim.sleep), patch(
        "butterfly_guy.execution.order_manager.monotonic", new=sim.monotonic
    ), patch(
        "butterfly_guy.execution.order_manager.now_utc", new=sim.now
    ), patch(
        "butterfly_guy.services.position_service.notify_telegram",
        new=AsyncMock(return_value=True),
    ) as telegram:
        try:
            await service.monitor_loop(_trade(), TRADE_CANDIDATE)
        except asyncio.CancelledError:
            pass
    return telegram


# --- 01H: a lagging order history never stops the walk toward the bid ---------------


@pytest.mark.asyncio
async def test_codex_control_with_prompt_history_walks_mid_to_bid():
    set_readiness(None)
    sim = _Sim(stale_reads=0)
    service = _sim_service(sim)

    await _run_sim(service, sim)

    assert sim.limits == [0.50, 0.45, 0.40, 0.30]
    assert service.trade_queries.close_trade.await_args.args[3] == "trailing_drawdown"
    set_readiness(None)


@pytest.mark.asyncio
async def test_one_stale_history_read_per_cancel_keeps_the_walk_and_the_deadline():
    """Codex's 01H reproduction: 16 orders at 0.50 and no exit before the fix."""
    set_readiness(None)
    sim = _Sim(stale_reads=1, max_sleeps=1000)
    service = _sim_service(sim)

    telegram = await _run_sim(service, sim)

    assert sim.limits == [0.50, 0.45, 0.40, 0.30]  # never a second order beside a live one
    assert service.trade_queries.close_trade.await_args.args[3] == "trailing_drawdown"
    assert sim.t < 300  # inside the ladder's own timeout
    assert _handoffs(service) == []
    telegram.assert_not_awaited()
    assert readiness_snapshot() == (True, None)


@pytest.mark.asyncio
async def test_history_lag_past_the_settle_budget_resumes_the_same_exit():
    """The ladder gives up for now, but the next signal continues its walk, not restarts it."""
    set_readiness(None)
    sim = _Sim(stale_reads=17, max_sleeps=1000)  # past one 15 s in-ladder settle window
    service = _sim_service(sim)

    await _run_sim(service, sim)

    assert sim.limits == [0.50, 0.45, 0.40, 0.30]
    assert service.trade_queries.close_trade.await_args.args[3] == "trailing_drawdown"
    assert _handoffs(service) == []
    set_readiness(None)


@pytest.mark.asyncio
async def test_history_that_never_agrees_escalates_and_times_out_without_a_second_order():
    set_readiness(None)
    sim = _Sim(stale_reads=10**6, max_sleeps=400)
    service = _sim_service(sim)

    telegram = await _run_sim(service, sim)

    assert sim.limits == [0.50]  # nothing beside the order history still lists
    assert _handoffs(service) == []
    blocked = [c.args[0] for c in telegram.await_args_list if "exit is blocked" in c.args[0]]
    assert len(blocked) == 1  # escalated once, not every poll
    assert "exit_blocked" in (readiness_snapshot()[1] or "")
    service.trade_queries.close_trade.assert_not_awaited()
    set_readiness(None)


@pytest.mark.asyncio
async def test_an_exit_episode_keeps_its_original_deadline_across_interruptions():
    sim = _Sim(stale_reads=10**6)
    om, _ = make_order_manager(make_settings(
        exit_pricing="mid_walk", price_ladder_steps=4, retry_interval_seconds=20,
        order_timeout_seconds=300,
    ))
    om.schwab.get_account_snapshot.return_value = HELD
    om.schwab.get_todays_orders.side_effect = sim.get_todays_orders
    om.schwab.place_order = AsyncMock(side_effect=sim.place_order)
    om.schwab.cancel_order = AsyncMock(side_effect=sim.cancel_order)
    om.schwab.get_order_status = AsyncMock(side_effect=sim.get_order_status)
    om.builder.build_butterfly_close.side_effect = sim.build_close
    om._fetch_live_spread = AsyncMock(return_value=LiveSpread(bid=BID, mark=MARK, ask=ASK))

    outcomes = []
    with patch("butterfly_guy.execution.order_manager.asyncio.sleep", new=sim.sleep), \
         patch("butterfly_guy.execution.order_manager.monotonic", new=sim.monotonic), \
         patch("butterfly_guy.execution.order_manager.now_utc", new=sim.now):
        while not outcomes or outcomes[-1] == "blocked":
            try:
                outcomes.append(await om.execute_exit(
                    symbol_candidate(), 0.5, trade_id=500, entry_time=ENTRY_TIME
                ))
            except BrokerStateUnknownError:
                outcomes.append("blocked")
            await sim.sleep(2)  # the monitor's poll

    assert outcomes[-1] is None  # the exit failed by its original 300 s deadline
    assert 300 <= sim.t < 300 + 15 + 2 + 1
    assert sim.limits == [0.50]
    assert 500 not in om._exit_episodes  # the next signal starts a new exit


# --- 01I: an order without an id has unknown ownership -----------------------------


@pytest.mark.asyncio
async def test_stale_bot_order_without_an_id_is_not_an_operator_takeover():
    """Codex: the stale WORKING copy of the bot's cancelled order had no orderId."""
    set_readiness(None)
    sim = _Sim(stale_reads=1, stale_without_id=True, max_sleeps=1000)
    service = _sim_service(sim)

    await _run_sim(service, sim)

    assert _handoffs(service) == []
    assert sim.limits == [0.50, 0.45, 0.40, 0.30]
    set_readiness(None)


@pytest.mark.parametrize("order_id", [None, "", "   "], ids=["missing", "empty", "blank"])
def test_order_on_the_legs_without_a_usable_id_is_unknown(order_id):
    order = _closing(status="WORKING")
    if order_id is None:
        del order["orderId"]
    else:
        order["orderId"] = order_id
    with pytest.raises(BrokerStateUnknownError, match="no broker order id"):
        operator_exit_evidence([order], {LOWER, CENTER, UPPER}, ENTRY_TIME, set())


def test_order_mixing_bot_and_other_ids_is_unknown():
    order = _closing("ORD1", status="REPLACED")
    order["childOrderStrategies"] = [_closing("TOS2", status="WORKING")]
    with pytest.raises(BrokerStateUnknownError, match="bot and"):
        operator_exit_evidence([order], {LOWER, CENTER, UPPER}, ENTRY_TIME, {"ORD1"})


# --- 01J: an operator close is adopted only if it closes exactly the held fly ------


def _reversed_close():
    order = manual_close_order()
    order["orderType"] = "NET_DEBIT"
    for leg in order["orderLegCollection"]:
        leg["instruction"] = {"SELL_TO_CLOSE": "BUY_TO_CLOSE", "BUY_TO_CLOSE": "SELL_TO_CLOSE"}[
            leg["instruction"]
        ]
    return order


def _swapped_quantities():
    order = manual_close_order()
    legs = order["orderLegCollection"]
    legs[0]["quantity"], legs[1]["quantity"] = 2, 1  # lower sells 2, center buys 1
    executions = order["orderActivityCollection"][0]["executionLegs"]
    executions[0]["quantity"], executions[1]["quantity"] = 2, 1
    return order


def _debit_close():
    order = manual_close_order()
    order["orderType"] = "NET_DEBIT"
    for execution in order["orderActivityCollection"][0]["executionLegs"]:
        if execution["legId"] == 2:
            execution["price"] = 2.00  # 2.00 - 2*2.00 + 0.50: a debit to close a long fly
    return order


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "close", [_reversed_close(), _swapped_quantities(), _debit_close()],
    ids=["reversed-sides", "swapped-quantities", "debit"],
)
async def test_operator_close_that_is_not_exactly_the_held_fly_is_never_adopted(close):
    set_readiness(None)
    service = real_exit_service(
        _reads(HELD, FLAT), _reads([_closing(status="WORKING")], [close])
    )

    telegram = await _run(service, polls=12)

    service.schwab.place_order.assert_not_awaited()  # it is still the operator's exit
    assert len(_handoffs(service)) == 1
    service.trade_queries.close_trade.assert_not_awaited()  # no P&L from unproven evidence
    assert any("does not close the held fly" in c.args[0] for c in telegram.await_args_list)
    set_readiness(None)


@pytest.mark.asyncio
async def test_operator_close_with_a_blank_order_id_is_not_adopted():
    set_readiness(None)
    close = manual_close_order()
    close["orderId"] = "   "
    service = real_exit_service(_reads(HELD, FLAT), _reads([_closing(status="WORKING")], [close]))

    await _run(service, polls=12)

    service.schwab.place_order.assert_not_awaited()
    service.trade_queries.close_trade.assert_not_awaited()
    set_readiness(None)


def test_blank_execution_identity_never_matches_a_saved_row():
    from butterfly_guy.services.position_service import _row_holds_exit

    row = {
        "status": "CLOSED", "exit_price": 0.5, "exit_reason": "r",
        "exit_time": START, "metadata": {"exit_order_id": "   "},
    }
    assert _row_holds_exit(row, "   ", "r", START, 0.5) is False


# --- 07D: startup repair refuses a contradictory or missing execution identity ------


def _exit_intent(broker_order_id, payload_order_id="ORD7"):
    payload = manual_close_order("FILLED", payload_order_id)
    if payload_order_id is None:
        del payload["orderId"]
    return {
        "id": 9, "quantity": 1, "broker_order_id": broker_order_id,
        "raw_broker_payload": payload,
        "candidate_snapshot": {"exit_reason": "trailing_drawdown"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intent",
    [_exit_intent(None), _exit_intent("  "), _exit_intent("DIFFERENT")],
    ids=["missing", "blank", "contradictory"],
)
async def test_startup_exit_repair_refuses_an_unusable_identity(intent):
    from butterfly_guy.scripts.run_live import _repair_filled_exit_intent

    trade_queries = MagicMock(close_trade=AsyncMock(return_value=True))
    open_trade = {"id": 500, "entry_price": 0.30, "peak_value": 0.60}

    with pytest.raises(RuntimeError, match="order id"):
        await _repair_filled_exit_intent(intent, open_trade, trade_queries)
    trade_queries.close_trade.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload_id", ["ORD7", None], ids=["matching", "payload-without-id"])
async def test_startup_exit_repair_keeps_a_consistent_identity(payload_id):
    from butterfly_guy.scripts.run_live import _repair_filled_exit_intent

    trade_queries = MagicMock(close_trade=AsyncMock(return_value=True))
    await _repair_filled_exit_intent(
        _exit_intent("ORD7", payload_id), {"id": 500, "entry_price": 0.30}, trade_queries
    )
    assert trade_queries.close_trade.await_args.kwargs["metadata"]["exit_order_id"] == "ORD7"


def test_fixture_trade_is_a_long_fly():
    trade = _trade()
    assert isinstance(trade, TradeRecord) and trade.quantity == 1
