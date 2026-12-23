"""Independent review 2026-12-15, Phase 1F: Codex's review of Phase 1E (01L, 01M, 01N).

docs/reviews/2026-12-15-remediation-tracker.md records each verdict and reproduction.
"""

import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.data.schwab_client import BrokerStateUnknownError
from butterfly_guy.execution.order_manager import IntentPersistenceError, LiveSpread
from tests.test_order_manager import make_order_manager, make_settings
from tests.test_review_20261215_phase1b import _reads, _run, _trade, real_exit_service
from tests.test_review_20261215_phase1d import ASK, BID, MARK, _run_sim, _Sim
from tests.test_review_20261215_phase1e import _failing_service, _FailingSim
from tests.test_spx_live_test import ENTRY_TIME, HELD, symbol_candidate


class _IntentStore:
    """broker_order_intents for one session; *slow_create* delays one INSERT's reply."""

    def __init__(self, sim, slow_create=None, fail_finalize=False):
        self.sim = sim
        self.rows: dict[int, dict] = {}
        self.slow_create = slow_create  # (at or after this time, delay in seconds)
        self.fail_finalize = fail_finalize

    async def create_intent(self, *, side, **_):
        intent_id = len(self.rows) + 1
        self.rows[intent_id] = {
            "id": intent_id, "side": side, "status": "SUBMITTING", "broker_order_id": None,
        }
        if self.slow_create and self.sim.t >= self.slow_create[0]:
            self.sim.t += self.slow_create[1]  # committed; the reply is just slow
        return intent_id

    async def mark_broker_order_id(self, intent_id, order_id):
        self.rows[intent_id].update(broker_order_id=order_id, status="SUBMITTED")

    async def update_broker_status(self, intent_id, status, payload=None):
        self.rows[intent_id]["status"] = status

    async def cancel_unsent_exit(self, intent_id):
        if self.fail_finalize:
            raise ConnectionError("db unavailable")
        self.rows[intent_id]["status"] = "CANCELED"

    async def mark_unknown(self, intent_id, error):
        self.rows[intent_id]["status"] = "UNKNOWN"

    async def append_execution_observation(self, *_):
        pass

    async def intents_for_day(self, *_):
        return list(self.rows.values())


def _deadline_om(sim, intents):
    om, _ = make_order_manager(make_settings(
        exit_pricing="mid_walk", price_ladder_steps=4, retry_interval_seconds=20,
        order_timeout_seconds=300,
    ))
    om.intent_queries = intents
    om.schwab.get_account_snapshot.return_value = HELD
    om.schwab.get_todays_orders.side_effect = sim.get_todays_orders
    om.schwab.place_order = AsyncMock(side_effect=sim.place_order)
    om.schwab.cancel_order = AsyncMock(side_effect=sim.cancel_order)
    om.schwab.get_order_status = AsyncMock(side_effect=sim.get_order_status)
    om.builder.build_butterfly_close.side_effect = sim.build_close
    om._fetch_live_spread = AsyncMock(return_value=LiveSpread(bid=BID, mark=MARK, ask=ASK))
    return om


class _ReadableAt299(_Sim):
    """Broker state becomes readable at 299 s, just inside the 300 s exit budget."""

    jumped = False

    async def get_todays_orders(self):
        if self.limits and not self.jumped:
            self.jumped = True
            self.t = 299.0
        return await super().get_todays_orders()


async def _exit(om, sim):
    with patch("butterfly_guy.execution.order_manager.asyncio.sleep", new=sim.sleep), \
         patch("butterfly_guy.execution.order_manager.monotonic", new=sim.monotonic), \
         patch("butterfly_guy.execution.order_manager.now_utc", new=sim.now):
        return await om.execute_exit(symbol_candidate(), 0.5, trade_id=500, entry_time=ENTRY_TIME)


# --- 01L: no order once the deadline passes, however slow the preparation ------------


@pytest.mark.asyncio
async def test_slow_intent_persistence_past_the_deadline_sends_nothing_and_leaves_no_intent():
    """Codex: readable at 299 s, the intent INSERT took 3 s, and 0.45 was sent at 302 s."""
    sim = _ReadableAt299(stale_reads=0)
    intents = _IntentStore(sim, slow_create=(299.0, 3.0))
    om = _deadline_om(sim, intents)

    with patch("butterfly_guy.execution.order_manager.orders_placed") as placed:
        assert await _exit(om, sim) is None
        placed.labels.return_value.inc.assert_called_once()

    assert sim.limits == [0.50]
    unsent = intents.rows[2]
    assert unsent["broker_order_id"] is None
    assert unsent["status"] == "CANCELED"  # final: never submitted, holds no index
    assert all(row["status"] in {"CANCELED", "FILLED"} for row in intents.rows.values())
    assert 500 not in om._exit_episodes


@pytest.mark.asyncio
async def test_unsent_intent_that_cannot_be_finalized_halts_for_reconciliation():
    sim = _ReadableAt299(stale_reads=0)
    intents = _IntentStore(sim, slow_create=(299.0, 3.0), fail_finalize=True)
    om = _deadline_om(sim, intents)

    with pytest.raises(IntentPersistenceError, match="not submitted"):
        await _exit(om, sim)

    assert sim.limits == [0.50]

    assert intents.rows[2]["status"] == "SUBMITTING"
    assert 500 not in om._exit_episodes


@pytest.mark.asyncio
async def test_quote_preparation_reaching_deadline_without_intents_skips_submission():
    sim = _ReadableAt299(stale_reads=0)
    om = _deadline_om(sim, None)

    async def slow_quote(*args, **kwargs):
        if sim.t == 299:
            sim.t += 1

    om._record_execution_quote = slow_quote
    assert await _exit(om, sim) is None
    assert sim.limits == [0.50]


