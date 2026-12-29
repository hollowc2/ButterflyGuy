"""Database query helpers for all tables."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any

from butterfly_guy.db.connection import DatabasePool


class ChainQueries:
    """Queries for option_chain_snapshots table."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def bulk_insert_snapshot(self, rows: list[dict[str, Any]]) -> int:
        """Bulk insert option chain snapshot rows using COPY."""
        if not rows:
            return 0

        columns = [
            "snapshot_time", "underlying", "expiration", "strike", "option_type",
            "bid", "ask", "mark", "last", "volume", "open_interest",
            "iv", "delta", "gamma", "theta", "vega", "symbol", "spot_price",
            "bid_size", "ask_size", "rho", "intrinsic_value", "time_value",
            "in_the_money", "days_to_expiration", "multiplier", "theoretical_value",
        ]
        if any("quote_event_ts" in row for row in rows):
            columns += ["quote_event_ts", "quote_age_s"]

        records = [
            tuple(row.get(col) for col in columns) for row in rows
        ]

        async with self.db.pool.acquire() as conn:
            await conn.copy_records_to_table(
                "option_chain_snapshots",
                records=records,
                columns=columns,
            )
        return len(records)

    async def insert_snapshot_meta(self, meta: dict[str, Any]) -> None:
        """Write one chain_snapshot_meta row (timing metadata of a collected snapshot)."""
        meta = {**meta, "omitted": json.dumps(meta.get("omitted") or [])}
        columns = list(meta)
        placeholders = ", ".join(
            f"${i}::jsonb" if c == "omitted" else f"${i}"
            for i, c in enumerate(columns, 1)
        )
        await self.db.pool.execute(
            f"INSERT INTO chain_snapshot_meta ({', '.join(columns)}) VALUES ({placeholders}) "
            "ON CONFLICT (snapshot_time, underlying, expiration) DO NOTHING",
            *meta.values(),
        )

    async def get_latest_chain(
        self, underlying: str, expiration: dt.date
    ) -> list[dict]:
        rows = await self.db.pool.fetch(
            """
            SELECT * FROM option_chain_snapshots
            WHERE underlying = $1 AND expiration = $2
              AND snapshot_time = (
                SELECT MAX(snapshot_time) FROM option_chain_snapshots
                WHERE underlying = $1 AND expiration = $2
              )
            ORDER BY strike, option_type
            """,
            underlying, expiration,
        )
        return [dict(r) for r in rows]

    async def get_chain_at_time(
        self, underlying: str, expiration: dt.date, at: dt.datetime
    ) -> list[dict]:
        rows = await self.db.pool.fetch(
            """
            SELECT * FROM option_chain_snapshots
            WHERE underlying = $1 AND expiration = $2
              AND snapshot_time <= $3
            ORDER BY snapshot_time DESC, strike, option_type
            LIMIT 2000
            """,
            underlying, expiration, at,
        )
        return [dict(r) for r in rows]

    async def get_nearest_snapshot_chain(
        self,
        underlying: str,
        expiration: dt.date,
        at: dt.datetime,
        max_lag_seconds: int = 120,
    ) -> dict[str, Any] | None:
        """Return the nearest full chain snapshot at or before *at* within *max_lag_seconds*."""
        if at.tzinfo is None:
            at = at.replace(tzinfo=dt.timezone.utc)
        window_start = at - dt.timedelta(seconds=max_lag_seconds)

        snap_ts = await self.db.pool.fetchval(
            """
            SELECT snapshot_time
            FROM option_chain_snapshots
            WHERE underlying = $1
              AND expiration = $2
              AND snapshot_time <= $3
              AND snapshot_time >= $4
            ORDER BY snapshot_time DESC
            LIMIT 1
            """,
            underlying,
            expiration,
            at,
            window_start,
        )
        if snap_ts is None:
            return None

        rows = await self.db.pool.fetch(
            """
            SELECT strike, option_type, bid, ask, mark, last, volume,
                   open_interest, iv, delta, gamma, theta, vega,
                   symbol, spot_price, bid_size, ask_size, rho,
                   intrinsic_value, time_value, in_the_money,
                   days_to_expiration, multiplier, theoretical_value
            FROM option_chain_snapshots
            WHERE underlying = $1
              AND expiration = $2
              AND snapshot_time = $3
            ORDER BY strike, option_type
            """,
            underlying,
            expiration,
            snap_ts,
        )
        if not rows:
            return None

        spot_price = next(
            (float(row["spot_price"]) for row in rows if row["spot_price"] is not None),
            None,
        )
        lag_seconds = (at - snap_ts).total_seconds()
        return {
            "snapshot_time": snap_ts,
            "lag_seconds": lag_seconds,
            "spot_price": spot_price,
            "rows": [dict(row) for row in rows],
        }

    async def get_latest_snapshot_time(
        self, underlying: str, expiration: dt.date
    ) -> dt.datetime | None:
        return await self.db.pool.fetchval(
            """
            SELECT MAX(snapshot_time)
            FROM option_chain_snapshots
            WHERE underlying = $1 AND expiration = $2
            """,
            underlying,
            expiration,
        )


