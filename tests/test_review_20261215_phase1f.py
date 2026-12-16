"""Independent review 2026-12-15, Phase 1F: Codex's review of Phase 1E (01L, 01M, 01N).

docs/reviews/2026-12-15-remediation-tracker.md records each verdict and reproduction.
"""

from unittest.mock import AsyncMock, patch

import pytest

from butterfly_guy.execution.order_manager import IntentPersistenceError, LiveSpread
from tests.test_order_manager import make_order_manager, make_settings
from tests.test_review_20261215_phase1d import ASK, BID, MARK, _Sim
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