# --- 01M: unknown broker state never hands the operator the exit --------------------


@pytest.mark.asyncio
async def test_unknown_broker_state_alert_keeps_the_exit_with_the_bot():
    """Codex: two failed reads sent "close the DB row by hand"; then the bot exited itself."""
    set_readiness(None)
    service = real_exit_service(
        [RuntimeError("API call failed after 3 retries: 503")] * 2 + [HELD] * 10,
        _reads([]),
    )
    polls = itertools.count()
    service.state_machine.evaluate.side_effect = lambda _state: (
        SimpleNamespace(reason="trailing_drawdown", urgency="NORMAL")
        if next(polls) >= 10 else None
    )
    telegram = await _run(service, polls=14)
    seen = [call.args[0] for call in telegram.await_args_list]

    assert len(seen) == 1
    assert "close the DB row by hand" not in seen[0]
    assert "still owns this exit" in seen[0]
    assert readiness_snapshot() == (True, None)
    assert service.schwab.place_order.await_count == 1  # the bot's own exit, after recovery
    assert service.trade_queries.close_trade.await_args.args[3] == "trailing_drawdown"
    set_readiness(None)


@pytest.mark.asyncio
async def test_unknown_broker_state_uses_its_own_readiness_reason():
    set_readiness(None)
    service = real_exit_service(RuntimeError("API call failed after 3 retries"), _reads([]))
    service.state_machine.evaluate.side_effect = lambda _state: None  # no exit signal

    await _run(service, polls=6)

    assert readiness_snapshot() == (False, "broker_state_unknown")
    set_readiness(None)


@pytest.mark.asyncio
async def test_restored_handoff_stays_with_operator_during_failed_reads():
    set_readiness(None)
    trade = _trade()
    trade.operator_exit = True
    service = real_exit_service(RuntimeError("broker unavailable"), _reads([]))
    telegram = await _run(service, polls=6, trade=trade)

    assert readiness_snapshot() == (False, "manual_close_unresolved")
    assert "operator owns this exit" in telegram.await_args.args[0]
    assert "close the DB row by hand" not in telegram.await_args.args[0]
    service.schwab.place_order.assert_not_awaited()
    set_readiness(None)


# --- 01N: outbound alerts carry no URL, account id or response body -----------------

LEAKY = (
    "API call failed with non-retryable HTTP 403: Client error '403 Forbidden' for url "
    "'https://api.schwabapi.com/trader/v1/accounts/MOCKHASH0123456789/orders?maxResults=50'"
    ' | response_body: {"accountNumber": "MOCK98765", "message": "mock private detail"}'
)
SECRETS = ("MOCKHASH0123456789", "MOCK98765", "mock private detail", "https://", "response_body")


def _assert_shareable(texts):
    assert texts
    for text in texts:
        assert not [s for s in SECRETS if s in text], text
        assert "HTTP 403" in text and "500" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError(LEAKY), BrokerStateUnknownError(LEAKY)])
async def test_periodic_check_alert_never_carries_raw_broker_errors(error):
    set_readiness(None)
    service = real_exit_service(error, _reads([]))
    service.state_machine.evaluate.side_effect = lambda _state: None
    service.error_notifier = AsyncMock()

    telegram = await _run(service, polls=6)

    assert "account" in telegram.await_args.args[0]
    _assert_shareable([c.args[0] for c in telegram.await_args_list])
    _assert_shareable([c.args[0] for c in service.error_notifier.notify_text.await_args_list])
    set_readiness(None)


@pytest.mark.asyncio
async def test_stalled_exit_alert_never_carries_raw_broker_errors():
    class _Leaky(_FailingSim):
        async def get_todays_orders(self):
            if self.pending_failures:
                self.pending_failures -= 1
                raise RuntimeError(LEAKY)
            return await _Sim.get_todays_orders(self)

    set_readiness(None)
    sim = _Leaky(failures=10**6, max_sleeps=400)
    service = _failing_service(sim)
    service.error_notifier = AsyncMock()

    telegram = await _run_sim(service, sim)

    stalls = [c.args[0] for c in telegram.await_args_list if "exit blocked" in c.args[0]]
    assert len(stalls) == 1
    assert "order history" in stalls[0]
    _assert_shareable(stalls)
    _assert_shareable([
        c.args[0] for c in service.error_notifier.notify_text.await_args_list
        if "exit blocked" in c.args[0]
    ])
    set_readiness(None)


def test_broker_error_summary_keeps_only_kind_and_status():
    from butterfly_guy.data.schwab_client import broker_error_summary

    assert broker_error_summary(RuntimeError(LEAKY)) == "RuntimeError, HTTP 403"
    assert broker_error_summary(RuntimeError(
        "API call failed after 3 retries: Server error '503 Service Unavailable' for url "
        "'https://api.schwabapi.com/trader/v1/accounts/MOCKHASH/orders'"
    )) == "RuntimeError, HTTP 503"
    assert broker_error_summary(ConnectionError("host=db.internal password=x")) == (
        "ConnectionError"
    )
    response = httpx.Response(429, request=httpx.Request("GET", "https://example.invalid"))
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    assert broker_error_summary(caught.value) == "HTTPStatusError, HTTP 429"
    assert broker_error_summary(RuntimeError("body HTTP 401")) == "RuntimeError"
    assert broker_error_summary(RuntimeError(
        "API call failed after 3 retries: HTTP 429 rate limited on get_orders_for_day"
    )) == "RuntimeError, HTTP 429"