class MonitoringLegQueries:
    """Queries for high-frequency live monitor quotes of open-position legs."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def insert_quotes(
        self,
        *,
        ts: dt.datetime,
        trade_id: int,
        underlying: str,
        expiration: dt.date,
        quotes: list[dict[str, Any]],
        spot_price: float | None,
        fly_mark: float,
        peak_value: float,
        drawdown_pct: float,
    ) -> int:
        if not quotes:
            return 0

        columns = [
            "ts", "trade_id", "underlying", "expiration", "strike", "option_type",
            "bid", "ask", "mark", "symbol", "spot_price", "fly_mark",
            "peak_value", "drawdown_pct",
        ]
        records = [
            (
                ts,
                trade_id,
                underlying,
                expiration,
                quote["strike"],
                quote["option_type"],
                quote.get("bid"),
                quote.get("ask"),
                quote.get("mark"),
                quote.get("symbol"),
                spot_price,
                fly_mark,
                peak_value,
                drawdown_pct,
            )
            for quote in quotes
        ]

        async with self.db.pool.acquire() as conn:
            await conn.copy_records_to_table(
                "monitoring_leg_quotes",
                records=records,
                columns=columns,
            )
        return len(records)

    async def insert_post_exit_quotes(
        self,
        *,
        ts: dt.datetime,
        trade_id: int,
        underlying: str,
        expiration: dt.date,
        quotes: list[dict[str, Any]],
        spot_price: float | None,
        fly_mark: float | None,
    ) -> int:
        """Legs of an already-closed fly, polled until the close for exit research."""
        if not quotes:
            return 0
        columns = [
            "ts", "trade_id", "underlying", "expiration", "strike", "option_type",
            "bid", "ask", "mark", "symbol", "spot_price", "fly_mark",
        ]
        records = [
            (ts, trade_id, underlying, expiration, quote["strike"], quote["option_type"],
             quote.get("bid"), quote.get("ask"), quote.get("mark"), quote.get("symbol"),
             spot_price, fly_mark)
            for quote in quotes
        ]
        async with self.db.pool.acquire() as conn:
            await conn.copy_records_to_table(
                "post_exit_leg_quotes", records=records, columns=columns,
            )
        return len(records)


class SpotQueries:
    """Queries for spot_prices table."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def insert(
        self,
        underlying: str,
        price: float,
        ts: dt.datetime | None = None,
        *,
        event_ts: dt.datetime | None = None,
        age_s: float | None = None,
    ) -> None:
        ts = ts or dt.datetime.now(dt.timezone.utc)
        if event_ts is None and age_s is None:
            await self.db.pool.execute(
                "INSERT INTO spot_prices (ts, underlying, price) VALUES ($1, $2, $3)",
                ts, underlying, price,
            )
            return
        await self.db.pool.execute(
            "INSERT INTO spot_prices (ts, underlying, price, event_ts, age_s) "
            "VALUES ($1, $2, $3, $4, $5)",
            ts, underlying, price, event_ts, age_s,
        )

    async def get_latest(self, underlying: str) -> float | None:
        return await self.db.pool.fetchval(
            "SELECT price FROM spot_prices WHERE underlying = $1 ORDER BY ts DESC LIMIT 1",
            underlying,
        )


def entry_lock_key(underlying: str, trade_date: dt.date) -> str:
    """The session advisory lock a live entry holds from its risk check to its saved fill."""
    return f"butterfly_entry:{underlying}:{trade_date.isoformat()}"


