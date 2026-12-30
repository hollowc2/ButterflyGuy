"""Real PostgreSQL guards for durable broker-order execution state.

Every test runs against a fresh throwaway database on the disposable server named by
``CI_DATABASE_URL``. The concurrency tests hold a row lock on one connection and prove a
competing writer waits, rechecks the guarded UPDATE after the confirmed fill commits, and
cannot reopen or erase it.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import uuid
from typing import Any

import asyncpg
import pytest

from butterfly_guy.db.connection import DatabasePool
from butterfly_guy.db.migrations.run_migrations import run_migrations
from butterfly_guy.db.queries import IntentStatusUpdate, OrderIntentQueries
from butterfly_guy.scripts import spx_live_db
from tests.integration.test_spx_live_db import _settings

DAY = dt.date(2026, 12, 22)
FILL_PAYLOAD = {
    "status": "FILLED",
    "quantity": 1,
    "filledQuantity": 1,
    "remainingQuantity": 0,
}
WORKING_PAYLOAD = {
    "status": "WORKING",
    "quantity": 1,
    "filledQuantity": 0,
    "remainingQuantity": 1,
}
CANCELED_PAYLOAD = {
    "status": "CANCELED",
    "quantity": 1,
    "filledQuantity": 0,
    "remainingQuantity": 1,
}
CANCELED_EXECUTED_PAYLOAD = {
    "status": "CANCELED",
    "quantity": 1,
    "filledQuantity": 1,
    "remainingQuantity": 0,
}


@contextlib.asynccontextmanager
async def scratch_db():
    dsn = os.getenv("CI_DATABASE_URL")
    if not dsn:
        pytest.skip("CI_DATABASE_URL is only set by the disposable real-DB workflow")
    name = f"integrity_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(dsn)
    await admin.execute(f'CREATE DATABASE "{name}"')
    db = DatabasePool(spx_live_db.dsn_for(_settings(dsn), name), min_size=1, max_size=4)
    try:
        await db.initialize()
        await run_migrations(db)
        yield db
    finally:
        await db.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def _submitted_intent(
    queries: OrderIntentQueries,
    order_id: str = "ORD1",
    trade_date: dt.date = DAY,
) -> int:
    intent_id = await queries.create_intent(
        underlying="SPX",
        trade_date=trade_date,
        side="ENTRY",
        limit_price=3.75,
        quantity=1,
        order_spec={},
        candidate_snapshot={},
    )
    await queries.mark_broker_order_id(intent_id, order_id)
    return intent_id


async def _row(db: DatabasePool, intent_id: int) -> dict[str, Any]:
    row = await db.pool.fetchrow(
        "SELECT status, last_broker_status, raw_broker_payload, broker_order_id"
        " FROM broker_order_intents WHERE id = $1",
        intent_id,
    )
    return dict(row) if row is not None else {}


def _payload(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("raw_broker_payload")
    if isinstance(value, str):
        return json.loads(value)
    return dict(value or {})


async def _wait_for_competing_update(db: DatabasePool) -> None:
    for _ in range(200):
        waiting = await db.pool.fetchval(
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE datname = current_database()"
            " AND wait_event_type = 'Lock'"
            " AND query ILIKE '%UPDATE broker_order_intents%'"
        )
        if waiting:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("competing intent update never waited on the row lock")


async def _competing_write_while_fill_commits(
    db: DatabasePool,
    queries: OrderIntentQueries,
    intent_id: int,
    status: str,
    payload: dict[str, Any],
) -> IntentStatusUpdate:
    async with db.pool.acquire() as holder:
        tx = holder.transaction()
        await tx.start()
        competing: asyncio.Task[IntentStatusUpdate] | None = None
        try:
            await holder.execute(
                "UPDATE broker_order_intents"
                " SET status = 'FILLED', last_broker_status = 'FILLED',"
                " raw_broker_payload = $2::jsonb, updated_at = NOW()"
                " WHERE id = $1",
                intent_id,
                json.dumps(FILL_PAYLOAD),
            )
            competing = asyncio.create_task(
                queries.update_broker_status(intent_id, status, payload)
            )
            await _wait_for_competing_update(db)
            assert not competing.done()
            await tx.commit()
        except BaseException:
            if competing is not None and not competing.done():
                competing.cancel()
                await asyncio.gather(competing, return_exceptions=True)
            await tx.rollback()
            raise
    return await competing


@pytest.mark.asyncio
async def test_stale_working_write_cannot_overwrite_confirmed_fill():
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)

        result = await _competing_write_while_fill_commits(
            db, queries, intent_id, "WORKING", WORKING_PAYLOAD
        )

        assert result == IntentStatusUpdate(applied=False, status="FILLED")
        assert not result
        row = await _row(db, intent_id)
        assert row["status"] == "FILLED"
        assert row["last_broker_status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload"),
    [
        ("WORKING", WORKING_PAYLOAD),
        ("CANCELED", CANCELED_PAYLOAD),
        ("REJECTED", {"status": "REJECTED"}),
        ("EXPIRED", {"status": "EXPIRED"}),
    ],
)
async def test_competing_terminal_or_nonterminal_write_cannot_erase_confirmed_fill(
    status, payload
):
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)

        result = await _competing_write_while_fill_commits(
            db, queries, intent_id, status, payload
        )

        assert result == IntentStatusUpdate(applied=False, status="FILLED")
        row = await _row(db, intent_id)
        assert row["status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload"),
    [
        ("WORKING", WORKING_PAYLOAD),
        ("CANCELED", CANCELED_PAYLOAD),
        ("REJECTED", {"status": "REJECTED"}),
        ("EXPIRED", {"status": "EXPIRED"}),
    ],
)
async def test_concurrent_fill_and_conflicting_write_always_end_filled(status, payload):
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        for _ in range(10):
            intent_id = await _submitted_intent(queries)
            fill_result, other_result = await asyncio.gather(
                queries.update_broker_status(intent_id, "FILLED", FILL_PAYLOAD),
                queries.update_broker_status(intent_id, status, payload),
            )

            assert fill_result.applied
            assert fill_result.status == "FILLED"
            if other_result.applied:
                assert other_result.status == status
            else:
                assert other_result.status == "FILLED"
            row = await _row(db, intent_id)
            assert row["status"] == "FILLED"
            assert _payload(row) == FILL_PAYLOAD


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["FILLED", "CANCELED", "REJECTED", "EXPIRED"])
@pytest.mark.parametrize("stale_status", ["WORKING", "SUBMITTED", "CANCEL_REQUESTED"])
async def test_stale_nonterminal_write_cannot_reopen_a_terminal_intent(
    terminal, stale_status
):
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)
        terminal_payload = FILL_PAYLOAD if terminal == "FILLED" else {"status": terminal}
        applied = await queries.update_broker_status(intent_id, terminal, terminal_payload)
        assert applied == IntentStatusUpdate(applied=True, status=terminal)

        result = await queries.update_broker_status(
            intent_id, stale_status, WORKING_PAYLOAD
        )

        assert result == IntentStatusUpdate(applied=False, status=terminal)
        row = await _row(db, intent_id)
        assert row["status"] == terminal
        assert _payload(row) == terminal_payload


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["CANCELED", "REJECTED", "EXPIRED"])
async def test_conflicting_terminal_write_cannot_erase_a_confirmed_fill(conflict):
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)
        assert (await queries.update_broker_status(intent_id, "FILLED", FILL_PAYLOAD)).applied

        result = await queries.update_broker_status(intent_id, conflict, {"status": conflict})

        assert result == IntentStatusUpdate(applied=False, status="FILLED")
        row = await _row(db, intent_id)
        assert row["status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD


@pytest.mark.asyncio
async def test_filled_write_without_execution_evidence_cannot_erase_fill_payload():
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)
        assert (await queries.update_broker_status(intent_id, "FILLED", FILL_PAYLOAD)).applied

        result = await queries.update_broker_status(
            intent_id, "FILLED", {"status": "FILLED"}
        )

        assert result == IntentStatusUpdate(applied=False, status="FILLED")
        row = await _row(db, intent_id)
        assert row["status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior_status", ["WORKING", "CANCEL_REQUESTED", "CANCELED", "REJECTED", "EXPIRED"]
)
async def test_later_fill_confirms_a_previously_unknown_execution(prior_status):
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)
        prior_payload = {"status": prior_status, "filledQuantity": 0}
        assert (
            await queries.update_broker_status(intent_id, prior_status, prior_payload)
        ).applied

        result = await queries.update_broker_status(intent_id, "FILLED", FILL_PAYLOAD)

        assert result == IntentStatusUpdate(applied=True, status="FILLED")
        row = await _row(db, intent_id)
        assert row["status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD


@pytest.mark.asyncio
async def test_canceled_with_positive_executed_quantity_preserves_execution_evidence():
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)
        applied = await queries.update_broker_status(
            intent_id, "CANCELED", CANCELED_EXECUTED_PAYLOAD
        )
        assert applied == IntentStatusUpdate(applied=True, status="CANCELED")

        for stale_status, stale_payload in (
            ("WORKING", WORKING_PAYLOAD),
            ("REJECTED", {"status": "REJECTED"}),
            ("CANCELED", CANCELED_PAYLOAD),
        ):
            result = await queries.update_broker_status(
                intent_id, stale_status, stale_payload
            )
            assert result == IntentStatusUpdate(applied=False, status="CANCELED")
            row = await _row(db, intent_id)
            assert row["status"] == "CANCELED"
            assert _payload(row) == CANCELED_EXECUTED_PAYLOAD

        unknown = await queries.mark_unknown(intent_id, "late error")
        assert unknown == IntentStatusUpdate(applied=False, status="CANCELED")
        row = await _row(db, intent_id)
        assert row["status"] == "CANCELED"
        assert _payload(row) == CANCELED_EXECUTED_PAYLOAD


@pytest.mark.asyncio
async def test_canceled_can_record_later_unknown_execution_but_not_lose_it():
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)
        assert (
            await queries.update_broker_status(intent_id, "CANCELED", CANCELED_PAYLOAD)
        ).applied

        late = await queries.update_broker_status(
            intent_id, "CANCELED", CANCELED_EXECUTED_PAYLOAD
        )
        assert late == IntentStatusUpdate(applied=True, status="CANCELED")
        row = await _row(db, intent_id)
        assert _payload(row) == CANCELED_EXECUTED_PAYLOAD

        stale = await queries.update_broker_status(
            intent_id, "CANCELED", CANCELED_PAYLOAD
        )
        assert stale == IntentStatusUpdate(applied=False, status="CANCELED")
        row = await _row(db, intent_id)
        assert _payload(row) == CANCELED_EXECUTED_PAYLOAD


@pytest.mark.asyncio
async def test_mark_unknown_cannot_overwrite_terminal_or_execution_evidence():
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        filled_id = await _submitted_intent(queries, "ORD-FILL")
        await queries.update_broker_status(filled_id, "FILLED", FILL_PAYLOAD)

        result = await queries.mark_unknown(filled_id, "stale timeout")

        assert result == IntentStatusUpdate(applied=False, status="FILLED")
        row = await _row(db, filled_id)
        assert row["status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD

        partial_id = await _submitted_intent(queries, "ORD-PARTIAL")
        await queries.update_broker_status(partial_id, "PARTIALLY_FILLED", FILL_PAYLOAD)
        result = await queries.mark_unknown(partial_id, "stale timeout")
        assert result == IntentStatusUpdate(applied=False, status="PARTIALLY_FILLED")
        row = await _row(db, partial_id)
        assert row["status"] == "PARTIALLY_FILLED"
        assert _payload(row) == FILL_PAYLOAD

        working_id = await _submitted_intent(
            queries, "ORD-WORKING", trade_date=DAY + dt.timedelta(days=1)
        )
        await queries.update_broker_status(working_id, "WORKING", WORKING_PAYLOAD)
        result = await queries.mark_unknown(working_id, "timeout")
        assert result == IntentStatusUpdate(applied=True, status="UNKNOWN_ABORTED")
        row = await _row(db, working_id)
        assert row["status"] == "UNKNOWN_ABORTED"
        assert _payload(row) == {"error": "timeout"}


@pytest.mark.asyncio
async def test_mark_broker_order_id_never_reopens_or_downgrades_a_terminal_or_active_intent():
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        filled_id = await _submitted_intent(queries, "ORD-FILL")
        await queries.update_broker_status(filled_id, "FILLED", FILL_PAYLOAD)

        result = await queries.mark_broker_order_id(filled_id, "ORD-FILL")

        assert result.status == "FILLED"
        row = await _row(db, filled_id)
        assert row["status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD

        working_id = await _submitted_intent(queries, "ORD-WORK")
        await queries.update_broker_status(working_id, "WORKING", WORKING_PAYLOAD)
        await queries.mark_broker_order_id(working_id, "ORD-WORK")
        row = await _row(db, working_id)
        assert row["status"] == "WORKING"
        assert _payload(row) == WORKING_PAYLOAD


@pytest.mark.asyncio
async def test_execution_observation_append_preserves_confirmed_fill_state():
    async with scratch_db() as db:
        queries = OrderIntentQueries(db)
        intent_id = await _submitted_intent(queries)
        await queries.update_broker_status(intent_id, "FILLED", FILL_PAYLOAD)

        await queries.append_execution_observation(intent_id, {"phase": "fill_detected"})

        row = await _row(db, intent_id)
        assert row["status"] == "FILLED"
        assert _payload(row) == FILL_PAYLOAD
        phases = await db.pool.fetchval(
            "SELECT jsonb_path_query_array(candidate_snapshot,"
            " '$.execution_observations[*].phase') FROM broker_order_intents WHERE id = $1",
            intent_id,
        )
        assert json.loads(phases) == ["fill_detected"]


async def test_filled_identity_and_execution_details_are_immutable():
    from tests.test_adversarial_reconciliation_p5 import entry_payload

    async with scratch_db() as db:
        q = OrderIntentQueries(db)
        i = await _submitted_intent(q, "55")
        original = entry_payload()
        assert await q.update_broker_status(i, "FILLED", original)
        assert not await q.mark_broker_order_id(i, "56")
        assert not await q.update_broker_status(i, "FILLED", FILL_PAYLOAD)
        assert not await q.update_broker_status(i, "FILLED", entry_payload(upper_price=1.0))
        assert _payload(await _row(db, i)) == original


async def test_real_startup_relink_is_idempotent_and_refuses_competing_link():
    from butterfly_guy.db.queries import TradeQueries
    from butterfly_guy.scripts.run_live import _assert_broker_state_matches_db
    from tests import test_adversarial_reconciliation_p5 as fixtures

    async with scratch_db() as db:
        q, trades = OrderIntentQueries(db), TradeQueries(db)
        i = await q.create_intent(
            underlying="SPX", trade_date=fixtures.TODAY, side="ENTRY", limit_price=1,
            quantity=1, order_spec={}, candidate_snapshot=fixtures.candidate_snapshot(),
        )
        await q.mark_broker_order_id(i, "55")
        await q.update_broker_status(i, "FILLED", fixtures.entry_payload())
        prior = await trades.insert_trade(fixtures.open_trade())
        await trades.close_trade(prior, 1., fixtures.FILL_TIME_UTC, "prior", .59, 1.)
        tid = await trades.insert_trade(fixtures.open_trade())
        broker = fixtures.schwab_double(fixtures.butterfly_snapshot(), [fixtures.entry_payload()])
        for _ in range(2):
            await _assert_broker_state_matches_db(
                broker, "SPX", await trades.get_open_trades("SPX"), q, trades, fixtures.TODAY,
            )
        assert len(await trades.get_open_trades("SPX")) == 1
        await q.link_trade(i, tid)
        with pytest.raises(RuntimeError):
            await q.link_trade(i, prior)
        assert (await q.intents_for_day("SPX", fixtures.TODAY))[0]["trade_id"] == tid


async def test_two_concurrent_entry_links_cannot_claim_one_trade():
    from butterfly_guy.db.queries import TradeQueries
    from tests.test_adversarial_reconciliation_p5 import open_trade

    async with scratch_db() as db:
        q = OrderIntentQueries(db)
        ids = []
        for order_id in ("55", "56"):
            intent = await _submitted_intent(q, order_id)
            assert await q.update_broker_status(intent, "FILLED", FILL_PAYLOAD)
            ids.append(intent)
        trade = await TradeQueries(db).insert_trade(open_trade(trade_date=DAY))
        outcomes = await asyncio.gather(
            *(q.link_trade(i, trade) for i in ids), return_exceptions=True,
        )
        assert outcomes.count(None) == 1
        assert sum(isinstance(result, RuntimeError) for result in outcomes) == 1
        rows = await q.intents_for_day("SPX", DAY)
        assert sum(row["trade_id"] == trade for row in rows) == 1


async def test_a_later_fill_must_preserve_canceled_executions():
    from tests.test_adversarial_reconciliation_p5 import entry_payload

    async with scratch_db() as db:
        q = OrderIntentQueries(db)
        intent = await _submitted_intent(q, "55")
        prior = entry_payload(status="CANCELED")
        assert await q.update_broker_status(intent, "CANCELED", prior)
        for bad in (entry_payload(order_id="56"), entry_payload(upper_price=.74), FILL_PAYLOAD):
            assert not await q.update_broker_status(intent, "FILLED", bad)
            assert _payload(await _row(db, intent)) == prior
        assert await q.update_broker_status(intent, "FILLED", entry_payload())


@pytest.mark.asyncio
async def test_fill_activity_without_legs_is_preserved_in_sql():
    """Positive FILL activity without executionLegs cannot be erased by empty CANCELED."""
    from tests.test_adversarial_reconciliation_p5 import entry_payload

    async with scratch_db() as db:
        q = OrderIntentQueries(db)
        intent = await _submitted_intent(q, "55")
        fill_activity = {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderActivityCollection": [
                {
                    "activityType": "EXECUTION",
                    "executionType": "FILL",
                    "quantity": 1,
                    "orderRemainingQuantity": 0,
                }
            ],
        }
        empty_canceled = {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderActivityCollection": [],
        }
        assert await q.update_broker_status(intent, "CANCELED", fill_activity)
        assert not await q.update_broker_status(intent, "CANCELED", empty_canceled)
        assert _payload(await _row(db, intent)) == fill_activity
        assert not await q.update_broker_status(intent, "CANCELED", {"status": "CANCELED"})
        assert not await q.mark_unknown(intent, "timeout")
        assert _payload(await _row(db, intent)) == fill_activity
        # A FILLED payload missing prior activity fields must be refused.
        stripped_fill = entry_payload(order_id="55")
        assert not await q.update_broker_status(intent, "FILLED", stripped_fill)
        assert _payload(await _row(db, intent)) == fill_activity
        # Enrichment to confirmed FILLED with legs preserving activity fields is allowed.
        full_fill = entry_payload(order_id="55")
        full_fill["orderActivityCollection"][0].update(
            activityType="EXECUTION",
            executionType="FILL",
            quantity=1,
            orderRemainingQuantity=0,
        )
        assert await q.update_broker_status(intent, "FILLED", full_fill)
        assert (await _row(db, intent))["status"] == "FILLED"


@pytest.mark.asyncio
async def test_cancellation_activity_without_legs_allows_empty_canceled_overwrite():
    """A CANCELED activity is not execution evidence and may be updated by empty CANCELED."""
    async with scratch_db() as db:
        q = OrderIntentQueries(db)
        intent = await _submitted_intent(q, "55")
        cancel_activity = {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderActivityCollection": [
                {
                    "activityType": "EXECUTION",
                    "executionType": "CANCELED",
                    "quantity": 1,
                    "orderRemainingQuantity": 0,
                }
            ],
        }
        empty_canceled = {**cancel_activity, "orderActivityCollection": []}
        assert await q.update_broker_status(intent, "CANCELED", cancel_activity)
        assert await q.update_broker_status(intent, "CANCELED", empty_canceled)
        assert _payload(await _row(db, intent)) == empty_canceled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_payload",
    [
        {"orderId": "55", "status": "CANCELED", "filledQuantity": "bad"},
        {"orderId": "55", "status": "CANCELED", "filledQuantity": True},
        {"orderId": "55", "status": "CANCELED", "filledQuantity": -1},
        {"orderId": "55", "status": "CANCELED", "orderActivityCollection": "bad"},
        {"orderId": "55", "status": "CANCELED", "orderActivityCollection": ["bad"]},
        {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "orderActivityCollection": [
                {"activityType": "CANCEL", "executionType": "FILL", "quantity": 1}
            ],
        },
        {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "orderActivityCollection": [
                {"activityType": "CANCEL", "executionType": 123}
            ],
        },
        {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "orderActivityCollection": [
                {"activityType": 123, "executionType": "CANCELED"}
            ],
        },
        {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "orderActivityCollection": [{"quantity": 1}],
        },
        {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "orderActivityCollection": [{"quantity": "bad"}],
        },
    ],
)
async def test_malformed_execution_payload_is_preserved_in_sql(bad_payload):
    """Malformed filledQuantity or orderActivityCollection refuses overwrite cleanly."""
    async with scratch_db() as db:
        q = OrderIntentQueries(db)
        intent = await _submitted_intent(q, "55")
        empty_canceled = {
            "orderId": "55",
            "status": "CANCELED",
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderActivityCollection": [],
        }
        assert await q.update_broker_status(intent, "CANCELED", bad_payload)
        res = await q.update_broker_status(intent, "CANCELED", empty_canceled)
        assert not res.applied
        assert _payload(await _row(db, intent)) == bad_payload


@pytest.mark.asyncio
async def test_row_lock_admission_race_latches_unsafe_before_commit(monkeypatch):
    """Real PG row lock: reconciler latches gate unsafe while its UPDATE waits on lock."""
    from butterfly_guy.db.queries import TradeQueries
    from butterfly_guy.execution.order_manager import ActiveEntry
    from butterfly_guy.scripts import run_live as rl
    from tests import test_adversarial_reconciliation_p5 as fixtures

    monkeypatch.setattr(rl, "session_date", lambda: fixtures.TODAY)
    async with scratch_db() as db:
        q, trades = OrderIntentQueries(db), TradeQueries(db)
        intent = await q.create_intent(
            underlying="SPX",
            trade_date=fixtures.TODAY,
            side="ENTRY",
            limit_price=1.0,
            quantity=1,
            order_spec={},
            candidate_snapshot=fixtures.candidate_snapshot(),
        )
        await q.mark_broker_order_id(intent, "55")
        empty_canceled = {
            **fixtures.entry_payload(order_id="55"),
            "status": "CANCELED",
            "filledQuantity": 0,
            "remainingQuantity": 1,
            "orderActivityCollection": [],
        }
        assert await q.update_broker_status(intent, "CANCELED", empty_canceled)

        gate = rl.BrokerStateGate()
        entry = ActiveEntry()
        broker = fixtures.schwab_double(
            fixtures.flat_snapshot(), [fixtures.entry_payload(order_id="55")]
        )
        async with db.pool.acquire() as holder:
            tx = holder.transaction()
            await tx.start()
            await holder.execute(
                "SELECT status FROM broker_order_intents WHERE id = $1 FOR UPDATE", intent
            )
            rec = asyncio.create_task(
                rl.broker_reconciler_loop(
                    broker, "SPX", trades, q, gate, active_entry=entry,
                )
            )
            try:
                await _wait_for_competing_update(db)
                assert gate.unsafe is True
                assert entry.admission_epoch > 0
            finally:
                await tx.commit()
                await asyncio.sleep(0.05)
                rec.cancel()
                await asyncio.gather(rec, return_exceptions=True)
