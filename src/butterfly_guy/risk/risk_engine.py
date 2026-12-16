"""Risk management engine — enforces daily limits and trading rules."""

from __future__ import annotations

import datetime as dt
from typing import Protocol

from butterfly_guy.core.config import RiskSettings
from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.time_utils import is_market_open, is_trading_day, session_date
from butterfly_guy.db.queries import RiskQueries

log = get_logger(__name__)


class ConsecutiveLossNotifier(Protocol):
    """Notification hook for risk warnings that do not block trading."""

    async def notify_consecutive_loss_warning(
        self,
        underlying: str,
        loss_count: int,
        recent_pnls: list[float],
    ) -> None: ...


class RiskEngine:
    """Enforces risk constraints before allowing trades."""

    def __init__(
        self,
        settings: RiskSettings,
        risk_queries: RiskQueries,
        underlying: str = "SPX",
        notifier: ConsecutiveLossNotifier | None = None,
    ) -> None:
        self.settings = settings
        self.risk_queries = risk_queries
        self.underlying = underlying
        self.notifier = notifier
        self._consecutive_loss_alerted_for: set[dt.date] = set()
        # Worst-case loss of an open trade recovered at startup, held against the
        # daily loss limit until the trade's realized P&L is recorded. Kept apart
        # from realized_pnl so the entry cost is not counted twice on close.
        self._committed_exposure: dict[dt.date, float] = {}

    async def can_trade(
        self,
        trade_date: dt.date | None = None,
        buying_power: float | None = None,
        quantity: int = 1,
    ) -> tuple[bool, str]:
        """
        Check risk conditions before entry. Returns (allowed, reason).

        buying_power is optional; pass it from a pre-fetched Schwab balance call.
        If None, the buying power check is skipped.
        """
        today = trade_date or session_date()

        if not is_trading_day(today):
            return False, "not_trading_day"

        if not is_market_open():
            return False, "market_closed"

        state = await self.risk_queries.get_or_create(today, self.underlying)

        if state["halted"]:
            return False, "trading_halted"

        if state["trade_count"] >= self.settings.max_trades_per_day:
            return False, f"max_trades_reached ({state['trade_count']})"

        if quantity < 1:
            return False, f"invalid_quantity ({quantity})"

        if quantity > self.settings.max_position_size:
            return False, f"max_position_size ({quantity}>{self.settings.max_position_size})"

        if state["realized_pnl"] <= -self.settings.max_daily_loss:
            log.warning("max_daily_loss_hit", pnl=state["realized_pnl"])
            await self.risk_queries.set_halted(today, self.underlying)
            return False, f"max_daily_loss ({state['realized_pnl']})"

        committed = self._committed_exposure.get(today, 0.0)
        with_exposure = float(state["realized_pnl"]) - committed
        if committed and with_exposure <= -self.settings.max_daily_loss:
            log.warning(
                "max_daily_loss_with_open_exposure",
                pnl=state["realized_pnl"],
                committed_exposure=committed,
            )
            return False, (
                f"max_daily_loss_with_open_exposure ({state['realized_pnl']}, "
                f"committed {committed})"
            )

        # Buying power guard
        if buying_power is not None:
            if buying_power < self.settings.min_buying_power:
                log.warning(
                    "insufficient_buying_power",
                    buying_power=buying_power,
                    minimum=self.settings.min_buying_power,
                )
                return False, f"insufficient_buying_power ({buying_power:.2f})"

        # Weekly loss circuit breaker
        if self.settings.max_weekly_loss is not None:
            weekly_pnl = await self.risk_queries.get_weekly_pnl(self.underlying, today)
            if weekly_pnl <= -self.settings.max_weekly_loss:
                log.warning("max_weekly_loss_hit", weekly_pnl=weekly_pnl)
                await self.risk_queries.set_halted(today, self.underlying)
                return False, f"max_weekly_loss ({weekly_pnl:.4f})"

        # Consecutive loss circuit breaker
        if self.settings.max_consecutive_losses > 0:
            recent_pnls = await self.risk_queries.get_recent_closed_pnls(
                self.underlying, self.settings.max_consecutive_losses
            )
            if (
                len(recent_pnls) >= self.settings.max_consecutive_losses
                and all(p < 0 for p in recent_pnls)
            ):
                log.warning(
                    "consecutive_loss_warning",
                    losses=recent_pnls,
                    count=len(recent_pnls),
                    action="trading_allowed_review_recommended",
                )
                if self.notifier is not None and today not in self._consecutive_loss_alerted_for:
                    try:
                        await self.notifier.notify_consecutive_loss_warning(
                            self.underlying,
                            len(recent_pnls),
                            recent_pnls,
                        )
                        self._consecutive_loss_alerted_for.add(today)
                    except Exception as e:
                        log.warning("consecutive_loss_notify_failed", error=str(e))

        return True, "ok"

    async def record_trade(self, trade_date: dt.date | None = None) -> None:
        """Record that a trade was executed."""
        today = trade_date or session_date()
        await self.risk_queries.get_or_create(today, self.underlying)
        await self.risk_queries.increment_trade_count(today, self.underlying)

    async def record_pnl(self, pnl: float, trade_date: dt.date | None = None) -> None:
        """Record realized dollar PnL."""
        today = trade_date or session_date()
        await self.risk_queries.update_pnl(today, pnl, self.underlying)
        self.clear_committed_exposure(today)

        # Check if we just hit max loss
        state = await self.risk_queries.get_or_create(today, self.underlying)
        if state["realized_pnl"] <= -self.settings.max_daily_loss:
            await self.risk_queries.set_halted(today, self.underlying)
            log.warning("max_daily_loss_triggered", pnl=state["realized_pnl"])

    def clear_committed_exposure(self, trade_date: dt.date | None = None) -> None:
        """The open trade's exposure ends once its P&L is realized (by record_pnl, or by
        the guarded close that records it in the same statement)."""
        self._committed_exposure.pop(trade_date or session_date(), None)

    def set_committed_exposure(
        self, amount: float, trade_date: dt.date | None = None
    ) -> None:
        """Hold an open trade's worst-case dollar loss against the daily loss limit.

        Cleared when that day's realized P&L is next recorded via record_pnl.
        """
        today = trade_date or session_date()
        self._committed_exposure[today] = amount
        log.info("committed_exposure_set", amount=amount, underlying=self.underlying)

    async def sync_realized_pnl(self, pnl: float, trade_date: dt.date | None = None) -> None:
        """
        Overwrite dollar realized_pnl in risk state (SET, not ADD).
        Used at startup to restore correct state from closed trades.
        """
        today = trade_date or session_date()
        await self.risk_queries.get_or_create(today, self.underlying)
        await self.risk_queries.db.pool.execute(
            """
            UPDATE daily_risk_state
            SET realized_pnl = $1
            WHERE trade_date = $2 AND underlying = $3
            """,
            pnl, today, self.underlying,
        )
        log.info("synced_realized_pnl", pnl=pnl, underlying=self.underlying)

    async def sync_trade_count(self, count: int, trade_date: dt.date | None = None) -> None:
        """
        Manually sync the trade count in the risk state table.
        Used at startup to ensure persistence matches reality.
        """
        today = trade_date or session_date()
        state = await self.risk_queries.get_or_create(today, self.underlying)
        if state["trade_count"] != count:
            log.info(
                "syncing_risk_trade_count",
                old=state["trade_count"],
                new=count,
                underlying=self.underlying,
            )
            await self.risk_queries.db.pool.execute(
                """
                UPDATE daily_risk_state
                SET trade_count = $1
                WHERE trade_date = $2 AND underlying = $3
                """,
                count, today, self.underlying
            )