class TradeQueries:
    """Queries for trades table."""

    def __init__(self, db: DatabasePool, instance_role: str | None = None) -> None:
        self.db = db
        self.instance_role = instance_role

    async def insert_trade(self, trade: dict[str, Any]) -> int:
        return await self.db.pool.fetchval(
            """
            INSERT INTO butterfly_trades (
                underlying, trade_date, direction, wing_width, center_strike,
                lower_strike, upper_strike, entry_price, entry_time,
                lower_symbol, center_symbol, upper_symbol, quantity, status, metadata
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
            RETURNING id
            """,
            trade["underlying"],
            trade["trade_date"], trade["direction"], trade["wing_width"],
            trade["center_strike"], trade["lower_strike"], trade["upper_strike"],
            trade["entry_price"], trade["entry_time"],
            trade.get("lower_symbol"), trade.get("center_symbol"),
            trade.get("upper_symbol"), trade.get("quantity", 1),
            "OPEN", json.dumps(trade.get("metadata", {})),
        )

    async def close_trade(
        self, trade_id: int, exit_price: float, exit_time: dt.datetime,
        exit_reason: str, pnl: float, peak_value: float,
        metadata: dict[str, Any] | None = None,
        *, pnl_dollars: float | None = None, max_daily_loss: float | None = None,
    ) -> bool:
        """Close an OPEN trade; with *pnl_dollars*, add it to the day's risk P&L too.

        The P&L rides in the same statement as the guarded close, so it is recorded
        exactly when the close commits: once, even if the reply is lost and retried. The
        halt flags follow RiskEngine.record_pnl: set at -max_daily_loss, never cleared.
        """
        params = (
            trade_id, exit_price, exit_time, exit_reason, pnl, peak_value,
            json.dumps({
                **(metadata or {}),
                # Enqueue with the guarded close, before any best-effort work.
                "exit_notification_status": "pending",
                "exit_notification_role": self.instance_role,
            }),
        )
        close = """
            UPDATE butterfly_trades SET
                exit_price = $2, exit_time = $3, exit_reason = $4,
                pnl = $5, peak_value = $6,
                metadata = metadata || COALESCE($7::jsonb, '{}'::jsonb),
                status = 'CLOSED'
            WHERE id = $1 AND status = 'OPEN'
        """
        if pnl_dollars is None:
            return await self.db.pool.execute(close, *params) == "UPDATE 1"
        if max_daily_loss is None:
            raise ValueError("recording exit P&L needs the daily loss limit")
        return bool(await self.db.pool.fetchval(
            f"""
            WITH closed AS ({close} RETURNING trade_date, underlying
            ), risk AS (
                INSERT INTO daily_risk_state
                    (trade_date, underlying, realized_pnl, halted, max_loss_hit)
                SELECT trade_date, underlying, $8::numeric,
                    $8::numeric <= -$9::numeric, $8::numeric <= -$9::numeric
                FROM closed
                ON CONFLICT (trade_date, underlying) DO UPDATE SET
                    realized_pnl = daily_risk_state.realized_pnl + EXCLUDED.realized_pnl,
                    halted = daily_risk_state.halted OR
                        daily_risk_state.realized_pnl + EXCLUDED.realized_pnl <= -$9::numeric,
                    max_loss_hit = daily_risk_state.max_loss_hit OR
                        daily_risk_state.realized_pnl + EXCLUDED.realized_pnl <= -$9::numeric
                RETURNING 1
            )
            SELECT EXISTS (SELECT 1 FROM risk)
            """,
            *params, pnl_dollars, max_daily_loss,
        ))

    async def get_official_settlement_close(
        self, underlying: str, trade_date: dt.date,
    ) -> float | None:
        """Return only the stored official close for the expired trade's date."""
        value = await self.db.pool.fetchval(
            "SELECT close FROM daily_bars WHERE underlying = $1 AND date = $2",
            underlying, trade_date,
        )
        return float(value) if value is not None else None

    async def get_provisional_settlements(self, underlying: str) -> list[dict[str, Any]]:
        """CLOSED cash settlements booked at the close before Schwab posted them."""
        rows = await self.db.pool.fetch(
            """
            SELECT * FROM butterfly_trades
            WHERE underlying = $1 AND status = 'CLOSED'
              AND metadata->>'settlement_provisional' = 'true'
            ORDER BY trade_date
            """,
            underlying,
        )
        return [dict(r) for r in rows]

    async def finalize_provisional_settlement(
        self, trade_id: int, exit_price: float, pnl: float, metadata: dict[str, Any],
        *, max_daily_loss: float,
    ) -> bool:
        # One statement: the guarded trade correction and the day's risk delta commit or
        # roll back together, and only one true-up can win the guard. The halt flags
        # follow RiskEngine.record_pnl: set at -max_daily_loss, never cleared.
        return bool(await self.db.pool.fetchval(
            """
            WITH corrected AS (
                UPDATE butterfly_trades SET
                    exit_price = $2, pnl = $3, metadata = metadata || $4::jsonb
                WHERE id = $1 AND status = 'CLOSED'
                  AND metadata->>'settlement_provisional' = 'true'
                RETURNING trade_date, underlying,
                    ($4::jsonb->>'net_pnl_dollars')::numeric
                    - ($4::jsonb->>'provisional_net_pnl_dollars')::numeric AS delta
            ), risk AS (
                INSERT INTO daily_risk_state
                    (trade_date, underlying, realized_pnl, halted, max_loss_hit)
                SELECT trade_date, underlying, delta, delta <= -$5::numeric, delta <= -$5::numeric
                FROM corrected
                ON CONFLICT (trade_date, underlying) DO UPDATE SET
                    realized_pnl = daily_risk_state.realized_pnl + EXCLUDED.realized_pnl,
                    halted = daily_risk_state.halted OR
                        daily_risk_state.realized_pnl + EXCLUDED.realized_pnl <= -$5::numeric,
                    max_loss_hit = daily_risk_state.max_loss_hit OR
                        daily_risk_state.realized_pnl + EXCLUDED.realized_pnl <= -$5::numeric
                RETURNING 1
            )
            SELECT EXISTS (SELECT 1 FROM risk)
            """,
            trade_id, exit_price, pnl, json.dumps(metadata), max_daily_loss,
        ))

    async def update_peak_value(self, trade_id: int, peak_value: float) -> None:
        await self.db.pool.execute(
            """
            UPDATE butterfly_trades SET peak_value = $2
            WHERE id = $1 AND (peak_value IS NULL OR peak_value < $2)
            """,
            trade_id, peak_value,
        )

    async def merge_metadata(self, trade_id: int, metadata: dict[str, Any]) -> None:
        await self.db.pool.execute(
            """
            UPDATE butterfly_trades
            SET metadata = metadata || $2::jsonb
            WHERE id = $1
            """,
            trade_id,
            json.dumps(metadata),
        )

    async def append_metadata_item(self, trade_id: int, key: str, item: dict[str, Any]) -> None:
        """Append to a metadata list, keeping earlier items (e.g. from before a restart)."""
        await self.db.pool.execute(
            """
            UPDATE butterfly_trades
            SET metadata = jsonb_set(
                COALESCE(metadata, '{}'::jsonb), ARRAY[$2::text],
                CASE WHEN jsonb_typeof(metadata->$2::text) = 'array'
                     THEN metadata->$2::text ELSE '[]'::jsonb END
                || jsonb_build_array($3::jsonb)
            )
            WHERE id = $1
            """,
            trade_id,
            key,
            json.dumps(item),
        )

    async def get_open_trades(self, underlying: str) -> list[dict]:
        rows = await self.db.pool.fetch(
            """
            SELECT * FROM butterfly_trades
            WHERE status = 'OPEN' AND underlying = $1
            ORDER BY entry_time
            """,
            underlying,
        )
        return [dict(r) for r in rows]

    async def get_trades_for_date(self, trade_date: dt.date, underlying: str) -> list[dict]:
        rows = await self.db.pool.fetch(
            """
            SELECT * FROM butterfly_trades
            WHERE trade_date = $1 AND underlying = $2
            ORDER BY entry_time
            """,
            trade_date, underlying,
        )
        return [dict(r) for r in rows]

    async def get_trades_pending_eod_chart(
        self, trade_date: dt.date, underlying: str
    ) -> list[dict]:
        rows = await self.db.pool.fetch(
            """
            SELECT * FROM butterfly_trades
            WHERE trade_date = $1
              AND underlying = $2
              AND status = 'CLOSED'
              AND COALESCE(metadata->>'eod_chart_sent', 'false') != 'true'
            ORDER BY entry_time
            """,
            trade_date, underlying,
        )
        return [dict(r) for r in rows]

    async def mark_eod_chart_sent(self, trade_id: int) -> None:
        await self.db.pool.execute(
            """
            UPDATE butterfly_trades
            SET metadata = metadata || '{"eod_chart_sent": true}'::jsonb
            WHERE id = $1
            """,
            trade_id,
        )


