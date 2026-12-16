"""Independent review 2026-12-15, Phase 1E: Codex's review of Phase 1D (01K, 01L, 01M, 07E).

docs/reviews/2026-12-15-remediation-tracker.md records each verdict and reproduction.
The exit experiments reuse Phase 1D's simulated clock and Schwab account (real monitor,
OrderManager and mid_walk pricing); here the broker *request* fails instead of lagging.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.schwab_client import BrokerStateUnknownError
from butterfly_guy.execution.order_manager import BrokerFillError, LiveSpread, parse_broker_fill
from tests.test_order_manager import make_order_manager, make_settings
from tests.test_review_20261215_phase1b import _handoffs, _reads, _run, real_exit_service
from tests.test_review_20261215_phase1d import (
    ASK,
    BID,
    MARK,
    _run_sim,
    _Sim,
    _sim_service,
)
from tests.test_spx_live_test import ENTRY_TIME, HELD, manual_close_order, symbol_candidate

# What SchwabClientWrapper._retry raises once its attempts are exhausted.
EXHAUSTED = "API call failed after 3 retries: 503 Service Unavailable"


class _FailingSim(_Sim):
    """Phase 1D's account, but the first *failures* history reads after a cancel fail."""

    def __init__(self, failures=1, *, account_failures=0, **kwargs):
        super().__init__(stale_reads=0, **kwargs)
        self.failures = failures
        self.account_failures = account_failures
        self.pending_failures = 0
        self.pending_account_failures = 0
        self.failed_reads = 0

    async def cancel_order(self, order_id):
        await super().cancel_order(order_id)
        self.pending_failures = self.failures
        self.pending_account_failures = self.account_failures

    async def get_todays_orders(self):
        if self.pending_failures:
            self.pending_failures -= 1
            self.failed_reads += 1
            raise RuntimeError(EXHAUSTED)
        return await super().get_todays_orders()

    async def get_account_snapshot(self):
        if self.pending_account_failures:
            self.pending_account_failures -= 1
            raise RuntimeError(EXHAUSTED)
        return HELD


def _failing_service(sim):
    service = _sim_service(sim)
    service.schwab.get_account_snapshot.side_effect = sim.get_account_snapshot
    return service


# --- 01K: a failed broker read before an order is unknown state, like a stale one ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sim",
    [_FailingSim(failures=1), _FailingSim(failures=0, account_failures=1)],
    ids=["order-history", "account"],
)
async def test_failed_broker_read_after_each_cancel_keeps_the_walk(sim):
    """Codex's 01K reproduction: 15 orders at the mid (0.50), none at the bid, no alert."""
    set_readiness(None)
    service = _failing_service(sim)

    telegram = await _run_sim(service, sim)

    assert sim.limits == [0.50, 0.45, 0.40, 0.30]
    assert service.trade_queries.close_trade.await_args.args[3] == "trailing_drawdown"
    assert _handoffs(service) == []
    telegram.assert_not_awaited()
    assert readiness_snapshot() == (True, None)


@pytest.mark.asyncio
async def test_persistent_order_history_outage_escalates_and_sends_nothing_more():
    set_readiness(None)
    sim = _FailingSim(failures=10**6, max_sleeps=400)
    service = _failing_service(sim)

    telegram = await _run_sim(service, sim)

    assert sim.limits == [0.50]
    texts = [c.args[0] for c in telegram.await_args_list if "exit blocked" in c.args[0]]
    assert len(texts) == 1
    assert "exit_blocked" in (readiness_snapshot()[1] or "")
    service.trade_queries.close_trade.assert_not_awaited()
    set_readiness(None)


@pytest.mark.asyncio
async def test_failed_broker_read_before_submission_is_unknown_not_a_generic_error():
    om, schwab = make_order_manager(make_settings())
    schwab.get_account_snapshot = AsyncMock(side_effect=RuntimeError(EXHAUSTED))
    with pytest.raises(BrokerStateUnknownError, match="broker read failed"):
        await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)

    schwab.get_account_snapshot = AsyncMock(return_value=HELD)
    schwab.get_todays_orders = AsyncMock(side_effect=RuntimeError(EXHAUSTED))
    with pytest.raises(BrokerStateUnknownError, match="broker read failed"):
        await om._operator_exit_conflict(symbol_candidate(), 1, ENTRY_TIME)


