"""Trade service — orchestrates entry flow."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import math
from time import monotonic
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

import asyncpg

from butterfly_guy.backtest.chain_cache import save_entry_chain_snapshot
from butterfly_guy.backtest.data_loader import MinuteBar
from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.entry_pricing import (
    capped_entry_limit,
    entry_fill_within_limit,
    entry_limit,
)
from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.metrics import (
    butterfly_candidates_found,
    butterfly_scans_total,
    daily_trade_count,
    entry_center_strike,
    entry_cost,
    entry_expected_move,
    entry_lower_be,
    entry_max_profit,
    entry_upper_be,
    entry_vix,
    entry_wing_width,
    trades_active,
)
from butterfly_guy.core.time_utils import (
    EASTERN,
    MARKET_OPEN,
    get_0dte_expiration,
    now_eastern,
    now_utc,
    previous_trading_day,
    session_date,
    time_in_window,
)
from butterfly_guy.data.chain_utils import iter_chain_options, valid_pilot_leg, valid_quote_prices
from butterfly_guy.data.db_chain_quotes import rows_to_option_quotes
from butterfly_guy.data.providers import CollectorMarketDataProvider
from butterfly_guy.data.schemas import (
    ButterflyCandidate,
    OptionQuote,
    TradeRecord,
    fly_mark_value,
)
from butterfly_guy.data.schwab_client import (
    SCHWAB_CHAIN_SYMBOLS,
    SCHWAB_SPOT_SYMBOLS,
    SchwabClientWrapper,
)
from butterfly_guy.db.queries import (
    CandidateQueries,
    ChainQueries,
    DecisionQueries,
    TradeQueries,
    entry_lock_key,
)
from butterfly_guy.execution.order_manager import (
    ActiveEntry,
    AmbiguousOrderError,
    BrokerFillError,
    EntryOrderReplacedError,
    EntryWalkStoppedError,
    IntentPersistenceError,
    OrderManager,
    PartialFillError,
    TerminalOrderError,
)
from butterfly_guy.risk.risk_engine import RiskEngine
from butterfly_guy.services.notifier import DiscordNotifier
from butterfly_guy.services.paper_entry_capture import (
    PaperEntryCycle,
    PaperEntryWriter,
    fly_snapshot,
)
from butterfly_guy.services.trade_chart import (
    ButterflyChartSpec,
    build_entry_chart_png,
    render_chart,
)
from butterfly_guy.strategy.bias_filter import BiasScoreFilter
from butterfly_guy.strategy.butterfly_builder import ButterflyBuilder
from butterfly_guy.strategy.butterfly_builder import vix_expected_move as _vix_expected_move
from butterfly_guy.strategy.butterfly_selector import ButterflySelector
from butterfly_guy.strategy.direction_filter import DirectionFilter
from butterfly_guy.strategy.entry_selection import (
    EntrySelectionResult,
    entry_strategy_snapshot,
    select_entry_candidate,
)
from butterfly_guy.strategy.entry_selection_parity import (
    build_entry_selection_parity,
)
from butterfly_guy.strategy.gap_regime_filter import GapRegimeFilter
from butterfly_guy.strategy.regime_classifier import Regime

log = get_logger(__name__)

DB_SELECTION_PARITY_MAX_LAG_SECONDS = 60


def _reprice_locked_fly(
    locked: ButterflyCandidate, quotes: list[OptionQuote], spot: float, *,
    match_symbols: bool | None = None,
) -> ButterflyCandidate | None:
    """The locked entry fly priced from fresh quotes, or None if a leg is missing or crossed.

    Same cost (mark) and composite ask as ButterflyBuilder, so a mid-walk step prices the
    fly step 0 picked instead of re-picking it.
    """
    expected = {
        locked.lower_strike: locked.lower_symbol,
        locked.center_strike: locked.center_symbol,
        locked.upper_strike: locked.upper_symbol,
    }
    enforce_symbols = match_symbols if match_symbols is not None else any(expected.values())
    by_strike = {
        q.strike: q for q in quotes
        if q.option_type == locked.direction
        and q.strike in expected
        and (not enforce_symbols or (expected[q.strike] and q.symbol == expected[q.strike]))
    }
    try:
        lower_q = by_strike[locked.lower_strike]
        center_q = by_strike[locked.center_strike]
        upper_q = by_strike[locked.upper_strike]
    except KeyError:
        return None
    if not all(
        valid_quote_prices(q.bid, q.ask, q.mark) for q in (lower_q, center_q, upper_q)
    ):
        return None
    cost = fly_mark_value(lower_q, center_q, upper_q)
    if cost <= 0:
        return None
    fly_ask = lower_q.ask + upper_q.ask - 2 * center_q.bid
    max_profit = locked.wing_width - cost
    return dataclasses.replace(
        locked,
        cost=round(cost, 4),
        ask=round(fly_ask, 4),
        max_profit=round(max_profit, 4),
        reward_risk=round(max_profit / cost, 4),
        lower_be=round(locked.lower_strike + cost, 2),
        upper_be=round(locked.upper_strike - cost, 2),
        distance_from_spot=round(abs(locked.center_strike - spot), 2),
        spot_price=spot,
        lower_quote=lower_q,
        center_quote=center_q,
        upper_quote=upper_q,
    )


def _fly_bid(fly: ButterflyCandidate) -> float | None:
    """Composite fly bid (lower.bid + upper.bid - 2*center.ask), when the legs are known."""
    if fly.lower_quote is None or fly.center_quote is None or fly.upper_quote is None:
        return None
    return round(fly.lower_quote.bid + fly.upper_quote.bid - 2 * fly.center_quote.ask, 4)


def _age_seconds(ts: dt.datetime, now: dt.datetime) -> float:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    return (now.astimezone(dt.timezone.utc) - ts.astimezone(dt.timezone.utc)).total_seconds()


def _session_open_from_intraday_candles(
    candles: list[dict],
    session_date: dt.date,
) -> float | None:
    """Require the opening minute of the requested Eastern session."""
    opening_prices: set[float] = set()
    for candle in candles:
        try:
            ts = dt.datetime.fromtimestamp(candle["datetime"] / 1000, tz=dt.timezone.utc)
            ts_et = ts.astimezone(EASTERN)
            open_price = float(candle["open"])
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if ts_et.date() == session_date and ts_et.time() == MARKET_OPEN:
            if math.isfinite(open_price) and open_price > 0:
                opening_prices.add(open_price)

    return opening_prices.pop() if len(opening_prices) == 1 else None


def _discard_unreleased_connection(conn: Any) -> None:
    """pool.release() can fail before it hands the lease back, and pool.close() then
    waits on that lease forever. Terminating frees the lease and drops the session's
    advisory lock server-side. A failed connection reset already terminated and freed
    it, which leaves the proxy detached."""
    try:
        if conn.is_closed():
            return
        conn.terminate()
    except asyncpg.InterfaceError:
        return
    log.error("entry_lock_connection_terminated")


class TradeService:
    """Orchestrates the full entry/exit trading flow."""

    def __init__(
        self,
        config: AppConfig,
        schwab: SchwabClientWrapper,
        risk_engine: RiskEngine,
        order_manager: OrderManager,
        builder: ButterflyBuilder,
        selector: ButterflySelector,
        direction_filter: DirectionFilter,
        chain_queries: ChainQueries,
        trade_queries: TradeQueries,
        candidate_queries: CandidateQueries,
        decision_queries: DecisionQueries,
        notifier: DiscordNotifier | None = None,
        regime: Regime = Regime.UNKNOWN,
        gap_regime_filter: GapRegimeFilter | None = None,
        market_data: CollectorMarketDataProvider | None = None,
    ) -> None:
        self.config = config
        self.schwab = schwab
        # Account and order operations stay on ``schwab``. Read-only strategy
        # data can be cut over independently to the standalone gateway.
        self.market_data = market_data or schwab
        self.risk_engine = risk_engine
        self.order_manager = order_manager
        self.builder = builder
        self.selector = selector
        self.direction_filter = direction_filter
        self.chain_queries = chain_queries
        self.trade_queries = trade_queries
        self.candidate_queries = candidate_queries
        self.decision_queries = decision_queries
        self.notifier = notifier
        self.regime = regime
        self.gap_regime_filter = gap_regime_filter
        self._post_entry_tasks: set[asyncio.Task[None]] = set()
        self._paper_entry_writer: PaperEntryWriter | None = None

    async def wait_for_background_tasks(self) -> None:
        """Wait for detached post-entry reporting tasks to finish."""
        tasks = list(getattr(self, "_post_entry_tasks", ()))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def stop_background_tasks(self) -> None:
        """Cancel and join detached post-entry reporting before closing DB/broker clients."""
        writer = getattr(self, "_paper_entry_writer", None)
        if writer is not None:
            try:
                writer.close()
            except Exception:
                log.warning("paper_entry_capture_close_failed")
            try:
                writer_task = getattr(writer, "task", None)
                if writer_task is not None and not writer_task.done():
                    writer_task.cancel()
                    await asyncio.gather(writer_task, return_exceptions=True)
            except Exception:
                log.warning("paper_entry_capture_shutdown_failed")
        tasks = list(getattr(self, "_post_entry_tasks", ()))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _paper_capture_safe(
        self,
        capture: PaperEntryCycle | None,
        operation: str,
        action: Callable[[], Any],
        *,
        force: bool = False,
    ) -> Any:
        if capture is None or (not force and getattr(capture, "disabled", False) is True):
            return None
        try:
            return action()
        except Exception:
            failures: int | None = None
            try:
                capture.incomplete = True
                capture.disabled = True
                writer = getattr(capture, "writer", None)
                if writer is not None:
                    writer.failures += 1
                    failures = writer.failures
            except Exception:
                pass
            log.warning("paper_entry_capture_failed", operation=operation, failures=failures)
            return None

    def _schedule_entry_chain_capture(
        self,
        *,
        date: dt.date,
        chain_fetched_at: dt.datetime,
        spot_fetched_at: dt.datetime,
        spot: float,
        vix: float | None,
        vix_timestamp: dt.datetime | None,
        direction: str,
        step: int,
        entry_pricing: str,
        chain_data: dict[str, Any],
        underlying: str,
    ) -> asyncio.Task[None] | None:
        if not self.config.execution.record_live_execution:
            return None

        async def _write() -> None:
            try:
                await asyncio.to_thread(
                    save_entry_chain_snapshot,
                    date,
                    chain_fetched_at=chain_fetched_at,
                    spot_fetched_at=spot_fetched_at,
                    spot=spot,
                    vix=vix,
                    vix_timestamp=vix_timestamp,
                    direction=direction,
                    step=step,
                    entry_pricing=entry_pricing,
                    chain_data=chain_data,
                    underlying=underlying,
                )
            except Exception as e:
                log.warning("entry_chain_capture_failed", step=step, error=str(e))

        task = asyncio.create_task(_write(), name=f"entry_chain_capture_{date}_{step}")
        tasks = getattr(self, "_post_entry_tasks", None)
        if tasks is None:
            tasks = set()
            self._post_entry_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    def _schedule_post_entry_reporting(
        self,
        *,
        trade_id: int,
        underlying: str,
        direction: str,
        expiration: dt.date,
        best: ButterflyCandidate,
        fill: dict[str, Any],
        spot_price: float,
        previous_close: float,
        vix_price: float | None,
        selection_method: str,
        step: int,
        entry_attempts: list[dict[str, Any]],
        selection_parity_report: dict[str, object] | None,
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(
            self._run_post_entry_reporting(
                trade_id=trade_id,
                underlying=underlying,
                direction=direction,
                expiration=expiration,
                best=best,
                fill=fill,
                spot_price=spot_price,
                previous_close=previous_close,
                vix_price=vix_price,
                selection_method=selection_method,
                step=step,
                entry_attempts=entry_attempts,
                selection_parity_report=selection_parity_report,
            ),
            name=f"post_entry_report_{trade_id}",
        )
        tasks = getattr(self, "_post_entry_tasks", None)
        if tasks is None:
            tasks = set()
            self._post_entry_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    async def _run_post_entry_reporting(
        self,
        *,
        trade_id: int,
        underlying: str,
        direction: str,
        expiration: dt.date,
        best: ButterflyCandidate,
        fill: dict[str, Any],
        spot_price: float,
        previous_close: float,
        vix_price: float | None,
        selection_method: str,
        step: int,
        entry_attempts: list[dict[str, Any]],
        selection_parity_report: dict[str, object] | None,
    ) -> None:
        try:
            await self.decision_queries.log_event(
                "trade_entered",
                {
                    "trade_id": trade_id,
                    "center": best.center_strike,
                    "width": best.wing_width,
                    "cost": fill["fill_price"],
                    "fill_time": fill["fill_time"].isoformat(),
                    "broker_fill_evidence": fill.get("broker_fill_evidence"),
                    "direction": direction,
                    "entry_step": step,
                },
                underlying=underlying,
            )
        except Exception as e:
            log.error(
                "post_fill_audit_failed",
                audit_event="trade_entered",
                trade_id=trade_id,
                error=str(e),
            )
        try:
            await self.decision_queries.log_event(
                "entry_ladder_trace",
                {
                    "trade_id": trade_id,
                    "selection_method": selection_method,
                    "direction": direction,
                    "entry_spot": spot_price,
                    "prev_close": previous_close,
                    "vix": vix_price,
                    "selected_center": best.center_strike,
                    "selected_width": best.wing_width,
                    "entry_attempts": entry_attempts,
                    "selection_parity": selection_parity_report,
                },
                underlying=underlying,
            )
        except Exception as e:
            log.error(
                "post_fill_audit_failed",
                audit_event="entry_ladder_trace",
                trade_id=trade_id,
                error=str(e),
            )

        if self.notifier:
            try:
                chart_png = await self._build_entry_chart_png(
                    underlying=underlying,
                    direction=direction,
                    best=best,
                    fill=fill,
                    spot_price=spot_price,
                )
                await self.notifier.notify_entry(
                    trade_id=trade_id,
                    underlying=underlying,
                    direction=direction,
                    expiration=expiration,
                    lower_strike=best.lower_strike,
                    center_strike=best.center_strike,
                    upper_strike=best.upper_strike,
                    wing_width=best.wing_width,
                    entry_price=fill["fill_price"],
                    spot=spot_price,
                    order_id=str(fill.get("order_id", "")),
                    entry_time=fill.get("fill_time"),
                    mark_price=best.cost,
                    ask_price=best.ask,
                    selected_rr=best.reward_risk,
                    vix=vix_price,
                    selection_method=selection_method,
                    entry_step=step,
                    distance_from_spot=best.distance_from_spot,
                    chart_png=chart_png,
                )
            except Exception as e:
                log.warning("notify_entry_failed", error=str(e))

    async def _acquire_entry_lock(
        self, underlying: str, trade_date: dt.date
    ) -> tuple[Any, str] | None:
        conn = await self.trade_queries.db.pool.acquire()
        key = entry_lock_key(underlying, trade_date)
        try:
            locked = await conn.fetchval(
                "SELECT pg_try_advisory_lock(hashtext($1)::bigint)",
                key,
            )
        except BaseException:
            # The query may have taken the lock before failing; returning the
            # connection to the pool resets it, which drops the lock.
            await self._release_entry_lock_quietly((conn, key))
            raise
        if locked:
            return conn, key

        await self.trade_queries.db.pool.release(conn)
        await self.decision_queries.log_event(
            "entry_blocked",
            {"reason": "entry_lock_held"},
            underlying=underlying,
        )
        log.warning("entry_blocked", reason="entry_lock_held", underlying=underlying)
        return None

    async def _release_entry_lock(self, conn: Any, key: str) -> None:
        try:
            await conn.execute(
                "SELECT pg_advisory_unlock(hashtext($1)::bigint)",
                key,
            )
        finally:
            try:
                await self.trade_queries.db.pool.release(conn)
            except Exception:
                _discard_unreleased_connection(conn)
                raise

    async def _release_entry_lock_quietly(
        self, entry_lock: tuple[Any, str], trade_id: int | None = None
    ) -> None:
        """Release once a broker order was sent: an unlock error must never replace the
        safety exception or the saved fill. The pool's connection reset, or the
        termination of a connection the pool never got back, drops the lock."""
        try:
            await self._release_entry_lock(*entry_lock)
        except Exception as e:
            log.error("entry_lock_release_failed", trade_id=trade_id, error=str(e))

    async def attempt_entry(self) -> tuple[TradeRecord, ButterflyCandidate] | None:
        """Full entry flow from eligibility checks through entry fill."""
        execution = self.config.execution
        if not (
            execution.record_paper_entry_inputs and execution.paper_trading
            and self.config.strategy.underlying == "SPX"
        ):
            return await self._attempt_entry(None)
        try:
            if self._paper_entry_writer is None:
                self._paper_entry_writer = PaperEntryWriter()
            capture = PaperEntryCycle(self._paper_entry_writer)
        except Exception:
            log.warning("paper_entry_capture_setup_failed")
            return await self._attempt_entry(None)
        interrupted = True
        try:
            result = await self._attempt_entry(capture)
            interrupted = False
            return result
        finally:
            self._paper_capture_safe(
                capture,
                "finish",
                lambda: capture.finish(interrupted=interrupted),
                force=True,
            )

    async def _attempt_entry(
        self, capture: PaperEntryCycle | None
    ) -> tuple[TradeRecord, ButterflyCandidate] | None:
        if (
            not self.config.execution.paper_trading
            and self.config.execution.live_test_date is not None
            and session_date() != self.config.execution.live_test_date
        ):
            return None
        # Time window check first — cheapest guard, avoids unnecessary API calls outside window
        if not time_in_window(
            self.config.entry.start_time,
            self.config.entry.end_time,
            self.config.entry.timezone,
        ):
            return None

        expiration = get_0dte_expiration()
        underlying = self.config.strategy.underlying
        execution = self.config.execution
        live = not execution.paper_trading
        live_walk = live and execution.entry_pricing == "mid_walk"
        if live and await self.decision_queries.entry_walk_admitted(underlying, expiration):
            return None

        # Fetch account balances for buying power checks (live trading only)
        buying_power: float | None = None
        if not self.config.execution.paper_trading:
            try:
                balances = await self.schwab.get_account_balances()
                buying_power = balances["buying_power"]
                log.info(
                    "account_balances_fetched",
                    buying_power=round(buying_power, 2),
                )
            except Exception as e:
                log.error("account_balance_fetch_failed", error=str(e))
                if self.config.risk.fail_safe_on_balance_error:
                    await self.decision_queries.log_event(
                        "entry_blocked",
                        {"reason": "balance_fetch_failed", "error": str(e)},
                        underlying=self.config.strategy.underlying,
                    )
                    return None

        # Risk check (includes buying power, daily/weekly loss, and consecutive loss checks)
        allowed, reason = await self.risk_engine.can_trade(buying_power=buying_power)
        if not allowed:
            await self.decision_queries.log_event(
                "entry_blocked",
                {"reason": reason},
                underlying=self.config.strategy.underlying,
            )
            log.info("entry_blocked", reason=reason)
            return None

        spot_symbol = SCHWAB_SPOT_SYMBOLS.get(underlying, f"${underlying}")
        chain_symbol = SCHWAB_CHAIN_SYMBOLS.get(underlying, underlying)

        if not await self._live_chain_snapshot_fresh(underlying, expiration):
            return None

        # Get initial spot price for chain scanning and VIX anchoring
        try:
            spot_price = await self.market_data.get_spot_price(spot_symbol)
        except Exception as e:
            log.error("spot_fetch_failed", error=str(e))
            return None

        # Previous close from daily_bars (official close, not last spot snapshot).
        # Direction depends on it, so a missing or stale close blocks the entry.
        previous_close = await self._previous_close(underlying, session_date())
        if previous_close is None:
            return None

        # Opening price for gap direction — first regular-session 1-min bar.
        # Stored spot snapshots can be stale at 09:30, so do not guess if
        # Schwab's intraday open is unavailable.
        session_open = await self._session_open_price()
        if session_open is None:
            await self.decision_queries.log_event(
                "entry_blocked",
                {"reason": "session_open_unavailable"},
                underlying=underlying,
            )
            log.info("entry_blocked", reason="session_open_unavailable")
            return None
        open_price = session_open

        log.info(
            "direction_inputs",
            open_price=round(open_price, 2),
            previous_close=round(previous_close, 2),
            spot_price=round(spot_price, 2),
            gap_pct=round((open_price - previous_close) / previous_close * 100, 3),
        )

        direction = None

        if self.gap_regime_filter:
            override, skip_reason = self.gap_regime_filter.apply(
                open_price, previous_close, self.regime
            )
            if skip_reason:
                await self.decision_queries.log_event(
                    "gap_regime_skip",
                    {"reason": skip_reason, "open": open_price},
                    underlying=underlying,
                )
                log.info("gap_regime_skip", reason=skip_reason)
                return None
            if override:
                direction = override
                log.info("gap_regime_override", direction=direction)

        if direction is None:
            # Determine direction once — bias filter or simple gap
            if self.config.entry.use_bias_filter:
                direction = await self._bias_direction(previous_close, spot_price)
                if direction is None:
                    await self.decision_queries.log_event(
                        "bias_filter_no_signal",
                        {"spot": spot_price},
                        underlying=underlying,
                    )
                    log.info("bias_filter_no_signal", spot=spot_price)
                    return None
            else:
                direction = self.direction_filter.get_direction(open_price, previous_close)

        # Fetch VIX for metrics or VIX selection method
        vix_price: float | None = None
        vix_ts: dt.datetime | None = None
        vix_available_at = None
        try:
            row = await self.chain_queries.db.pool.fetchrow(
                """
                SELECT ts, price
                FROM spot_prices
                WHERE underlying = '$VIX'
                ORDER BY ts DESC
                LIMIT 1
                """
            )
            if row:
                vix_ts = row["ts"]
                vix_price = float(row["price"])
                if capture is not None:
                    vix_available_at = self._paper_capture_safe(
                        capture, "vix_available_at", now_utc
                    )
                log.debug("vix_fetched", vix=round(vix_price, 2))
        except Exception as e:
            log.warning("vix_fetch_failed", error=str(e))

        vix_gate = (
            self.config.entry.strike_selection_method == "VIX"
            and bool(self.config.strategy.vix_width_buckets)
        )
        gate_checked_at = None
        if capture is not None and vix_gate:
            gate_checked_at = self._paper_capture_safe(
                capture, "vix_gate_checked_at", now_eastern
            )
        if capture is not None:
            self._paper_capture_safe(
                capture,
                "begin",
                lambda: capture.begin(
                    expiration, self.config, direction=direction, direction_spot=spot_price,
                    previous_close=previous_close, session_open=session_open, vix=vix_price,
                    vix_timestamp=vix_ts, vix_available_at=vix_available_at,
                    vix_gate_mode="pre_loop_once" if vix_gate else "not_required",
                    vix_gate_checked_at=gate_checked_at,
                ),
            )
        if vix_gate:
            if vix_price is None or vix_ts is None:
                if capture is not None:
                    self._paper_capture_safe(
                        capture,
                        "vix_unavailable",
                        lambda: setattr(capture, "outcome", "vix_unavailable"),
                    )
                await self.decision_queries.log_event(
                    "entry_blocked",
                    {"reason": "vix_unavailable"},
                    underlying=underlying,
                )
                log.info("entry_blocked", reason="vix_unavailable")
                return None

            vix_age_seconds = _age_seconds(vix_ts, gate_checked_at or now_eastern())
            if vix_age_seconds > self.config.entry.max_vix_age_seconds:
                if capture is not None:
                    self._paper_capture_safe(
                        capture,
                        "vix_stale",
                        lambda: setattr(capture, "outcome", "vix_stale"),
                    )
                await self.decision_queries.log_event(
                    "entry_blocked",
                    {
                        "reason": "vix_stale",
                        "vix_timestamp": vix_ts.isoformat(),
                        "vix_age_seconds": round(vix_age_seconds, 1),
                        "max_vix_age_seconds": self.config.entry.max_vix_age_seconds,
                    },
                    underlying=underlying,
                )
                log.info(
                    "entry_blocked",
                    reason="vix_stale",
                    vix_age_seconds=round(vix_age_seconds, 1),
                    max_vix_age_seconds=self.config.entry.max_vix_age_seconds,
                )
                return None

        # Entry retry loop. The `ask` rule re-scans the chain each attempt so strikes flex
        # with price movement, starting at the fly's composite ask and adding price_step
        # each retry. `mid_walk` locks the fly step 0 picked and walks its limit from mid
        # to ask, then holds at the ask until entry_walk_timeout_seconds.
        max_steps = execution.price_ladder_steps
        price_step = execution.price_ladder_step
        entry_rule = execution.entry_pricing
        walk = entry_rule == "mid_walk"
        max_attempts = (
            max(max_steps, execution.entry_walk_timeout_seconds
                // execution.entry_walk_interval_seconds)
            if walk else max_steps
        )
        walk_started = monotonic()
        walk_deadline: dt.datetime | None = None
        locked: ButterflyCandidate | None = None
        candidates_logged = False
        entry_attempts: list[dict[str, object]] = []

        for step in range(max_attempts):
            if walk and step > 0 and (
                monotonic() - walk_started >= execution.entry_walk_timeout_seconds
                or (walk_deadline is not None and now_eastern() >= walk_deadline)
            ):
                if capture is not None:
                    self._paper_capture_safe(
                        capture,
                        "entry_walk_timeout",
                        lambda: setattr(capture, "outcome", "entry_walk_timeout"),
                    )
                log.info("entry_walk_timeout", step=step)
                break
            evidence = None
            if capture is not None:
                evidence = self._paper_capture_safe(
                    capture, "next_attempt", lambda: capture.next_attempt(step)
                )
            if evidence is not None:
                self._paper_capture_safe(
                    capture,
                    "chain_fetch_started_at",
                    lambda: evidence.__setitem__("chain_fetch_started_at", now_utc()),
                )
            # Re-fetch chain + spot each attempt — market may have moved
            try:
                chain_data = await self.market_data.get_option_chain(chain_symbol, expiration)
                chain_fetched_at = now_eastern()
                if evidence is not None:
                    # Providers return fresh snapshots. The parser and selector read them only.
                    self._paper_capture_safe(
                        capture,
                        "chain_snapshot",
                        lambda: evidence.update(
                            raw_chain=chain_data,
                            chain_fetched_at=chain_fetched_at,
                            spot_fetch_started_at=now_utc(),
                        ),
                    )
                spot_price = await self.market_data.get_spot_price(spot_symbol)
                spot_fetched_at = now_eastern()
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "spot_snapshot",
                        lambda: evidence.update(
                            spot=spot_price,
                            spot_fetched_at=spot_fetched_at,
                            inputs_available_at=spot_fetched_at,
                        ),
                    )
            except Exception as e:
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "fetch_failed",
                        lambda: evidence.update(
                            reason=(
                                "chain_fetch_failed"
                                if evidence["chain_fetched_at"] is None
                                else "spot_fetch_failed"
                            ),
                            fetch_failed_at=now_utc(),
                        ),
                    )
                log.error("chain_fetch_failed", step=step, error=str(e))
                break

            self._schedule_entry_chain_capture(
                date=expiration,
                chain_fetched_at=chain_fetched_at,
                spot_fetched_at=spot_fetched_at,
                spot=spot_price,
                vix=vix_price,
                vix_timestamp=vix_ts,
                direction=direction,
                step=step,
                entry_pricing=entry_rule,
                chain_data=chain_data,
                underlying=underlying,
            )

            quotes = self._live_selectable_quotes(
                self._parse_chain_to_quotes(chain_data, expiration)
            )
            if not quotes:
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "empty_chain",
                        lambda: evidence.__setitem__("reason", "empty_chain"),
                    )
                log.warning("empty_chain", step=step)
                break

            selection_method = self.config.entry.strike_selection_method
            if (
                selection_method == "VIX"
                and self.config.strategy.vix_width_buckets
                and vix_price is None
            ):
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "attempt_vix_unavailable",
                        lambda: evidence.__setitem__("reason", "vix_unavailable"),
                    )
                    self._paper_capture_safe(
                        capture,
                        "outcome_vix_unavailable",
                        lambda: setattr(capture, "outcome", "vix_unavailable"),
                    )
                log.warning(
                    "vix_width_buckets configured but VIX unavailable — skipping entry"
                )
                return None

            if evidence is not None:
                self._paper_capture_safe(
                    capture,
                    "selector_inputs",
                    lambda: evidence.update(
                        selector_quotes=quotes,
                        selector_cutoff=now_utc(),
                    ),
                )
            selection = select_entry_candidate(
                quotes=quotes,
                spot=spot_price,
                direction=direction,
                vix=vix_price,
                config=self.config,
                asset=underlying,
            )
            if evidence is not None:
                self._paper_capture_safe(
                    capture,
                    "selected",
                    lambda: evidence.update(
                        selected=fly_snapshot(selection.candidate),
                        candidate_count=len(selection.candidates),
                        active_widths=selection.active_widths,
                        active_sigmas=selection.active_sigmas,
                    ),
                )
            candidates = list(selection.candidates)
            per_width_bests = list(selection.per_width_bests)
            best = selection.candidate
            effective_widths = list(selection.active_widths)
            sigmas = selection.active_sigmas

            if selection_method == "VIX" and best is not None and vix_price is not None:
                log.info(
                    "vix_center_selected",
                    vix=round(vix_price, 2),
                    width=best.wing_width,
                    center=best.center_strike,
                    rr=round(best.reward_risk, 2),
                )

            selection_parity_report: dict[str, object] | None = None
            if step == 0:
                selection_parity_report = await self._entry_selection_parity_report(
                    underlying=underlying,
                    expiration=expiration,
                    chain_fetched_at=chain_fetched_at,
                    spot_price=spot_price,
                    direction=direction,
                    vix_price=vix_price,
                    live_selection=selection,
                )
                await self.decision_queries.log_event(
                    "entry_selection_parity",
                    selection_parity_report,
                    underlying=underlying,
                )

            # Log candidates to DB on first scan only (avoid noise from retries)
            if not candidates_logged:
                candidates_logged = True
                butterfly_scans_total.labels(underlying=underlying).inc()
                butterfly_candidates_found.labels(underlying=underlying).set(len(candidates))
                scan_time = now_eastern()
                candidate_rows = [
                    {
                        "scan_time": scan_time,
                        "underlying": underlying,
                        "direction": c.direction,
                        "wing_width": c.wing_width,
                        "center_strike": c.center_strike,
                        "lower_strike": c.lower_strike,
                        "upper_strike": c.upper_strike,
                        "cost": c.cost,
                        "max_profit": c.max_profit,
                        "reward_risk": c.reward_risk,
                        "lower_be": c.lower_be,
                        "upper_be": c.upper_be,
                        "distance_from_spot": c.distance_from_spot,
                        "spot_price": c.spot_price,
                        "selected": False,
                    }
                    for c in candidates
                ]
                if best:
                    for row in candidate_rows:
                        if (
                            row["center_strike"] == best.center_strike
                            and row["wing_width"] == best.wing_width
                        ):
                            row["selected"] = True
                if candidate_rows:
                    await self.candidate_queries.bulk_insert(candidate_rows)

            if locked is not None:
                # Mid walk: price the step-0 fly from this chain; never re-pick mid-walk.
                best = _reprice_locked_fly(
                    locked, quotes, spot_price, match_symbols=live_walk,
                )
                if best is None:
                    if evidence is not None:
                        self._paper_capture_safe(
                            capture,
                            "locked_fly_unpriceable",
                            lambda: evidence.__setitem__("reason", "locked_fly_unpriceable"),
                        )
                    await self.decision_queries.log_event(
                        "entry_walk_fly_unpriceable",
                        {"step": step, "center": locked.center_strike,
                         "width": locked.wing_width},
                        underlying=underlying,
                    )
                    log.warning("entry_walk_fly_unpriceable", step=step)
                    break
            elif walk and best:
                locked = best

            if not best:
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "no_candidates",
                        lambda: evidence.__setitem__("reason", "no_candidates"),
                    )
                await self.decision_queries.log_event(
                    "no_candidates",
                    {"direction": direction, "spot": spot_price, "step": step},
                    underlying=underlying,
                )
                log.info("no_candidates", step=step, direction=direction)
                break

            max_entry_price = execution.cap_paper_entry_debit(
                self.config.strategy.max_cost_per_width[best.wing_width],
            )
            unconstrained_limit = entry_limit(
                entry_rule, step, best.cost, best.ask,
                ladder_step=price_step, walk_steps=max_steps,
            )
            limit_price = capped_entry_limit(
                unconstrained_limit,
                max_entry_price,
                underlying,
            )
            attempt_record = {
                "step": step,
                "limit": limit_price,
                "unconstrained_limit": unconstrained_limit,
                "max_entry_price": max_entry_price,
                "limit_was_capped": limit_price < unconstrained_limit,
                "entry_pricing": entry_rule,
                "locked": locked is not None and step > 0,
                "bid": _fly_bid(best),
                "mark": best.cost,
                "ask": best.ask,
                "center": best.center_strike,
                "width": best.wing_width,
                "reward_risk": best.reward_risk,
                "chain_fetched_at": chain_fetched_at.isoformat(),
                "spot_fetched_at": spot_fetched_at.isoformat(),
                "spot": spot_price,
                "vix_timestamp": vix_ts.isoformat() if vix_ts else None,
                "vix": vix_price,
                "active_widths": effective_widths,
                "active_sigmas": list(sigmas),
                "per_width_bests": [
                    {
                        "width": c.wing_width,
                        "center": c.center_strike,
                        "cost": c.cost,
                        "reward_risk": c.reward_risk,
                    }
                    for c in per_width_bests
                ],
                "selection_parity": selection_parity_report,
            }
            entry_attempts.append(attempt_record)
            log.debug(
                "entry_attempt",
                step=step,
                center=best.center_strike,
                width=best.wing_width,
                ask=best.ask,
                limit=limit_price,
                unconstrained_limit=unconstrained_limit,
                max_entry_price=max_entry_price,
            )

            # OrderManager refuses a live-test limit above live_test_max_debit without
            # sending anything, and every later step bids higher; stop here and say why.
            if (
                not execution.paper_trading
                and execution.live_test_date is not None
                and limit_price > execution.live_test_max_debit
            ):
                await self.decision_queries.log_event(
                    "entry_blocked_live_debit_cap",
                    {
                        "step": step,
                        "limit": limit_price,
                        "live_test_max_debit": execution.live_test_max_debit,
                        "mark": best.cost,
                        "ask": best.ask,
                        "center": best.center_strike,
                        "width": best.wing_width,
                    },
                    underlying=underlying,
                )
                log.info(
                    "entry_blocked_live_debit_cap",
                    step=step,
                    limit=limit_price,
                    live_test_max_debit=execution.live_test_max_debit,
                    width=best.wing_width,
                )
                break

            entry_lock: tuple[Any, str] | None = None
            if not self.config.execution.paper_trading:
                entry_lock = await self._acquire_entry_lock(underlying, expiration)
                if entry_lock is None:
                    return None

                try:
                    allowed, reason = await self.risk_engine.can_trade(
                        buying_power=buying_power
                    )
                except BaseException:
                    await self._release_entry_lock_quietly(entry_lock)
                    raise
                if not allowed:
                    await self._release_entry_lock(*entry_lock)
                    await self.decision_queries.log_event(
                        "entry_blocked",
                        {"reason": reason},
                        underlying=underlying,
                    )
                    log.info("entry_blocked", reason=reason)
                    return None

            try:
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "submitted",
                        lambda: evidence.update(
                            submitted=fly_snapshot(best),
                            limit=limit_price,
                            unconstrained_limit=unconstrained_limit,
                            max_entry_price=max_entry_price,
                            repricing_locked=locked is not None and step > 0,
                            submitted_at=now_utc(),
                        ),
                    )
                if entry_lock is not None and walk_deadline is None:
                    conn = entry_lock[0]
                    # The earlier read was advisory. Check again while holding the
                    # same lock that serializes entry submission and guarded shutdown.
                    if await self.decision_queries.entry_walk_admitted(
                        underlying, expiration, connection=conn,
                    ):
                        lock, entry_lock = entry_lock, None
                        await self._release_entry_lock(*lock)
                        return None
                if entry_lock is not None:
                    opened = now_eastern()
                    zone = ZoneInfo(self.config.entry.timezone)
                    end = dt.datetime.combine(
                        opened.astimezone(zone).date(),
                        dt.time.fromisoformat(self.config.entry.end_time),
                        tzinfo=zone,
                    )
                    start_time = dt.time.fromisoformat(self.config.entry.start_time)
                    if (
                        opened >= end or opened.astimezone(EASTERN).date() != expiration
                        or opened.astimezone(zone).time() < start_time
                    ):
                        raise EntryWalkStoppedError("entry window closed")
                    if live_walk and walk_deadline is None:
                        walk_started = monotonic()
                        duration = dt.timedelta(seconds=execution.entry_walk_timeout_seconds)
                        walk_deadline = min(end, opened + duration)
                        # This autocommit event is a one-way admission. No terminal
                        # write is needed to keep a restarted process from starting over.
                        await self.decision_queries.log_event(
                            "entry_walk_admitted",
                            {
                                "trade_date": expiration.isoformat(),
                                "admitted_at": opened.isoformat(),
                                "deadline": walk_deadline.isoformat(),
                                "symbols": [
                                    best.lower_symbol, best.center_symbol, best.upper_symbol,
                                ],
                            },
                            underlying=underlying, connection=entry_lock[0],
                        )

                    deadline = walk_deadline if walk_deadline is not None else end
                    lease = entry_lock[0]

                    def entry_can_submit() -> bool:
                        now = now_eastern()
                        return (
                            now < deadline
                            and now.astimezone(EASTERN).date() == expiration
                            and now.astimezone(zone).time() >= start_time
                            and (not live_walk or monotonic() - walk_started
                                 < execution.entry_walk_timeout_seconds)
                            and not lease.is_closed()
                        )

                    fill = await self.order_manager.execute_single_attempt(
                        best, limit_price,
                        wait_seconds=execution.entry_walk_interval_seconds if walk else None,
                        entry_can_submit=entry_can_submit,
                    )
                elif walk:
                    fill = await self.order_manager.execute_single_attempt(
                        best, limit_price, wait_seconds=execution.entry_walk_interval_seconds,
                    )
                else:
                    fill = await self.order_manager.execute_single_attempt(best, limit_price)
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "fill_result",
                        lambda: evidence.update(
                            reason="filled" if fill else "unfilled",
                            execution_returned_at=now_utc(),
                            fill={
                                key: fill[key]
                                for key in ("fill_price", "fill_price_before_fees", "fill_time")
                                if key in fill
                            }
                            if fill
                            else None,
                        ),
                    )
                if fill:
                    # Paper fill prices include modeled fees; the cap is on the debit.
                    fill_price = float(
                        fill.get("fill_price_before_fees", fill["fill_price"])
                    )
                    if not entry_fill_within_limit(
                        fill_price,
                        max_entry_price,
                    ):
                        log.error(
                            "entry_fill_above_strategy_limit",
                            fill_price=fill_price,
                            max_entry_price=max_entry_price,
                            width=best.wing_width,
                        )
                        if isinstance(self.order_manager.active_entry, ActiveEntry):
                            self.order_manager.active_entry.mark_unsafe(
                                f"Entry fill {fill_price:.4f} exceeds configured "
                                f"{best.wing_width}-wide maximum {max_entry_price:.4f}"
                            )
                        raise BrokerFillError(
                            f"Entry fill {fill_price:.4f} exceeds configured "
                            f"{best.wing_width}-wide maximum {max_entry_price:.4f}"
                        )
            except EntryWalkStoppedError as stop:
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "entry_walk_stopped",
                        lambda: evidence.__setitem__("reason", "entry_walk_stopped"),
                    )
                    self._paper_capture_safe(
                        capture,
                        "entry_walk_stopped_outcome",
                        lambda: setattr(capture, "outcome", "entry_walk_stopped"),
                    )
                if entry_lock is not None:
                    await self._release_entry_lock(*entry_lock)
                log.info("entry_walk_stopped", reason=str(stop), step=step)
                if walk_deadline is None:
                    return None
                break
            except BaseException as exc:  # cancellation too: a leaked lease keeps the lock
                if (
                    isinstance(self.order_manager.active_entry, ActiveEntry)
                    and isinstance(
                        exc,
                        (
                            AmbiguousOrderError,
                            BrokerFillError,
                            EntryOrderReplacedError,
                            IntentPersistenceError,
                            PartialFillError,
                            TerminalOrderError,
                        ),
                    )
                ):
                    self.order_manager.active_entry.mark_unsafe(str(exc))
                if entry_lock is not None:
                    await self._release_entry_lock_quietly(entry_lock)
                    entry_lock = None
                raise
            if fill:
                try:
                    trade_data = {
                        "underlying": underlying,
                        "trade_date": expiration,
                        "direction": direction,
                        "wing_width": best.wing_width,
                        "center_strike": best.center_strike,
                        "lower_strike": best.lower_strike,
                        "upper_strike": best.upper_strike,
                        "entry_price": fill["fill_price"],
                        "entry_time": fill["fill_time"],
                        "lower_symbol": best.lower_symbol,
                        "center_symbol": best.center_symbol,
                        "upper_symbol": best.upper_symbol,
                        "metadata": {
                            "selection_method": selection_method,
                            "entry_strategy": entry_strategy_snapshot(self.config),
                            "entry_spot": spot_price,
                            "entry_spot_timestamp": spot_fetched_at.isoformat(),
                            "prev_close": previous_close,
                            "vix": vix_price,
                            "vix_timestamp": vix_ts.isoformat() if vix_ts else None,
                            "selected_chain_snapshot_time": chain_fetched_at.isoformat(),
                            "active_widths": effective_widths,
                            "active_sigmas": list(sigmas),
                            "per_width_bests": [
                                {
                                    "width": c.wing_width,
                                    "center": c.center_strike,
                                    "cost": c.cost,
                                    "reward_risk": c.reward_risk,
                                }
                                for c in per_width_bests
                            ],
                            "entry_attempts": entry_attempts,
                            "selection_parity": selection_parity_report,
                            "broker_fill_evidence": fill.get("broker_fill_evidence"),
                            "entry_broker_fill_evidence": fill.get("broker_fill_evidence"),
                            **(
                                {
                                    "paper_fill_model": fill["paper_fill_model"],
                                    "entry_execution_diagnostics": fill[
                                        "execution_diagnostics"
                                    ],
                                }
                                if fill.get("paper_fill_model")
                                else {}
                            ),
                        },
                    }
                    trade_id = await self.trade_queries.insert_trade(trade_data)
                    if (
                        not self.config.execution.paper_trading
                        and fill.get("intent_id")
                        and self.order_manager.intent_queries is not None
                    ):
                        await self.order_manager.intent_queries.link_trade(
                            int(fill["intent_id"]),
                            trade_id,
                        )
                    await self.risk_engine.record_trade()
                except Exception as exc:
                    if isinstance(self.order_manager.active_entry, ActiveEntry):
                        self.order_manager.active_entry.mark_unsafe(
                            "broker fill was not fully persisted"
                        )
                    if entry_lock is not None:
                        await self._release_entry_lock_quietly(entry_lock)
                        entry_lock = None
                    raise AmbiguousOrderError(
                        "broker fill was not fully persisted"
                    ) from exc
                except BaseException:  # cancelled: startup reconciliation repairs the fill
                    if entry_lock is not None:
                        await self._release_entry_lock_quietly(entry_lock)
                        entry_lock = None
                    raise
                record = TradeRecord(
                    trade_id=trade_id,
                    trade_date=expiration,
                    direction=direction,
                    wing_width=best.wing_width,
                    center_strike=best.center_strike,
                    lower_strike=best.lower_strike,
                    upper_strike=best.upper_strike,
                    entry_price=fill["fill_price"],
                    entry_time=fill["fill_time"],
                    lower_symbol=best.lower_symbol,
                    center_symbol=best.center_symbol,
                    upper_symbol=best.upper_symbol,
                )
                # The fill is persisted: from here nothing may keep the record from
                # reaching entry_loop, which starts the position monitor.
                if entry_lock is not None:
                    await self._release_entry_lock_quietly(entry_lock, trade_id=trade_id)
                    entry_lock = None

                try:
                    trades_active.labels(underlying=underlying).inc()
                    daily_trade_count.labels(underlying=underlying).inc()

                    # Emit entry detail metrics for Grafana
                    entry_center_strike.labels(underlying=underlying).set(best.center_strike)
                    entry_wing_width.labels(underlying=underlying).set(best.wing_width)
                    entry_cost.labels(underlying=underlying).set(fill["fill_price"])
                    entry_max_profit.labels(underlying=underlying).set(best.max_profit)
                    entry_lower_be.labels(underlying=underlying).set(best.lower_be)
                    entry_upper_be.labels(underlying=underlying).set(best.upper_be)
                    if vix_price:
                        entry_vix.labels(underlying=underlying).set(vix_price)
                        entry_expected_move.labels(underlying=underlying).set(
                            _vix_expected_move(vix_price, spot_price)
                        )
                except Exception as e:
                    log.error("entry_metrics_failed_after_fill", trade_id=trade_id, error=str(e))

                # Secondary audit logging, chart rendering and Discord notification run
                # detached so position monitoring begins immediately after durable persistence.
                self._schedule_post_entry_reporting(
                    trade_id=trade_id,
                    underlying=underlying,
                    direction=direction,
                    expiration=expiration,
                    best=best,
                    fill=fill,
                    spot_price=spot_price,
                    previous_close=previous_close,
                    vix_price=vix_price,
                    selection_method=selection_method,
                    step=step,
                    entry_attempts=list(entry_attempts),
                    selection_parity_report=selection_parity_report,
                )

                log.info(
                    "trade_entered",
                    trade_id=trade_id,
                    center=best.center_strike,
                    step=step,
                )
                if evidence is not None:
                    self._paper_capture_safe(
                        capture,
                        "trade_id",
                        lambda: evidence.__setitem__("trade_id", trade_id),
                    )
                    self._paper_capture_safe(
                        capture,
                        "outcome_filled",
                        lambda: setattr(capture, "outcome", "filled"),
                    )
                return record, best

            if entry_lock is not None:
                await self._release_entry_lock(*entry_lock)

            await self.decision_queries.log_event(
                "entry_step_unfilled",
                {
                    "step": step,
                    "limit": limit_price,
                    "mark": best.cost,
                    "ask": best.ask,
                    "center": best.center_strike,
                    "width": best.wing_width,
                },
                underlying=underlying,
            )
            log.debug(
                "entry_step_unfilled",
                step=step,
                limit=limit_price,
                ask=best.ask,
                center=best.center_strike,
            )

        await self.decision_queries.log_event(
            "entry_exhausted",
            {
                "direction": direction,
                "entry_attempts": entry_attempts,
            },
            underlying=underlying,
        )
        log.warning("entry_exhausted", direction=direction)
        if capture is not None:
            self._paper_capture_safe(
                capture,
                "outcome_exhausted",
                lambda: setattr(capture, "outcome", "exhausted")
                if capture.outcome == "interrupted"
                else None,
            )
        return None

    async def _live_chain_snapshot_fresh(
        self, underlying: str, expiration: dt.date
    ) -> bool:
        if self.config.execution.paper_trading:
            return True

        max_age = self.config.entry.max_chain_snapshot_age_seconds
        if max_age <= 0:
            return True

        try:
            snapshot_time = await self.chain_queries.get_latest_snapshot_time(
                underlying,
                expiration,
            )
        except Exception as e:
            await self.decision_queries.log_event(
                "entry_blocked",
                {"reason": "chain_snapshot_check_failed", "error": str(e)},
                underlying=underlying,
            )
            log.error("entry_blocked", reason="chain_snapshot_check_failed", error=str(e))
            return False

        if snapshot_time is None:
            await self.decision_queries.log_event(
                "entry_blocked",
                {"reason": "chain_snapshot_unavailable"},
                underlying=underlying,
            )
            log.info("entry_blocked", reason="chain_snapshot_unavailable")
            return False

        age = _age_seconds(snapshot_time, now_eastern())
        if age > max_age:
            await self.decision_queries.log_event(
                "entry_blocked",
                {
                    "reason": "chain_snapshot_stale",
                    "snapshot_time": snapshot_time.isoformat(),
                    "age_seconds": round(age, 1),
                    "max_age_seconds": max_age,
                },
                underlying=underlying,
            )
            log.info(
                "entry_blocked",
                reason="chain_snapshot_stale",
                age_seconds=round(age, 1),
                max_age_seconds=max_age,
            )
            return False

        return True

    async def _previous_close(
        self, underlying: str, trade_date: dt.date
    ) -> float | None:
        """Return the previous trading day's close, or log a block and return None."""
        expected_date = previous_trading_day(trade_date)
        try:
            row = await self.chain_queries.db.pool.fetchrow(
                """
                SELECT date, close FROM daily_bars
                WHERE underlying = $1 AND date < $2
                ORDER BY date DESC LIMIT 1
                """,
                underlying,
                trade_date,
            )
        except Exception as e:
            await self.decision_queries.log_event(
                "entry_blocked",
                {"reason": "prev_close_unavailable", "error": str(e)},
                underlying=underlying,
            )
            log.error("entry_blocked", reason="prev_close_unavailable", error=str(e))
            return None

        if row is None or row["close"] is None:
            await self.decision_queries.log_event(
                "entry_blocked",
                {"reason": "prev_close_unavailable"},
                underlying=underlying,
            )
            log.info("entry_blocked", reason="prev_close_unavailable")
            return None

        if row["date"] != expected_date:
            await self.decision_queries.log_event(
                "entry_blocked",
                {
                    "reason": "prev_close_stale",
                    "prev_close_date": row["date"].isoformat(),
                    "expected_date": expected_date.isoformat(),
                },
                underlying=underlying,
            )
            log.info(
                "entry_blocked",
                reason="prev_close_stale",
                prev_close_date=row["date"].isoformat(),
                expected_date=expected_date.isoformat(),
            )
            return None

        return float(row["close"])

    async def _build_entry_chart_png(
        self,
        *,
        underlying: str,
        direction: str,
        best: ButterflyCandidate,
        fill: dict,
        spot_price: float,
    ) -> bytes | None:
        fill_time = fill.get("fill_time")
        if fill_time is None:
            return None
        try:
            spot_sym = SCHWAB_SPOT_SYMBOLS.get(underlying, f"${underlying}")
            candles = await self.market_data.get_intraday_bars(spot_sym, days_back=1)
            spec = ButterflyChartSpec(
                underlying=underlying,
                direction=direction,
                lower_strike=best.lower_strike,
                center_strike=best.center_strike,
                upper_strike=best.upper_strike,
                wing_width=best.wing_width,
                entry_price=fill["fill_price"],
                entry_time=fill_time,
                entry_spot=spot_price,
            )
            return await render_chart(
                build_entry_chart_png,
                spec,
                candles,
                start_time=self.config.entry.start_time,
                timezone=self.config.entry.timezone,
            )
        except Exception as e:
            log.warning("entry_chart_failed", error=str(e))
            return None

    async def _bias_direction(
        self, prev_close: float, entry_close: float
    ) -> Literal["CALL", "PUT"] | None:
        """Fetch today's 1-min bars from Schwab and run BiasScoreFilter."""

        try:
            underlying = self.config.strategy.underlying
            spot_sym = SCHWAB_SPOT_SYMBOLS.get(underlying, f"${underlying}")
            candles = await self.market_data.get_intraday_bars(spot_sym, days_back=1)
            bars: list[MinuteBar] = []
            for c in candles:
                ts_ms = c.get("datetime", 0)
                ts = dt.datetime.fromtimestamp(ts_ms / 1000, tz=dt.timezone.utc)
                bars.append(
                    MinuteBar(
                        ts=ts,
                        open=c.get("open", 0.0),
                        high=c.get("high", 0.0),
                        low=c.get("low", 0.0),
                        close=c.get("close", 0.0),
                        volume=int(c.get("volume", 0)),
                    )
                )
            return BiasScoreFilter().get_direction(bars, prev_close, entry_close)
        except Exception as e:
            log.warning("bias_filter_fallback", error=str(e))
            return self.direction_filter.get_direction(entry_close, prev_close)

    async def _session_open_price(self) -> float | None:
        """Fetch today's first regular-session open from Schwab intraday bars."""
        try:
            underlying = self.config.strategy.underlying
            spot_sym = SCHWAB_SPOT_SYMBOLS.get(underlying, f"${underlying}")
            candles = await self.market_data.get_intraday_bars(spot_sym, days_back=1)
            return _session_open_from_intraday_candles(candles, now_eastern().date())
        except Exception as e:
            log.warning("session_open_fetch_failed", error=str(e))
            return None

    async def _entry_selection_parity_report(
        self,
        *,
        underlying: str,
        expiration: dt.date,
        chain_fetched_at: dt.datetime,
        spot_price: float,
        direction: str,
        vix_price: float | None,
        live_selection: EntrySelectionResult,
    ) -> dict[str, object]:
        """Compare Schwab selection with the nearest DB collector snapshot."""
        at_utc = chain_fetched_at.astimezone(dt.timezone.utc)
        snapshot = await self.chain_queries.get_nearest_snapshot_chain(
            underlying,
            expiration,
            at_utc,
            max_lag_seconds=DB_SELECTION_PARITY_MAX_LAG_SECONDS,
        )
        if snapshot is None:
            return {
                "available": False,
                "reason": f"no_db_snapshot_within_{DB_SELECTION_PARITY_MAX_LAG_SECONDS}s",
            }

        db_quotes = self._live_selectable_quotes(
            rows_to_option_quotes(
                snapshot["rows"],
                underlying=underlying,
                expiration=expiration,
            )
        )
        if not db_quotes:
            return {"available": False, "reason": "empty_db_snapshot"}

        db_spot = snapshot["spot_price"] if snapshot["spot_price"] is not None else spot_price
        db_selection = select_entry_candidate(
            quotes=db_quotes,
            spot=db_spot,
            direction=direction,
            vix=vix_price,
            config=self.config,
            asset=underlying,
        )
        report = build_entry_selection_parity(
            live=live_selection,
            db=db_selection,
            snapshot_lag_seconds=snapshot["lag_seconds"],
            db_snapshot_time=snapshot["snapshot_time"].isoformat(),
            db_spot=db_spot,
            live_spot=spot_price,
            rr_target=self.config.strategy.rr_target,
        )
        report["available"] = True
        return report

    def _live_selectable_quotes(self, quotes: list[OptionQuote]) -> list[OptionQuote]:
        """Drop zero-bid legs when live trading has entry.live_require_leg_bids on."""
        if self.config.execution.paper_trading or not self.config.entry.live_require_leg_bids:
            return quotes
        return [quote for quote in quotes if quote.bid > 0]

    def _parse_chain_to_quotes(
        self, chain_data: dict, expiration: dt.date
    ) -> list[OptionQuote]:
        """Parse Schwab chain response into OptionQuote objects."""
        underlying = self.config.strategy.underlying
        execution = self.config.execution
        require_valid_quotes = not execution.paper_trading
        received_at = now_utc()
        return [
            OptionQuote(
                symbol=opt.get("symbol", ""),
                underlying=underlying,
                expiration=expiration,
                strike=strike,
                option_type=option_type,
                bid=opt.get("bid", 0),
                ask=opt.get("ask", 0),
                mark=opt.get("mark", 0),
                last=opt.get("last", 0),
                volume=opt.get("totalVolume", 0),
                open_interest=opt.get("openInterest", 0),
                iv=opt.get("volatility", 0),
                delta=opt.get("delta", 0),
                gamma=opt.get("gamma", 0),
                theta=opt.get("theta", 0),
                vega=opt.get("vega", 0),
            )
            for strike, option_type, opt in iter_chain_options(chain_data, expiration)
            if execution.live_test_date is None or valid_pilot_leg(
                opt, underlying, expiration, option_type, strike, received_at,
                execution.live_test_quote_max_age_seconds,
            )
            if not require_valid_quotes or valid_quote_prices(
                opt.get("bid"), opt.get("ask"), opt.get("mark")
            )
        ]