@dataclass(frozen=True)
class IntentStatusUpdate:
    """Outcome of a guarded durable-intent status write.

    ``applied`` is false when the row was missing or a stale/conflicting write was
    refused; ``status`` is then the status still persisted in the row, if any.
    """

    applied: bool
    status: str | None

    def __bool__(self) -> bool:
        return self.applied


_SQL_PAYLOAD_HAS_EXECUTION = (
    "("
    "jsonb_path_exists("
    "raw_broker_payload, '$.**.status ? (@ == \"FILLED\")', '{}'::jsonb, true"
    ") OR jsonb_path_exists("
    "raw_broker_payload,"
    " 'strict $.**.filledQuantity ? (@.type() != \"number\" || @ != 0)',"
    " '{}'::jsonb, true"
    ") OR jsonb_path_exists("
    "raw_broker_payload,"
    " 'strict $.**.orderActivityCollection ? (@.type() != \"array\" && @.type() != \"null\")',"
    " '{}'::jsonb, true"
    ") OR jsonb_path_exists("
    "raw_broker_payload,"
    " 'strict $.**.orderActivityCollection[*] ? (@.type() != \"object\")',"
    " '{}'::jsonb, true"
    ") OR jsonb_path_exists("
    "raw_broker_payload,"
    " 'strict $.**.orderActivityCollection[*] ? ("
    "@.type() == \"object\" "
    "&& !("
    "("
    "exists(@.activityType ? (@.type() == \"string\" && @ == \"CANCEL\")) "
    "&& !exists(@.executionType ? (@.type() != \"string\" || "
    "(@ != \"\" && @ != \"CANCEL\" && @ != \"CANCELED\")))"
    ") || ("
    "exists(@.executionType ? (@.type() == \"string\" && "
    "(@ == \"CANCELED\" || @ == \"CANCEL\"))) "
    "&& !exists(@.activityType ? (@.type() != \"string\" || "
    "(@ != \"\" && @ != \"EXECUTION\" && @ != \"CANCEL\")))"
    ")"
    ") && ("
    "exists(@.executionLegs[*]) "
    "|| exists(@.executionLegs ? (@.type() != \"array\" && @.type() != \"null\")) "
    "|| exists(@.activityType ? (@.type() != \"string\" || @ == \"EXECUTION\")) "
    "|| exists(@.executionType ? (@.type() != \"string\" || @ != \"\")) "
    "|| exists(@.quantity ? (@.type() != \"number\" || @ != 0))"
    "))',"
    " '{}'::jsonb, true"
    ")"
    ")"
)


