"""Retry closed-trade Discord receipts independently of position management.

Delivery is at least once: acceptance followed by a lost acknowledgment or failed
receipt commit can produce a duplicate. Optional live transaction reads reconcile
``broker_cash_pnl`` metadata and, once confirmed, deduct posted broker fees from
``daily_risk_state.realized_pnl`` via ``risk_fees_reconciled`` without rewriting
``butterfly_trades.pnl``. The worker never submits orders.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.db.connection import DatabasePool
from butterfly_guy.reports.trade_accounting import posted_trade_accounting, trade_accounting
from butterfly_guy.services.notifier import DiscordNotifier

log = get_logger(__name__)
RETRY_SECONDS = 60
DELIVERY_TIMEOUT_SECONDS = 15
FEE_READ_TIMEOUT_SECONDS = 10
FEE_RECHECK_SECONDS = 15 * 60
FEE_READ_BACKOFF_MAX_SECONDS = 60 * 60


def pages_live_channel(role: str | None, *, paper_trading: bool = True) -> bool:
    """True when this bot's Discord channel is the SPX-live channel (the owner's pager)."""
    return not paper_trading or role in {"live", "live_rehearsal"}


def trade_notifier(
    underlying: str, role: str | None, paper_webhook: str, live_webhook: str,
    *, paper_trading: bool = True,
) -> DiscordNotifier | None:
    """Live/rehearsal must never fall back to the paper channel."""
    live = pages_live_channel(role, paper_trading=paper_trading)
    webhook = live_webhook if live else paper_webhook
    return DiscordNotifier(webhook) if underlying == "SPX" and webhook else None


class ExitNotifications:
    def __init__(
        self, db: DatabasePool, underlying: str, role: str | None,
        notifier: DiscordNotifier | None, *, enabled: bool,
        broker: Any = None, paper_trading: bool = True,
        max_daily_loss: float | None = None,
    ) -> None:
        self.db = db
        self.underlying = underlying
        self.role = role
        self.notifier = notifier
        self.enabled = enabled
        self.broker = broker
        self.paper_trading = paper_trading
        self.max_daily_loss = max_daily_loss

    async def run(self) -> None:
        """Poll even outside market hours; a restart resumes CLOSED pending rows."""
        while True:
            try:
                await self.tick()
            except Exception as error:
                # Transport and database exception strings may contain credentials.
                log.error("exit_notification_tick_failed", error_type=type(error).__name__)
            await asyncio.sleep(RETRY_SECONDS)

    async def tick(self, now: dt.datetime | None = None) -> None:
        now = now or dt.datetime.now(dt.timezone.utc)
        if self.enabled and not self.paper_trading and self.broker is not None:
            try:
                async with asyncio.timeout(DELIVERY_TIMEOUT_SECONDS):
                    await self._reconcile_fees(now)
            except Exception as error:
                # Failed cash evidence must not prevent the original gross receipt.
                log.warning("exit_fee_reconciliation_failed", error_type=type(error).__name__)
        async with self.db.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT * FROM butterfly_trades
                WHERE status = 'CLOSED' AND underlying = $1
                  AND COALESCE(metadata->>'exit_notification_role', $2, '')
                      = COALESCE($2, '')
                  AND (
                    metadata->>'exit_notification_status' = 'pending'
                    OR (NOT metadata ? 'exit_notification_status'
                        AND metadata->>'exit_secondary_work_pending' = 'true')
                  )
                  AND (metadata->>'exit_notification_retry_at' IS NULL
                       OR (metadata->>'exit_notification_retry_at')::timestamptz <= $3)
                ORDER BY exit_time, id
                LIMIT 1 FOR UPDATE SKIP LOCKED
                """,
                self.underlying, self.role, now,
            )
            if row is None:
                return
            # Hold just this closed row through the bounded request and receipt
            # commit. Competing workers skip it; cancellation/crash releases it.
            metadata = row["metadata"]
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            fee_update = metadata.get("exit_notification_kind") == "fee_update"
            state = {
                "exit_notification_status": "pending",
                "exit_notification_retry_at": (
                    now + dt.timedelta(seconds=RETRY_SECONDS)
                ).isoformat(),
                "exit_notification_attempts": metadata.get("exit_notification_attempts", 0) + 1,
            }
            if not self.enabled:
                state.update(
                    exit_notification_status="disabled",
                    exit_notification_error="intentionally_disabled",
                )
            elif self.notifier is None:
                state["exit_notification_error"] = "unconfigured"
                log.warning("exit_notification_unconfigured", trade_id=row["id"], role=self.role)
            else:
                detail = None
                if row["exit_reason"] == "manual_close":
                    filled = row["exit_time"].astimezone(EASTERN).strftime("%H:%M:%S ET")
                    detail = f"Closed by you in Schwab (filled {filled}); no bot exit order."
                    signal = metadata.get("suppressed_exit_signal")
                    if signal:
                        detail += (
                            f" Bot signal was `{signal['reason']}` at mark "
                            f"${float(signal['mark_at_signal']):.2f}."
                        )
                try:
                    async with asyncio.timeout(DELIVERY_TIMEOUT_SECONDS):
                        accepted = await self.notifier.notify_exit(
                            trade_id=row["id"], underlying=row["underlying"],
                            direction=row["direction"], exit_reason=row["exit_reason"],
                            entry_price=float(row["entry_price"]),
                            exit_price=float(row["exit_price"]), pnl=float(row["pnl"]),
                            peak_value=float(row["peak_value"] or 0),
                            entry_time=row["entry_time"], exit_time=row["exit_time"],
                            quantity=row["quantity"], manual_detail=detail,
                            instance_role=self.role,
                            accounting=None if self.paper_trading else trade_accounting(dict(row)),
                            fee_update=fee_update,
                        )
                    if accepted is True:
                        state.update(
                            exit_notification_status="sent",
                            exit_notification_error=None,
                        )
                        if fee_update:
                            state["exit_fee_update_accepted_at"] = now.isoformat()
                        elif not metadata.get("exit_notification_accepted_at"):
                            state["exit_notification_accepted_at"] = now.isoformat()
                    else:
                        state["exit_notification_error"] = "not_accepted"
                except Exception as error:
                    state["exit_notification_error"] = type(error).__name__
                log.info(
                    "exit_notification_delivery", trade_id=row["id"],
                    status=state["exit_notification_status"], role=self.role,
                )
            await conn.execute(
                "UPDATE butterfly_trades SET metadata = metadata || $2::jsonb WHERE id = $1",
                row["id"], json.dumps(state),
            )

    async def _reconcile_fees(self, now: dt.datetime) -> None:
        """Retry recent closed live fills even after their gross receipt was accepted.

        Poll due sessions at 15-minute intervals; failed reads back off to one hour.
        Permanent ambiguous attribution needs manual review, not repeated API reads;
        the transition is logged once.
        A confirmed transition reuses the outbox for an explicitly labeled fee update
        and atomically reconciles ``daily_risk_state.realized_pnl`` once via
        ``risk_fees_reconciled`` without rewriting ``butterfly_trades.pnl``.
        The window includes today and the preceding seven dates.
        """
        rows = await self.db.pool.fetch(
            """
            SELECT * FROM butterfly_trades
            WHERE underlying = $1 AND status = 'CLOSED' AND exit_reason <> 'cash_settled'
              AND trade_date BETWEEN $2::date - 7 AND $2::date
              AND NOT metadata ? 'paper_fill_model'
              AND COALESCE(metadata->>'exit_notification_role', $3, '') = COALESCE($3, '')
              AND COALESCE(metadata->'broker_cash_pnl'->>'fee_status', 'pending')
                    NOT IN ('confirmed', 'unavailable')
              AND (metadata->'broker_cash_pnl'->>'next_check_at' IS NULL
                   OR (metadata->'broker_cash_pnl'->>'next_check_at')::timestamptz <= $4)
            ORDER BY trade_date, id
            """,
            self.underlying, now.astimezone(EASTERN).date(), self.role, now,
        )
        days = {}
        for row in rows:
            day = row["trade_date"]
            if day not in days:
                try:
                    async with asyncio.timeout(FEE_READ_TIMEOUT_SECONDS):
                        days[day] = await self.broker.get_transactions_for_day(day)
                except Exception as error:
                    log.warning("exit_fee_read_failed", error_type=type(error).__name__)
                    days[day] = None
            metadata = row["metadata"] or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            if days[day] is None:
                failures = (metadata.get("broker_cash_pnl") or {}).get("read_failures", 0) + 1
                delay = min(FEE_READ_BACKOFF_MAX_SECONDS,
                            FEE_RECHECK_SECONDS * 2 ** min(failures - 1, 2))
                cash = {"fee_status": "read_error", "read_failures": failures}
            else:
                cash = posted_trade_accounting(days[day], dict(row))
                delay = FEE_RECHECK_SECONDS
            if cash["fee_status"] in {"pending", "read_error"}:
                cash["next_check_at"] = (now + dt.timedelta(seconds=delay)).isoformat()
            cash.update(checked_at=now.isoformat(), source="schwab_transactions")
            confirmed = cash["fee_status"] == "confirmed"
            fee_delta = (
                float(cash["actual_fees_usd"])
                if confirmed and cash.get("actual_fees_usd") is not None
                else None
            )
            result = await self.db.pool.execute(
                """
                WITH claimed AS (
                    SELECT
                        id,
                        trade_date,
                        underlying,
                        (
                            $3
                            AND $5::numeric IS NOT NULL
                            AND $5::numeric > 0
                            AND NOT COALESCE((metadata->>'risk_fees_reconciled')::boolean, FALSE)
                        ) AS needs_risk_fee_sync
                    FROM butterfly_trades
                    WHERE id = $1
                      AND COALESCE(metadata->'broker_cash_pnl'->>'fee_status', 'pending')
                            NOT IN ('confirmed', 'unavailable')
                      AND (metadata->'broker_cash_pnl'->>'next_check_at' IS NULL
                           OR (metadata->'broker_cash_pnl'->>'next_check_at')::timestamptz <= $4)
                    FOR UPDATE
                ),
                risk_sync AS (
                    UPDATE daily_risk_state drs
                    SET realized_pnl = drs.realized_pnl - $5::numeric,
                        halted = drs.halted OR (
                            $6::numeric IS NOT NULL
                            AND (drs.realized_pnl - $5::numeric) <= -$6::numeric
                        ),
                        max_loss_hit = drs.max_loss_hit OR (
                            $6::numeric IS NOT NULL
                            AND (drs.realized_pnl - $5::numeric) <= -$6::numeric
                        )
                    FROM claimed c
                    WHERE c.needs_risk_fee_sync
                      AND drs.trade_date = c.trade_date
                      AND drs.underlying = c.underlying
                )
                UPDATE butterfly_trades bt
                SET metadata = bt.metadata || $2::jsonb ||
                  CASE WHEN $3 AND bt.metadata->>'exit_notification_status' = 'sent'
                       THEN jsonb_build_object('exit_notification_status', 'pending',
                                               'exit_notification_kind', 'fee_update')
                       ELSE '{}'::jsonb END ||
                  CASE WHEN c.needs_risk_fee_sync
                       THEN jsonb_build_object('risk_fees_reconciled', true)
                       ELSE '{}'::jsonb END
                FROM claimed c
                WHERE bt.id = c.id
                """,
                row["id"], json.dumps({"broker_cash_pnl": cash}),
                confirmed,
                now,
                fee_delta,
                self.max_daily_loss,
            )
            if cash["fee_status"] == "unavailable" and result == "UPDATE 1":
                # Terminal: automatic reads stop, so surface it once for manual review.
                log.warning("exit_fee_manual_review_required", trade_id=row["id"],
                            fee_status="unavailable", role=self.role)