@pytest.mark.asyncio
async def test_failed_broker_read_in_the_monitor_check_is_a_problem_not_a_lost_poll():
    set_readiness(None)
    service = real_exit_service(_reads(HELD), _reads([]))
    service.schwab.get_todays_orders.side_effect = [RuntimeError(EXHAUSTED)] + [[]] * 40

    await _run(service, polls=0)  # one poll only

    service.schwab.place_order.assert_awaited_once()  # the exit still ran that poll
    set_readiness(None)


# --- 01L: no new order after the exit's deadline, however long the read took ---------


@pytest.mark.asyncio
async def test_a_broker_read_that_ends_past_the_deadline_never_admits_an_order():
    """Codex: a read began at 299 s and succeeded at 302 s; a 0.45 order went out."""

    class _SlowRead(_Sim):
        slowed = False

        async def get_todays_orders(self):
            if self.limits and not self.slowed:  # the first read after ORD1's cancel
                self.slowed = True
                self.t = 302.0
            return await super().get_todays_orders()

    sim = _SlowRead(stale_reads=0)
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

    with patch("butterfly_guy.execution.order_manager.asyncio.sleep", new=sim.sleep), \
         patch("butterfly_guy.execution.order_manager.monotonic", new=sim.monotonic), \
         patch("butterfly_guy.execution.order_manager.now_utc", new=sim.now):
        result = await om.execute_exit(
            symbol_candidate(), 0.5, trade_id=500, entry_time=ENTRY_TIME
        )

    assert result is None  # the exit failed by its deadline: the monitor's failure path
    assert sim.limits == [0.50]


# --- 01M: the stall alert never claims what the bot cannot know ----------------------


@pytest.mark.asyncio
async def test_stall_alert_does_not_claim_that_no_order_is_working():
    set_readiness(None)
    sim = _Sim(stale_reads=10**6, max_sleeps=400)
    service = _sim_service(sim)

    telegram = await _run_sim(service, sim)

    text = next(c.args[0] for c in telegram.await_args_list if "exit blocked" in c.args[0])
    assert "No exit order is working" not in text
    assert "uncertain" in text and "Verify" in text and "working orders" in text
    set_readiness(None)


# --- 07E: a broker response for another order is never this order's fill ------------


def test_fill_naming_a_different_order_than_requested_is_rejected():
    with pytest.raises(BrokerFillError, match="does not match"):
        parse_broker_fill(manual_close_order("FILLED", "DIFFERENT"), 1, "ORD1")
    with pytest.raises(BrokerFillError, match="does not match"):
        parse_broker_fill(manual_close_order("FILLED", " DIFFERENT "), 1, " ORD1 ")


@pytest.mark.parametrize("response_id", [None, "", " ORD1 "], ids=["omitted", "blank", "padded"])
def test_fill_without_a_contradicting_id_keeps_the_requested_one(response_id):
    order = manual_close_order("FILLED", "ORD1")
    if response_id is None:
        del order["orderId"]
    else:
        order["orderId"] = response_id
    assert parse_broker_fill(order, 1, "ORD1").order_id == "ORD1"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["fill-poll", "post-cancel"])
async def test_contradicting_status_response_is_rejected_before_the_intent_is_updated(path):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = MagicMock(update_broker_status=AsyncMock())
    schwab.get_order_status = AsyncMock(
        return_value=manual_close_order("FILLED", "DIFFERENT")
    )
    with pytest.raises(BrokerFillError, match="does not match"):
        if path == "fill-poll":
            await om._wait_for_fill("ORD1", 5, intent_id=7)
        else:
            await om._check_post_cancel_fill("ORD1", 1, order_type="exit", intent_id=7)
    om.intent_queries.update_broker_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_exit_whose_fill_names_another_order_stops_without_booking_it():
    """Codex: requested ORD1, the response said DIFFERENT; the close was booked at +$20."""
    from butterfly_guy.execution.order_manager import BrokerFillError as Halt

    set_readiness(None)
    service = real_exit_service(_reads(HELD), _reads([]))
    service.schwab.get_order_status = AsyncMock(
        return_value=manual_close_order("FILLED", "DIFFERENT")
    )

    with pytest.raises(Halt):
        await _run(service)

    service.schwab.place_order.assert_awaited_once()
    service.trade_queries.close_trade.assert_not_awaited()
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)