class OrderIntentQueries:
    """Queries for durable broker order intents.

    Terminal intent statuses (and REPLACED) are sealed against stale nonterminal
    downgrades and conflicting non-fill terminal writes; only FILLED can correct a
    previously terminal intent. A write whose payload would erase confirmed execution
    evidence (positive filledQuantity or a filled child order) is also refused.
    """

    TERMINAL_STATUSES = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def create_intent(
        self,
        *,
        underlying: str,
        trade_date: dt.date,
        side: str,
        limit_price: float | None,
        quantity: int,
        order_spec: dict[str, Any],
        candidate_snapshot: dict[str, Any],
        trade_id: int | None = None,
        status: str = "SUBMITTING",
    ) -> int:
        return await self.db.pool.fetchval(
            """
            INSERT INTO broker_order_intents (
                underlying, trade_date, trade_id, side, status,
                limit_price, quantity, order_spec, candidate_snapshot
            )
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb)
            RETURNING id
            """,
            underlying,
            trade_date,
            trade_id,
            side,
            status,
            limit_price,
            quantity,
            json.dumps(order_spec),
            json.dumps(candidate_snapshot),
        )

    async def append_execution_observation(
        self, intent_id: int, observation: dict[str, Any]
    ) -> None:
        """Append audit evidence without replacing broker status or fill payload."""
        result = await self.db.pool.execute(
            """
            UPDATE broker_order_intents
            SET candidate_snapshot = jsonb_set(
                candidate_snapshot, '{execution_observations}',
                COALESCE(candidate_snapshot->'execution_observations', '[]'::jsonb)
                    || $2::jsonb
            ), updated_at = NOW()
            WHERE id = $1
            """,
            intent_id, json.dumps([observation]),
        )
        if result != "UPDATE 1":
            raise RuntimeError("execution observation has no durable order intent")

    async def cancel_unsent_exit(self, intent_id: int) -> None:
        """Release an expired local intent without claiming a broker cancellation."""
        await self._cancel_unsent(intent_id, "EXIT")

    async def cancel_unsent_entry(self, intent_id: int) -> None:
        await self._cancel_unsent(intent_id, "ENTRY")

    async def _cancel_unsent(self, intent_id: int, side: str) -> None:
        result = await self.db.pool.execute(
            """
            UPDATE broker_order_intents
            SET status = 'CANCELED', updated_at = NOW(),
                candidate_snapshot = candidate_snapshot ||
                    '{"cancel_reason":"deadline_before_submit"}'::jsonb
            WHERE id = $1 AND side = $2 AND status = 'SUBMITTING'
              AND broker_order_id IS NULL
            """,
            intent_id, side,
        )
        if result != "UPDATE 1":
            raise RuntimeError(f"cannot confirm cancellation of unsent {side.lower()} intent")

    async def _status_write_result(
        self, intent_id: int, updated_status: str | None
    ) -> IntentStatusUpdate:
        if updated_status is not None:
            return IntentStatusUpdate(applied=True, status=str(updated_status))
        current = await self.db.pool.fetchval(
            "SELECT status FROM broker_order_intents WHERE id = $1", intent_id
        )
        return IntentStatusUpdate(applied=False, status=current)

    async def mark_broker_order_id(
        self, intent_id: int, broker_order_id: str
    ) -> IntentStatusUpdate:
        """Record the broker id without downgrading or reopening an existing status."""
        status = await self.db.pool.fetchval(
            """
            UPDATE broker_order_intents
            SET broker_order_id = btrim($2),
                status = CASE
                    WHEN status = 'SUBMITTING' THEN 'SUBMITTED'
                    ELSE status
                END,
                updated_at = NOW()
            WHERE id = $1 AND btrim($2) <> ''
              AND (broker_order_id IS NULL OR btrim(broker_order_id) = btrim($2))
            RETURNING status
            """,
            intent_id,
            broker_order_id,
        )
        return await self._status_write_result(intent_id, status)

    async def update_broker_status(
        self,
        intent_id: int,
        broker_status: str,
        payload: dict[str, Any] | None = None,
    ) -> IntentStatusUpdate:
        """Atomically apply a broker status unless it reopens or erases a final intent.

        Refused writes return ``applied=False`` with the durable status unchanged;
        they do not raise, preserving existing non-database error semantics.
        """
        status = await self.db.pool.fetchval(
            f"""
            UPDATE broker_order_intents
            SET status = $2,
                last_broker_status = $2,
                raw_broker_payload = COALESCE($3::jsonb, raw_broker_payload),
                updated_at = NOW()
            WHERE id = $1
              AND (
                  status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED','REPLACED')
                  OR $2 = status
                  OR $2 = 'FILLED'
              )
              AND (
                  status NOT IN ('PARTIAL','PARTIAL_FILL','PARTIALLY_FILLED')
                  OR $2 IN (status, 'FILLED')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM jsonb_each_text($3::jsonb)
                  WHERE key IN ('orderId', 'order_id')
                    AND NULLIF(btrim(value), '') IS NOT NULL
                    AND btrim(value) IS DISTINCT FROM btrim(broker_order_id)
              )
              AND (
                  $3::jsonb IS NULL OR raw_broker_payload IS NULL
                  OR NOT (
                      status IN ('FILLED','PARTIAL','PARTIAL_FILL','PARTIALLY_FILLED')
                      OR {_SQL_PAYLOAD_HAS_EXECUTION}
                  )
                  OR (
                      -- Permit additional evidence without replacing confirmed legs,
                      -- quantities, prices, timestamps or child executions.
                      $2 IN (status, 'FILLED')
                      AND NOT EXISTS (
                          SELECT 1 FROM jsonb_each(raw_broker_payload)
                          WHERE key IN (
                              'orderType','quantity','orderLegCollection',
                              'orderActivityCollection','childOrderStrategies'
                          ) AND NOT COALESCE(($3::jsonb -> key) @> value, false)
                      )
                      AND (
                          NOT raw_broker_payload ? 'filledQuantity'
                          OR (
                              jsonb_typeof(raw_broker_payload -> 'filledQuantity') = 'number'
                              AND jsonb_typeof($3::jsonb -> 'filledQuantity') = 'number'
                              AND (raw_broker_payload ->> 'filledQuantity')::numeric >= 0
                              AND ($3::jsonb ->> 'filledQuantity')::numeric
                                 >= (raw_broker_payload ->> 'filledQuantity')::numeric
                          )
                      )
                      AND (
                          NOT (raw_broker_payload ?| ARRAY['orderId','order_id'])
                          OR $3::jsonb ?| ARRAY['orderId','order_id']
                      )
                  )
              )
            RETURNING status
            """,
            intent_id,
            broker_status,
            json.dumps(payload) if payload is not None else None,
        )
        return await self._status_write_result(intent_id, status)

    async def mark_unknown(self, intent_id: int, error: str) -> IntentStatusUpdate:
        """Mark an unresolved intent without overwriting terminal or executed state."""
        status = await self.db.pool.fetchval(
            f"""
            UPDATE broker_order_intents
            SET status = 'UNKNOWN_ABORTED',
                raw_broker_payload = $2::jsonb,
                updated_at = NOW()
            WHERE id = $1
              AND status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED','REPLACED')
              AND status NOT IN ('PARTIAL','PARTIAL_FILL','PARTIALLY_FILLED')
              AND NOT COALESCE({_SQL_PAYLOAD_HAS_EXECUTION}, false)
            RETURNING status
            """,
            intent_id,
            json.dumps({"error": error}),
        )
        return await self._status_write_result(intent_id, status)

    async def link_trade(self, intent_id: int, trade_id: int) -> None:
        """Serialize competing entry links and never redirect an existing link."""
        async with self.db.pool.acquire() as conn, conn.transaction():
            # Lock first so the subsequent statement sees the previous writer's commit.
            await conn.fetchval(
                "SELECT id FROM butterfly_trades WHERE id=$1 FOR UPDATE", trade_id,
            )
            linked = await conn.fetchval(
                """
                UPDATE broker_order_intents i
                SET trade_id = t.id, updated_at = NOW()
                FROM butterfly_trades t
                WHERE i.id = $1 AND t.id = $2 AND i.side = 'ENTRY' AND i.status = 'FILLED'
                  AND NULLIF(btrim(i.broker_order_id), '') IS NOT NULL
                  AND (i.trade_id IS NULL OR i.trade_id = t.id)
                  AND t.status = 'OPEN' AND t.underlying = i.underlying
                  AND t.trade_date = i.trade_date AND t.quantity = i.quantity
                  AND NOT EXISTS (
                      SELECT 1 FROM broker_order_intents other
                      WHERE other.trade_id = t.id AND other.side = 'ENTRY' AND other.id <> i.id
                  )
                RETURNING i.id
                """,
                intent_id, trade_id,
            )
            if linked is None:
                raise RuntimeError("Cannot safely link FILLED entry intent to OPEN trade")

    async def active_intents(
        self, underlying: str, trade_date: dt.date
    ) -> list[dict[str, Any]]:
        rows = await self.db.pool.fetch(
            """
            SELECT *
            FROM broker_order_intents
            WHERE underlying = $1
              AND trade_date = $2
              AND status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')
            ORDER BY created_at
            """,
            underlying,
            trade_date,
        )
        return [dict(row) for row in rows]

    async def intents_for_day(
        self, underlying: str, trade_date: dt.date
    ) -> list[dict[str, Any]]:
        rows = await self.db.pool.fetch(
            """
            SELECT *
            FROM broker_order_intents
            WHERE underlying = $1 AND trade_date = $2
            ORDER BY created_at
            """,
            underlying,
            trade_date,
        )
        return [dict(row) for row in rows]

    async def active_exit_intents_for_trades(
        self, underlying: str, trade_ids: list[int]
    ) -> list[dict[str, Any]]:
        """Non-terminal EXIT intents of these trades, whatever their date.

        The active-exit unique index is per trade, not per day.
        """
        if not trade_ids:
            return []
        rows = await self.db.pool.fetch(
            """
            SELECT *
            FROM broker_order_intents
            WHERE underlying = $1
              AND side = 'EXIT'
              AND trade_id = ANY($2::int[])
              AND status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')
            ORDER BY created_at, id
            """,
            underlying,
            trade_ids,
        )
        return [dict(row) for row in rows]

    async def active_broker_order_ids(
        self,
        underlying: str,
        trade_date: dt.date,
        *,
        exclude_intent_id: int | None = None,
    ) -> set[str]:
        rows = await self.active_intents(underlying, trade_date)
        return {
            str(row["broker_order_id"])
            for row in rows
            if row.get("broker_order_id") and row.get("id") != exclude_intent_id
        }


class RiskQueries:
    """Queries for daily_risk_state table."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def get_or_create(self, trade_date: dt.date, underlying: str) -> dict:
        row = await self.db.pool.fetchrow(
            "SELECT * FROM daily_risk_state WHERE trade_date = $1 AND underlying = $2",
            trade_date, underlying,
        )
        if row:
            return dict(row)
        await self.db.pool.execute(
            """
            INSERT INTO daily_risk_state (trade_date, underlying)
            VALUES ($1, $2)
            ON CONFLICT DO NOTHING
            """,
            trade_date, underlying,
        )
        row = await self.db.pool.fetchrow(
            "SELECT * FROM daily_risk_state WHERE trade_date = $1 AND underlying = $2",
            trade_date, underlying,
        )
        return dict(row)

    async def increment_trade_count(self, trade_date: dt.date, underlying: str) -> None:
        await self.db.pool.execute(
            """
            UPDATE daily_risk_state
            SET trade_count = trade_count + 1
            WHERE trade_date = $1 AND underlying = $2
            """,
            trade_date, underlying,
        )

    async def update_pnl(self, trade_date: dt.date, pnl_delta: float, underlying: str) -> None:
        await self.db.pool.execute(
            """
            UPDATE daily_risk_state
            SET realized_pnl = realized_pnl + $2
            WHERE trade_date = $1 AND underlying = $3
            """,
            trade_date, pnl_delta, underlying,
        )

    async def set_halted(self, trade_date: dt.date, underlying: str) -> None:
        await self.db.pool.execute(
            """
            UPDATE daily_risk_state
            SET halted = TRUE, max_loss_hit = TRUE
            WHERE trade_date = $1 AND underlying = $2
            """,
            trade_date, underlying,
        )

    async def get_weekly_pnl(self, underlying: str, session_date: dt.date) -> float:
        """Dollar PnL for the rolling 7-day window (closed trades only).

        The window is session_date and the six calendar days before it.
        Uses confirmed, non-stale broker net cash P&L for live intraday rows when
        present; otherwise falls back to ``pnl * 100 * quantity``.
        """
        cutoff_date = session_date - dt.timedelta(days=7)
        val = await self.db.pool.fetchval(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN COALESCE(exit_reason, '') <> 'cash_settled'
                     AND NOT COALESCE(metadata ? 'paper_fill_model', FALSE)
                     AND metadata->'broker_cash_pnl'->>'fee_status' = 'confirmed'
                     AND metadata->'broker_cash_pnl'->>'net_pnl_usd' IS NOT NULL
                     AND metadata->'broker_cash_pnl'->>'gross_pnl_usd' IS NOT NULL
                     AND exit_price IS NOT NULL
                     AND ABS(
                         (metadata->'broker_cash_pnl'->>'gross_pnl_usd')::numeric
                         - ((exit_price - entry_price) * 100 * quantity)
                     ) <= 0.01
                    THEN (metadata->'broker_cash_pnl'->>'net_pnl_usd')::numeric
                    ELSE pnl * 100 * quantity
                END
            ), 0)
            FROM butterfly_trades
            WHERE underlying = $1
              AND trade_date > $2
              AND status = 'CLOSED'
            """,
            underlying, cutoff_date,
        )
        return float(val)

    async def get_recent_closed_pnls(self, underlying: str, n: int) -> list[float]:
        """Dollar PnL of the last N closed trades, most recent first.

        Uses confirmed, non-stale broker net cash P&L for live intraday rows when
        present; otherwise falls back to ``pnl * 100 * quantity``.
        """
        rows = await self.db.pool.fetch(
            """
            SELECT CASE
                WHEN COALESCE(exit_reason, '') <> 'cash_settled'
                 AND NOT COALESCE(metadata ? 'paper_fill_model', FALSE)
                 AND metadata->'broker_cash_pnl'->>'fee_status' = 'confirmed'
                 AND metadata->'broker_cash_pnl'->>'net_pnl_usd' IS NOT NULL
                 AND metadata->'broker_cash_pnl'->>'gross_pnl_usd' IS NOT NULL
                 AND exit_price IS NOT NULL
                 AND ABS(
                     (metadata->'broker_cash_pnl'->>'gross_pnl_usd')::numeric
                     - ((exit_price - entry_price) * 100 * quantity)
                 ) <= 0.01
                THEN (metadata->'broker_cash_pnl'->>'net_pnl_usd')::numeric
                ELSE pnl * 100 * quantity
            END AS pnl
            FROM butterfly_trades
            WHERE underlying = $1 AND status = 'CLOSED' AND pnl IS NOT NULL
            ORDER BY exit_time DESC
            LIMIT $2
            """,
            underlying, n,
        )
        return [float(r["pnl"]) for r in rows]


class DecisionQueries:
    """Queries for decision_log table."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def entry_walk_admitted(
        self, underlying: str, trade_date: dt.date, *, connection=None,
    ) -> bool:
        """A durable admission consumes the session even if its process is interrupted."""
        executor = self.db.pool if connection is None else connection
        return await executor.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM decision_log
                WHERE event_type = 'entry_walk_admitted' AND underlying = $1
                  AND data->>'trade_date' = $2
            )
            """,
            underlying, trade_date.isoformat(),
        )

    async def log_event(
        self,
        event_type: str,
        data: dict[str, Any],
        underlying: str | None = None,
        *,
        connection=None,
    ) -> None:
        executor = self.db.pool if connection is None else connection
        await executor.execute(
            "INSERT INTO decision_log (event_type, data, underlying) VALUES ($1, $2::jsonb, $3)",
            event_type, json.dumps(data), underlying,
        )


class DailyBarQueries:
    """Queries for daily_bars table."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def bulk_upsert(self, rows: list[dict[str, Any]]) -> int:
        """Upsert daily OHLCV rows. Updates close/open/high/low/volume on conflict."""
        if not rows:
            return 0
        records = [
            (row["date"], row["underlying"], row.get("open"), row.get("high"),
             row.get("low"), row["close"], row.get("volume", 0))
            for row in rows
        ]
        await self.db.pool.executemany(
            """
            INSERT INTO daily_bars (date, underlying, open, high, low, close, volume)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (date, underlying) DO UPDATE SET
                open   = EXCLUDED.open,
                high   = EXCLUDED.high,
                low    = EXCLUDED.low,
                close  = EXCLUDED.close,
                volume = EXCLUDED.volume
            """,
            records,
        )
        return len(rows)

    async def get_recent_closes(self, underlying: str, days: int) -> list[float]:
        """Return the last `days` daily closes in chronological order (oldest first)."""
        rows = await self.db.pool.fetch(
            """
            SELECT close FROM daily_bars
            WHERE underlying = $1
            ORDER BY date DESC
            LIMIT $2
            """,
            underlying, days,
        )
        return [float(r["close"]) for r in reversed(rows)]


class TentQueries:
    """Queries for tent_boundaries table."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def insert(
        self,
        ts: dt.datetime,
        underlying: str,
        lower_tent: float | None,
        upper_tent: float | None,
    ) -> None:
        await self.db.pool.execute(
            """
            INSERT INTO tent_boundaries (ts, underlying, lower_tent, upper_tent)
            VALUES ($1, $2, $3, $4)
            """,
            ts, underlying, lower_tent, upper_tent,
        )


class CandidateQueries:
    """Queries for butterfly_candidates table."""

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    async def bulk_insert(self, candidates: list[dict[str, Any]]) -> int:
        if not candidates:
            return 0
        columns = [
            "scan_time", "underlying", "direction", "wing_width", "center_strike",
            "lower_strike", "upper_strike", "cost", "max_profit",
            "reward_risk", "lower_be", "upper_be", "distance_from_spot",
            "spot_price", "selected",
        ]
        records = [tuple(c.get(col) for col in columns) for c in candidates]
        async with self.db.pool.acquire() as conn:
            await conn.copy_records_to_table(
                "butterfly_candidates", records=records, columns=columns,
            )
        return len(records)
