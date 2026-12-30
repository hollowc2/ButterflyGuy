"""Position monitoring service — runs state machine on open positions."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import time
from collections.abc import Awaitable
from time import monotonic
from typing import Any, NamedTuple

from schwab_gateway_sdk.client import GatewayRateLimitError

from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.metrics import (
    clear_readiness,
    daily_pnl,
    position_mark_last_usable,
    position_mark_monitor_started,
    position_peak_value,
    position_pnl,
    position_value,
    set_readiness,
    trades_active,
    trades_total,
)
from butterfly_guy.core.time_utils import (
    EASTERN,
    MARKET_OPEN,
    get_0dte_expiration,
    is_market_open,
    is_trading_day,
    market_close_time,
    now_eastern,
    now_utc,
    session_date,
)
from butterfly_guy.data.chain_utils import (
    find_chain_contracts_by_symbol,
    iter_chain_options,
    valid_pilot_leg,
    valid_quote_prices,
)
from butterfly_guy.data.providers import (
    ChainObservation,
    CollectorMarketDataProvider,
    ContractTiming,
    DirectSchwabMarketDataProvider,
    GatewayAuthoritativeMarketDataProvider,
    GatewayMarketDataError,
    OmittedContract,
)
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote, TradeRecord
from butterfly_guy.data.schwab_client import (
    SCHWAB_CHAIN_SYMBOLS,
    SCHWAB_SPOT_SYMBOLS,
    BrokerStateUnknownError,
    SchwabClientWrapper,
    broker_error_summary,
)
from butterfly_guy.db.queries import (
    ChainQueries,
    DecisionQueries,
    MonitoringLegQueries,
    TentQueries,
    TradeQueries,
)
from butterfly_guy.execution.order_manager import (
    AmbiguousOrderError,
    BrokerFill,
    BrokerFillError,
    IntentPersistenceError,
    LiveSpread,
    OperatorExitTakeoverError,
    OrderManager,
    PartialFillError,
    TerminalOrderError,
    closes_exactly,
    operator_exit_evidence,
    parse_broker_fill,
    read_exit_broker_state,
)
from butterfly_guy.gateway_client.shadow import ShadowComparingMarketDataProvider
from butterfly_guy.notify import send_async as notify_telegram
from butterfly_guy.position.position_manager import (
    PositionManager,
    PositionQuotesUnavailableError,
    fly_settlement_value,
)
from butterfly_guy.position.profit_policy import effective_drawdown_threshold
from butterfly_guy.position.state_machine import ProfitStateMachine
from butterfly_guy.reports.live_performance import trade_pnl_dollars
from butterfly_guy.risk.risk_engine import RiskEngine
from butterfly_guy.services.chart_data import load_fly_marks
from butterfly_guy.services.notifier import DiscordNotifier
from butterfly_guy.services.position_data_diagnostics import (
    PositionQuoteShadow,
    held_leg_evidence,
)
from butterfly_guy.services.position_quote_recovery import HeldQuoteRecovery
from butterfly_guy.services.trade_chart import (
    ButterflyChartSpec,
    render_chart,
    summarize_exit_chart,
)
from butterfly_guy.strategy.exit_mark_parity import (
    DB_EXIT_PARITY_MAX_LAG_SECONDS,
    build_exit_mark_parity,
)

log = get_logger(__name__)
MARKET_DATA_FAILURE_THRESHOLD = 3
MARKET_DATA_RECOVERY_HOLD_SECONDS = 120.0
# Consecutive failures of one best-effort DB telemetry write before alerting.
TELEMETRY_FAILURE_THRESHOLD = 5
# Live: poll the broker for an operator's Schwab close every N monitor polls.
MANUAL_CLOSE_CHECK_POLLS = 5
# Repeat the alert while an operator exit handoff is not yet saved on its trade.
OPERATOR_EXIT_ALERT_REPEAT_SECONDS = 300.0
EXIT_FAILURE_ALERT_REPEAT_SECONDS = 300.0
# Alert once when an exit has gone this long without a step because broker state is unknown.
EXIT_STALL_ALERT_SECONDS = 30.0
# Saving a broker-filled exit: attempts of the guarded close, and the pause between them.
EXIT_PERSIST_ATTEMPTS = 3
EXIT_PERSIST_RETRY_SECONDS = 2.0
# Primary held-quotes rate-limit backoff (used only on XSP paper primary_held_quotes=True).
PRIMARY_HELD_QUOTES_429_BACKOFF_SECONDS = (10.0, 20.0, 30.0)
HELD_QUOTE_MAX_RECEIPT_AGE_SECONDS = 30.0
HELD_QUOTE_MAX_RECEIPT_FUTURE_SKEW_SECONDS = 5.0
HELD_QUOTE_MAX_EVENT_FUTURE_SKEW_SECONDS = 60.0
HELD_QUOTE_OMITTABLE_FLAGS = frozenset({"stale", "missing_event_timestamp"})
# The pinned gateway's quotes_v1 normalizer emits "crossed_market" with prices still
# crossed (it does not swap bid/ask like option_chain_v1), so crossed quotes are rejected.
HELD_QUOTE_USABLE_FLAGS = frozenset()


def _is_aware_datetime(value: object) -> bool:
    return (
        isinstance(value, dt.datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _json_finite_or_none(value: object) -> float | None:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    return None


async def _wait_for_retry_or_deadline(
    retry_at: float,
    *,
    trade_date: dt.date,
    outage_alert_at: float | None,
) -> bool:
    """Sleep until retry_at, market close, or the next outage reminder.

    Returns True when waking early before retry_at (caller must not call quotes_v1).
    """
    now_mono = monotonic()
    remaining_retry = retry_at - now_mono
    if remaining_retry <= 0:
        return False
    close_dt = dt.datetime.combine(trade_date, market_close_time(trade_date), tzinfo=EASTERN)
    remaining_close = max(0.0, (close_dt - now_eastern()).total_seconds())
    remaining = min(remaining_retry, remaining_close)
    woke_early = remaining_close < remaining_retry
    if outage_alert_at is not None:
        remaining_outage = max(0.0, outage_alert_at - now_mono)
        if remaining_outage < remaining:
            remaining = remaining_outage
            woke_early = True
    if remaining > 0:
        await asyncio.sleep(remaining)
    return woke_early


def _expected_xsp_held_symbols(
    trade: TradeRecord,
    candidate: ButterflyCandidate,
    expiration: dt.date,
) -> tuple[str, str, str] | None:
    """Return the exact 3 XSP OCC symbols if they match trade, candidate, and expiration."""
    if candidate.direction not in {"CALL", "PUT"}:
        return None
    symbols = tuple(
        getattr(trade, f"{name}_symbol") or getattr(candidate, f"{name}_symbol")
        for name in ("lower", "center", "upper")
    )
    if not all(symbols) or len(set(symbols)) != 3:
        return None
    expected = tuple(
        f"XSP   {expiration:%y%m%d}{candidate.direction[0]}"
        f"{round(getattr(candidate, f'{name}_strike') * 1000):08d}"
        for name in ("lower", "center", "upper")
    )
    return symbols if symbols == expected else None


def _parse_primary_held_quotes(
    response: Any,
    symbols: tuple[str, str, str],
    candidate: ButterflyCandidate,
    expiration: dt.date,
    *,
    evaluated_at: dt.datetime,
) -> tuple[dict[float, OptionQuote], ChainObservation]:
    """Map a PartialQuoteResponseV1 into held OptionQuotes using gateway staleness policy.

    Matches ``GatewayAuthoritativeMarketDataProvider._get_option_chain_observed``:
    quiet legs between 30s and ~300s remain usable when not marked ``stale`` by the
    gateway; missing legs, stale flags, missing timestamps, stale gateway receipts,
    non-finite/negative prices, ``bid > ask``, and unexpected flags are rejected.
    """
    by_symbol = {quote.symbol: quote for quote in response.quotes}
    if (
        len(response.quotes) != len(by_symbol)
        or set(by_symbol) | set(response.missing_symbols) != set(symbols)
    ):
        raise GatewayMarketDataError("gateway held quotes do not match requested symbols")

    quotes: dict[float, OptionQuote] = {}
    timings: dict[str, ContractTiming] = {}
    omitted: list[OmittedContract] = []
    latest_received_at: dt.datetime | None = None
    latest_event_at: dt.datetime | None = None
    max_age_seconds: float | None = None
    response_flags: set[str] = set()

    for name, symbol in zip(("lower", "center", "upper"), symbols, strict=True):
        strike = getattr(candidate, f"{name}_strike")
        quote = by_symbol.get(symbol)
        if quote is None:
            continue
        received_at = getattr(quote, "gateway_received_at", None)
        event_ts = getattr(quote, "event_timestamp", None)
        age_seconds = getattr(quote, "age_seconds", None)
        raw_flags = set(getattr(quote, "data_quality_flags", ()) or ())
        response_flags.update(raw_flags)
        fatal_flags = raw_flags - HELD_QUOTE_OMITTABLE_FLAGS - HELD_QUOTE_USABLE_FLAGS

        if _is_aware_datetime(received_at) and (
            latest_received_at is None or received_at > latest_received_at
        ):
            latest_received_at = received_at
        if _is_aware_datetime(event_ts) and (
            latest_event_at is None or event_ts > latest_event_at
        ):
            latest_event_at = event_ts
        valid_age = (
            isinstance(age_seconds, (int, float))
            and not isinstance(age_seconds, bool)
            and math.isfinite(age_seconds)
            and age_seconds >= 0
        )
        if valid_age:
            max_age_seconds = (
                float(age_seconds) if max_age_seconds is None
                else max(max_age_seconds, float(age_seconds))
            )

        receipt_fresh = (
            _is_aware_datetime(received_at)
            and -HELD_QUOTE_MAX_RECEIPT_FUTURE_SKEW_SECONDS
            <= (evaluated_at - received_at).total_seconds()
            <= HELD_QUOTE_MAX_RECEIPT_AGE_SECONDS
        )
        event_ts_valid = (
            _is_aware_datetime(event_ts)
            and (evaluated_at - event_ts).total_seconds()
            >= -HELD_QUOTE_MAX_EVENT_FUTURE_SKEW_SECONDS
        )
        valid_prices = valid_quote_prices(quote.bid, quote.ask, quote.mark)
        usable = (
            not fatal_flags
            and not quote.stale
            and not (raw_flags & HELD_QUOTE_OMITTABLE_FLAGS)
            and event_ts_valid
            and valid_age
            and receipt_fresh
            and valid_prices
        )
        if not usable:
            omit_flags = set(raw_flags)
            if not event_ts_valid or not valid_age:
                omit_flags.add("missing_event_timestamp")
            if not receipt_fresh:
                omit_flags.add("stale_gateway_receipt")
            if not valid_prices:
                omit_flags.add("invalid_prices")
            omitted.append(OmittedContract(
                symbol=symbol,
                option_type=candidate.direction,
                strike=strike,
                stale=bool(quote.stale or not receipt_fresh),
                age_seconds=float(age_seconds) if valid_age else None,
                flags=tuple(sorted(omit_flags)),
                event_timestamp=event_ts if _is_aware_datetime(event_ts) else None,
                bid=_json_finite_or_none(quote.bid),
                ask=_json_finite_or_none(quote.ask),
                mark=_json_finite_or_none(quote.mark),
            ))
            continue

        timings[symbol] = ContractTiming(
            event_timestamp=event_ts,
            age_seconds=float(age_seconds),
        )
        quotes[strike] = OptionQuote(
            symbol=symbol,
            underlying="XSP",
            expiration=expiration,
            strike=strike,
            option_type=candidate.direction,
            bid=float(quote.bid),
            ask=float(quote.ask),
            mark=float(quote.mark),
        )

    observation = ChainObservation(
        source="gateway_quotes_v1",
        event_timestamp=latest_event_at,
        gateway_received_at=latest_received_at,
        age_seconds=max_age_seconds,
        stale=any(item.stale for item in omitted) if omitted else False,
        data_quality_flags=tuple(sorted(response_flags)),
        contracts=timings,
        contracts_delivered=len(by_symbol),
        contracts_kept=len(timings),
        omitted=tuple(omitted),
    )
    return quotes, observation


class SettlementEvidenceError(RuntimeError):
    """Raised when an open trade cannot be valued safely after market close."""


class ExitPersistenceError(RuntimeError):
    """A broker-filled exit could not be saved: the DB trade is still OPEN."""


def _row_holds_exit(
    row: dict[str, Any], order_id: str, exit_reason: str, exit_time: dt.datetime,
    exit_price: float,
) -> bool:
    """True if a CLOSED trade row was closed by this very execution."""
    metadata = row.get("metadata")
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    return (
        bool(order_id.strip())  # no identity can never prove this execution saved it
        and row.get("status") == "CLOSED"
        and isinstance(metadata, dict)
        and metadata.get("exit_order_id") == order_id
        and row.get("exit_reason") == exit_reason
        and row.get("exit_time") == exit_time
        and row.get("exit_price") is not None
        # exit_price is NUMERIC(10,4): compare at the precision the row holds.
        and math.isclose(float(row["exit_price"]), exit_price, abs_tol=1e-4)
    )


class BrokerCashSettlement(NamedTuple):
    settlement_value: float
    settlement_spot: float | None
    processing_time: dt.datetime
    entry_net_amount: float
    settlement_net_amount: float
    net_pnl_dollars: float
    evidence: dict[str, object]


def _transaction_time(value: object) -> dt.datetime:
    if not isinstance(value, str) or not value:
        raise SettlementEvidenceError("cash-settlement transaction is missing its time")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SettlementEvidenceError("cash-settlement transaction has invalid time") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def broker_cash_settlement_from_transactions(
    transactions: list[dict[str, Any]],
    trade: TradeRecord,
) -> BrokerCashSettlement | None:
    """Return complete, validated cash-settlement evidence for one butterfly."""
    quantity = float(trade.quantity)
    symbols = (trade.lower_symbol, trade.center_symbol, trade.upper_symbol)
    if quantity <= 0 or not all(symbols) or len(set(symbols)) != 3:
        raise SettlementEvidenceError("trade is missing valid broker leg evidence")
    if trade.direction not in {"CALL", "PUT"}:
        raise SettlementEvidenceError("trade has an invalid option direction")

    expected = dict(zip(symbols, (quantity, -2 * quantity, quantity), strict=True))
    strikes = dict(
        zip(
            symbols,
            (trade.lower_strike, trade.center_strike, trade.upper_strike),
            strict=True,
        )
    )
    opening = dict.fromkeys(symbols, 0.0)
    closing = dict.fromkeys(symbols, 0.0)
    entry_net_amount = 0.0
    settlement_net_amount = 0.0
    closing_items: list[tuple[str, float, float]] = []
    closing_times: list[dt.datetime] = []
    evidence_transactions: list[dict[str, object]] = []

    for transaction in transactions:
        matching: list[tuple[str, str, float, float]] = []
        for item in transaction.get("transferItems") or []:
            symbol = str((item.get("instrument") or {}).get("symbol") or "")
            if symbol not in expected:
                continue
            try:
                effect = str(item["positionEffect"])
                amount = float(item["amount"])
                price = float(item["price"])
            except (KeyError, TypeError, ValueError) as exc:
                raise SettlementEvidenceError(
                    "cash-settlement transaction has incomplete leg evidence"
                ) from exc
            matching.append((symbol, effect, amount, price))

        if not matching:
            continue
        effects = {item[1] for item in matching}
        if len(effects) != 1 or effects.pop() not in {"OPENING", "CLOSING"}:
            raise SettlementEvidenceError(
                "cash-settlement transaction mixes opening and closing legs"
            )
        effect = matching[0][1]
        try:
            net_amount = float(transaction["netAmount"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SettlementEvidenceError(
                "cash-settlement transaction is missing its net amount"
            ) from exc
        transaction_time = _transaction_time(transaction.get("time"))
        target = opening if effect == "OPENING" else closing
        if effect == "OPENING":
            entry_net_amount += net_amount
        else:
            settlement_net_amount += net_amount
            closing_times.append(transaction_time)
        for symbol, _, amount, price in matching:
            target[symbol] += amount
            if effect == "CLOSING":
                closing_items.append((symbol, amount, price))
        evidence_transactions.append(
            {
                "type": transaction.get("type"),
                "time": transaction_time.isoformat(),
                "net_amount": net_amount,
                "items": [
                    {
                        "symbol": symbol,
                        "position_effect": item_effect,
                        "amount": amount,
                        "price": price,
                    }
                    for symbol, item_effect, amount, price in matching
                ],
            }
        )

    def matches(actual: dict[str, float], wanted: dict[str, float]) -> bool:
        return all(abs(actual[symbol] - wanted[symbol]) < 1e-9 for symbol in symbols)

    if not matches(opening, expected) or not matches(
        closing, {symbol: -amount for symbol, amount in expected.items()}
    ):
        return None
    if not closing_times or entry_net_amount >= 0:
        raise SettlementEvidenceError("cash-settlement cash flow contradicts a debit butterfly")

    settlement_value = sum(-amount * price for _, amount, price in closing_items) / quantity
    wing_width = (trade.upper_strike - trade.lower_strike) / 2
    if wing_width <= 0 or not -1e-9 <= settlement_value <= wing_width + 1e-9:
        raise SettlementEvidenceError("cash settlement is outside the butterfly payoff")
    spot_values = [
        strikes[symbol] - price if trade.direction == "PUT" else strikes[symbol] + price
        for symbol, _, price in closing_items
        if price > 0
    ]
    if spot_values and max(spot_values) - min(spot_values) > 0.02:
        raise SettlementEvidenceError("cash-settlement legs imply inconsistent index values")
    settlement_spot = round(sum(spot_values) / len(spot_values), 4) if spot_values else None
    net_pnl_dollars = entry_net_amount + settlement_net_amount
    return BrokerCashSettlement(
        settlement_value=round(settlement_value, 4),
        settlement_spot=settlement_spot,
        processing_time=max(closing_times),
        entry_net_amount=round(entry_net_amount, 2),
        settlement_net_amount=round(settlement_net_amount, 2),
        net_pnl_dollars=round(net_pnl_dollars, 2),
        evidence={"status": "SETTLED", "transactions": evidence_transactions},
    )


def broker_opening_net_from_transactions(
    transactions: list[dict[str, Any]], trade: TradeRecord,
) -> float | None:
    """Net cash (fees included) of the fly's opening transactions, or None.

    None unless the opening legs are exactly the fly and nothing has closed any leg.
    """
    quantity = float(trade.quantity)
    symbols = (trade.lower_symbol, trade.center_symbol, trade.upper_symbol)
    if quantity <= 0 or not all(symbols) or len(set(symbols)) != 3:
        return None
    expected = dict(zip(symbols, (quantity, -2 * quantity, quantity), strict=True))
    opening = dict.fromkeys(symbols, 0.0)
    net = 0.0
    for transaction in transactions:
        items = [
            item for item in transaction.get("transferItems") or []
            if str((item.get("instrument") or {}).get("symbol") or "") in expected
        ]
        if not items:
            continue
        try:
            if {str(item["positionEffect"]) for item in items} != {"OPENING"}:
                return None
            net += float(transaction["netAmount"])
            for item in items:
                opening[str(item["instrument"]["symbol"])] += float(item["amount"])
        except (KeyError, TypeError, ValueError):
            return None
    if any(abs(opening[s] - expected[s]) > 1e-9 for s in symbols) or net >= 0:
        return None
    return round(net, 2)


def _settlement_pending_alert_time(trade_date: dt.date) -> dt.datetime:
    """Return the next trading session's open after *trade_date*, in Eastern time."""
    day = trade_date + dt.timedelta(days=1)
    while not is_trading_day(day):
        day += dt.timedelta(days=1)
    return dt.datetime.combine(day, MARKET_OPEN, tzinfo=EASTERN)


def final_regular_session_close_from_candles(
    candles: list[dict],
    session_date: dt.date,
) -> tuple[dt.datetime, float] | None:
    """Return a valid observation from the final minute of the scheduled session."""
    close_at = dt.datetime.combine(session_date, market_close_time(session_date), tzinfo=EASTERN)
    closes: list[tuple[dt.datetime, float]] = []
    for candle in candles:
        try:
            ts = dt.datetime.fromtimestamp(candle["datetime"] / 1000, tz=dt.timezone.utc)
            ts = ts.astimezone(EASTERN)
            close = float(candle["close"])
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if close_at - dt.timedelta(minutes=1) <= ts <= close_at:
            if math.isfinite(close) and close > 0:
                closes.append((ts, close))

    if not closes:
        return None
    latest = max(ts for ts, _ in closes)
    values = {close for ts, close in closes if ts == latest}
    return (latest, values.pop()) if len(values) == 1 else None


# Research eligibility evidence (monitor-cadence plan, Amendment 2): which read path
# produced the held and post-exit quotes. Appended per monitor start, so a restart
# that changes the path stays visible.
MARKET_DATA_ACCESS_KEY = "market_data_access"


def market_data_access(provider: Any) -> dict[str, str]:
    """Classify the quote path; anything unrecognized is ``unknown``, never direct."""
    if isinstance(provider, GatewayAuthoritativeMarketDataProvider):
        mode = "gateway"
    elif isinstance(provider, (DirectSchwabMarketDataProvider, SchwabClientWrapper,
                               ShadowComparingMarketDataProvider)):
        mode = "direct"  # the shadow provider always returns its direct read
    else:
        mode = "unknown"
    return {"access_mode": mode, "provider": provider.__class__.__name__}


class PositionService:
    """Monitors open positions and manages exits via the profit state machine."""

    error_notifier: DiscordNotifier | None = None

    def __init__(
        self,
        config: AppConfig,
        schwab: SchwabClientWrapper,
        order_manager: OrderManager,
        risk_engine: RiskEngine,
        trade_queries: TradeQueries,
        decision_queries: DecisionQueries,
        chain_queries: ChainQueries,
        monitoring_leg_queries: MonitoringLegQueries | None,
        tent_queries: TentQueries,
        notifier: DiscordNotifier | None = None,
        market_data: CollectorMarketDataProvider | None = None,
        post_exit_market_data: GatewayAuthoritativeMarketDataProvider | None = None,
        error_notifier: DiscordNotifier | None = None,
    ) -> None:
        self.config = config
        self.schwab = schwab
        # Keep broker transactions on ``schwab`` while market-data reads use
        # the separately selected direct or gateway provider.
        self.market_data = market_data or schwab
        self.post_exit_market_data = post_exit_market_data
        self.order_manager = order_manager
        self.risk_engine = risk_engine
        self.trade_queries = trade_queries
        self.decision_queries = decision_queries
        self.chain_queries = chain_queries
        self.monitoring_leg_queries = monitoring_leg_queries
        self.tent_queries = tent_queries
        self.notifier = notifier
        self.error_notifier = error_notifier
        self.position_manager = PositionManager(
            config.strategy.underlying,
            config.profit_management,
        )
        self.state_machine = ProfitStateMachine(config.profit_management)
        self._last_profit_state: str | None = None
        self._last_persisted_peak: float = 0.0

    def _primary_held_quotes_enabled(self, provider: Any) -> bool:
        settings = getattr(self.config, "position_data", None)
        return (
            settings is not None
            and settings.primary_held_quotes is True
            and self.config.strategy.underlying == "XSP"
            and self.config.execution.paper_trading is True
            and callable(getattr(provider, "get_held_quotes_observed", None))
        )

    async def monitor_loop(
        self,
        trade: TradeRecord,
        candidate: ButterflyCandidate,
        recovered_peak: float | None = None,
        monitor_progress: Any = None,
    ) -> None:
        """Keep diagnostic tasks scoped to this position, including cancellation."""
        provider = getattr(self, "market_data", None)
        settings = getattr(self.config, "position_data", None)
        use_primary_held_quotes = self._primary_held_quotes_enabled(provider)
        shadow = None
        if (
            not use_primary_held_quotes
            and isinstance(provider, GatewayAuthoritativeMarketDataProvider)
            and settings is not None and settings.shadow_held_quotes is True
        ):
            shadow = PositionQuoteShadow(
                provider, self.decision_queries, settings,
                trade_id=trade.trade_id, underlying=self.config.strategy.underlying,
            )
        self._held_quote_shadow = shadow
        self._held_quote_recovery = (
            HeldQuoteRecovery(provider)
            if not use_primary_held_quotes
            and isinstance(provider, GatewayAuthoritativeMarketDataProvider)
            and settings is not None and settings.recover_held_quotes is True
            and self.config.strategy.underlying == "XSP"
            and self.config.execution.paper_trading is True else None
        )
        underlying = self.config.strategy.underlying
        position_mark_last_usable.labels(underlying=underlying).set(0)
        position_mark_monitor_started.labels(underlying=underlying).set(0)
        try:
            await self._monitor_loop(
                trade, candidate, recovered_peak, monitor_progress=monitor_progress
            )
        finally:
            position_mark_monitor_started.labels(underlying=underlying).set(0)
            if shadow is not None:
                await shadow.close()
            self._held_quote_shadow = None
            self._held_quote_recovery = None

    async def _send_recovery_ok(self, trade_id: int) -> None:
        text = (
            f"OK: position market data recovered for trade {trade_id}; "
            "valuation-dependent exits resumed."
        )
        await self._notify_incident(
            text, context="position_market_data_recovered",
            critical=self.config.execution.paper_trading is False,
        )

    async def _monitor_loop(
        self,
        trade: TradeRecord,
        candidate: ButterflyCandidate,
        recovered_peak: float | None = None,
        monitor_progress: Any = None,
    ) -> None:
        """Poll the position, evaluate the state machine and exit when it signals."""
        self.position_manager.reset(trade.entry_price, peak_value=recovered_peak)
        self._last_persisted_peak = (
            recovered_peak if (recovered_peak and recovered_peak > 0) else trade.entry_price
        )
        # A recovered peak is only persisted once it exceeds entry, so it restores
        # that the position was ever strictly above entry.
        self.state_machine.reset(
            ever_in_profit=recovered_peak is not None and recovered_peak > trade.entry_price
        )
        self._last_profit_state = None
        self._telemetry_trade_id = trade.trade_id
        self._telemetry_failures: dict[str, int] = {}
        self._telemetry_alerted: set[str] = set()
        self._background_tasks: set[asyncio.Task] = set()
        peak_write_pending = False
        poll_interval = self.config.position_data.poll_interval_seconds
        market_data = getattr(self, "market_data", None) or getattr(
            self, "schwab", None
        )
        use_primary_held_quotes = self._primary_held_quotes_enabled(market_data)
        monitor_poll_interval = (
            self.config.position_data.held_quotes_poll_interval_seconds
            if use_primary_held_quotes
            else poll_interval
        )

        log.info("position_monitor_started", trade_id=trade.trade_id)
        access = {
            **market_data_access(getattr(self, "market_data", None)),
            "monitor_started_at": now_utc().isoformat(),
            **({"position_quote_source": "quotes_v1"} if use_primary_held_quotes else {}),
        }
        # Background, so a slow DB cannot delay the first poll.
        access_task = asyncio.create_task(self._best_effort(
            "market_data_access_metadata",
            self.trade_queries.append_metadata_item(
                trade.trade_id, MARKET_DATA_ACCESS_KEY, access,
            ),
        ))
        self._background_tasks.add(access_task)
        access_task.add_done_callback(self._background_tasks.discard)

        exited = False
        market_data_failures = 0
        market_data_alerted = False
        # A flapping quote must read as one incident: the "unavailable" alert is
        # sent once, and "recovered" only after health has held for a while.
        incident_alerted = False
        recovery_ok_pending: float | None = None
        incident: tuple[float, float] | None = None
        market_data_failure_started_at: float | None = None
        next_outage_alert_seconds = 60.0
        last_recovery_status = "not_attempted"
        held_quote_rate_limit_streak = 0
        held_quote_retry_at: float | None = None
        last_failure_details: dict[str, object] | None = None
        last_held_legs: list[dict[str, Any]] = []
        # Live bot exits run normally until the operator acts on the fly in Schwab.
        # From then on the operator owns the exit: the bot sends no exit orders,
        # records its first exit signal for comparison and adopts the closing fill.
        # The handoff is persisted on the trade, so a restart never takes it back.
        live = self.config.execution.paper_trading is False
        operator_exit = trade.operator_exit
        if operator_exit:
            log.warning("operator_exit_restored", trade_id=trade.trade_id)
        unpersisted_operator_exit: str | None = None
        manual_exit_signal: dict[str, object] | None = None
        manual_close_problem: str | None = None
        manual_close_alerted = False
        # One exit attempt across interruptions: its first signal, and whether its stall
        # (broker state unknown, no step for EXIT_STALL_ALERT_SECONDS) was escalated.
        exit_attempt = trade.pending_exit
        exit_stall_alerted = False
        last_exit_failure_alert: float | None = None
        polls = 0
        valuation_watch_active = False
        mark_watch = position_mark_monitor_started.labels(
            underlying=self.config.strategy.underlying,
        )
        while is_market_open() and trade.trade_date == session_date() and not exited:
            manual_close_due = live and polls % MANUAL_CLOSE_CHECK_POLLS == 0
            polls += 1
            try:
                if unpersisted_operator_exit is not None and await self._persist_operator_exit(
                    trade, unpersisted_operator_exit
                ):
                    unpersisted_operator_exit = None
                if manual_close_due:
                    manual_fill, problem, operator_active = await self._manual_close_fill(trade)
                    if operator_active and not operator_exit:
                        operator_exit = True
                        manual_close_alerted = exit_stall_alerted = False
                        clear_readiness("broker_state_unknown")
                        clear_readiness("exit_blocked")
                        reason = "operator order on the fly's legs"
                        if not await self._announce_operator_exit(trade, reason):
                            unpersisted_operator_exit = reason
                    if manual_fill is not None:
                        # A broker fill is irreversible: never resubmit or re-adopt.
                        exited = True
                        clear_readiness("broker_state_unknown")
                        clear_readiness("manual_close_unresolved")
                        clear_readiness("exit_blocked")
                        if monitor_progress is not None:
                            monitor_progress.record_exit_progress(trade.trade_id)
                        await self._record_manual_close(
                            trade, manual_fill, manual_exit_signal, exit_attempt
                        )
                        continue
                    # Positions and orders update separately; alert only on a repeat.
                    if problem is not None and problem == manual_close_problem:
                        if not manual_close_alerted and not exit_stall_alerted:
                            manual_close_alerted = True
                            await self._alert_exit_reconciliation(trade, problem, operator_exit)
                    elif problem is None and manual_close_alerted:
                        manual_close_alerted = False
                        clear_readiness("broker_state_unknown")
                        clear_readiness("manual_close_unresolved")
                    manual_close_problem = problem

                # The mark watchdog covers valuation, including a blocked fetch,
                # and pauses while a confirmed exit is being executed or settled.
                if not valuation_watch_active:
                    mark_watch.set(time.time())
                    valuation_watch_active = True
                    if monitor_progress is not None:
                        monitor_progress.resume_valuation(trade.trade_id)
                # Honor an active primary held-quote Retry-After / backoff deadline without
                # issuing an early request, while still waking for market close or reminders.
                if (
                    use_primary_held_quotes
                    and held_quote_retry_at is not None
                    and monotonic() < held_quote_retry_at
                ):
                    if (
                        market_data_failure_started_at is not None
                        and last_failure_details is not None
                    ):
                        outage_seconds = round(monotonic() - market_data_failure_started_at, 1)
                        unavailable_after = MARKET_DATA_FAILURE_THRESHOLD * monitor_poll_interval
                        if not market_data_alerted and outage_seconds >= unavailable_after:
                            market_data_alerted = True
                            set_readiness("market_data_unavailable")
                            details = {**last_failure_details, "outage_seconds": outage_seconds}
                            log.error("position_market_data_unavailable", **details)
                            await self._best_effort(
                                "position_market_data_unavailable_event",
                                self.decision_queries.log_event(
                                    "position_market_data_unavailable",
                                    details,
                                    underlying=self.config.strategy.underlying,
                                ),
                            )
                            alert_text = (
                                f"WARNING: {self.config.strategy.underlying} position market data "
                                f"is unavailable for trade {trade.trade_id}; "
                                "valuation-dependent exits suspended; position remains OPEN. "
                                + "; ".join(
                                    f"{leg['strike']:g} {candidate.direction}: {leg['reason']}"
                                    + (f" (quote age {leg['age_seconds']:.0f}s)"
                                       if leg['age_seconds'] is not None else "")
                                    for leg in last_held_legs if leg["reason"] != "usable"
                                )
                            )
                            if not incident_alerted:
                                incident_alerted = True
                                await self._notify_incident(
                                    alert_text, context="position_market_data_unavailable",
                                    critical=self.config.execution.paper_trading is False,
                                )
                        elif market_data_alerted and outage_seconds >= next_outage_alert_seconds:
                            next_outage_alert_seconds = (outage_seconds // 300 + 1) * 300
                            escalation = {
                                **last_failure_details,
                                "outage_seconds": outage_seconds,
                                "targeted_recovery_status": "primary_held_quotes",
                            }
                            log.error("position_market_data_outage_prolonged", **escalation)
                            alert_text = (
                                f"WARNING: {self.config.strategy.underlying} trade "
                                f"{trade.trade_id}: valuation-dependent exits suspended "
                                f"for {outage_seconds:.0f}s; position remains OPEN. "
                                + "; ".join(
                                    f"{leg['strike']:g} {candidate.direction}: {leg['reason']}"
                                    + (f" (quote age {leg['age_seconds']:.0f}s)"
                                       if leg['age_seconds'] is not None else "")
                                    for leg in last_held_legs if leg["reason"] != "usable"
                                )
                                + ". Latest targeted recovery result: primary_held_quotes."
                            )
                            await self._best_effort(
                                "position_market_data_outage_prolonged_event",
                                asyncio.wait_for(self.decision_queries.log_event(
                                    "position_market_data_outage_prolonged", escalation,
                                    underlying=self.config.strategy.underlying,
                                ), timeout=3.0),
                            )
                            await self._notify_incident(
                                alert_text, context="position_market_data_outage_prolonged",
                                critical=self.config.execution.paper_trading is False,
                            )
                    outage_alert_at = (
                        market_data_failure_started_at
                        + (
                            next_outage_alert_seconds
                            if market_data_alerted
                            else MARKET_DATA_FAILURE_THRESHOLD * monitor_poll_interval
                        )
                        if market_data_failure_started_at is not None
                        else None
                    )
                    await _wait_for_retry_or_deadline(
                        held_quote_retry_at,
                        trade_date=trade.trade_date,
                        outage_alert_at=outage_alert_at,
                    )
                    continue

                # Fetch latest quotes or chain for position valuation
                expiration = get_0dte_expiration()
                observation = (
                    ChainObservation(source="gateway_quotes_v1")
                    if use_primary_held_quotes
                    else None
                )
                chain_data: dict = {}
                quotes: dict[float, OptionQuote] = {}
                recovery_evidence: dict = {}
                chain_failed = False
                try:
                    if use_primary_held_quotes:
                        held_symbols = _expected_xsp_held_symbols(trade, candidate, expiration)
                        if held_symbols is None:
                            raise GatewayMarketDataError(
                                "held XSP option symbols are unavailable or mismatched"
                            )
                        quote_response = await market_data.get_held_quotes_observed(held_symbols)
                        quotes, observation = _parse_primary_held_quotes(
                            quote_response,
                            held_symbols,
                            candidate,
                            expiration,
                            evaluated_at=now_eastern(),
                        )
                    else:
                        chain_symbol = SCHWAB_CHAIN_SYMBOLS.get(
                            self.config.strategy.underlying, self.config.strategy.underlying,
                        )
                        try:
                            if isinstance(market_data, GatewayAuthoritativeMarketDataProvider):
                                chain_data, observation = (
                                    await market_data.get_option_chain_observed(
                                        chain_symbol, expiration,
                                    )
                                )
                            else:
                                chain_data = await market_data.get_option_chain(
                                    chain_symbol, expiration,
                                )
                            quotes = self._extract_quotes(chain_data, expiration, candidate)
                        except Exception:
                            chain_failed = True
                            chain_data = {}
                            observation = None
                            # The same bounded exact-leg recovery can succeed when the chain
                            # itself fails, including a chain-scoped Schwab 429.
                            if self._held_quote_recovery is None:
                                raise
                            recovered, recovery_evidence = await self._held_quote_recovery.recover(
                                trade, candidate,
                            )
                            if recovery_evidence:
                                last_recovery_status = recovery_evidence["status"]
                                log.info("position_held_quote_recovery", **recovery_evidence)
                            if recovered is None:
                                raise
                            quotes = recovered
                        if self._held_quote_shadow is not None and not chain_failed:
                            self._held_quote_shadow.submit(
                                held_leg_evidence(trade, candidate, quotes, observation),
                                observation,
                                spot=_chain_spot_price(chain_data),
                            )
                        held_strikes = (
                            candidate.lower_strike, candidate.center_strike, candidate.upper_strike,
                        )
                        if self._held_quote_recovery is not None and any(
                            strike not in quotes for strike in held_strikes
                        ):
                            recovered, recovery_evidence = await self._held_quote_recovery.recover(
                                trade, candidate,
                            )
                            if recovery_evidence:
                                last_recovery_status = recovery_evidence["status"]
                                log.info("position_held_quote_recovery", **recovery_evidence)
                            if recovered is not None:
                                quotes = recovered
                    # Recovery is only proven after all held legs can be valued;
                    # a syntactically valid chain missing one leg remains unsafe.
                    pos_state = self.position_manager.update_position_value(
                        candidate, quotes
                    )
                    held_quote_rate_limit_streak = 0
                    held_quote_retry_at = None
                    last_failure_details = None
                    last_held_legs = []
                    position_mark_last_usable.labels(
                        underlying=self.config.strategy.underlying
                    ).set(time.time())
                    if monitor_progress is not None:
                        monitor_progress.record_usable_mark(trade.trade_id)
                except Exception as market_data_error:
                    await self._record_held_quote_recovery(recovery_evidence)
                    market_data_failures += 1
                    if recovery_ok_pending is not None and incident is not None:
                        # Failed again before the recovery held: same incident.
                        market_data_failure_started_at, next_outage_alert_seconds = incident
                        market_data_alerted = True
                    recovery_ok_pending = None
                    incident = None
                    if market_data_failure_started_at is None:
                        market_data_failure_started_at = monotonic()
                    held_legs = held_leg_evidence(
                        trade, candidate, quotes, observation,
                        chain_failed=not isinstance(
                            market_data_error, PositionQuotesUnavailableError,
                        ),
                        quote_source="quotes_v1" if use_primary_held_quotes else "chain",
                    )
                    if self._held_quote_shadow is not None:
                        self._held_quote_shadow.submit(held_legs, observation)
                    failure_details: dict[str, object] = {
                        "trade_id": trade.trade_id,
                        "consecutive_failures": market_data_failures,
                        "error": str(market_data_error),
                        "held_legs": held_legs,
                        "outage_seconds": round(
                            monotonic() - market_data_failure_started_at, 1,
                        ),
                        "chain_gateway_received_at": (
                            observation.gateway_received_at.isoformat()
                            if observation and observation.gateway_received_at else None
                        ),
                        "chain_age_seconds": observation.age_seconds if observation else None,
                        "chain_source": observation.source if observation else None,
                    }
                    if isinstance(market_data_error, PositionQuotesUnavailableError):
                        failure_details.update(
                            {
                                "missing_strikes": market_data_error.missing_strikes,
                                "last_known_value": market_data_error.last_known_value,
                                "last_known_value_is_stale": (
                                    market_data_error.last_known_value is not None
                                ),
                            }
                        )
                    sleep_seconds = monitor_poll_interval
                    if use_primary_held_quotes and isinstance(
                        market_data_error, GatewayRateLimitError
                    ):
                        held_quote_rate_limit_streak += 1
                        backoff_index = min(
                            held_quote_rate_limit_streak - 1,
                            len(PRIMARY_HELD_QUOTES_429_BACKOFF_SECONDS) - 1,
                        )
                        retry_after = float(market_data_error.retry_after_seconds or 0)
                        sleep_seconds = max(
                            monitor_poll_interval,
                            retry_after,
                            PRIMARY_HELD_QUOTES_429_BACKOFF_SECONDS[backoff_index],
                        )
                        held_quote_retry_at = monotonic() + sleep_seconds
                        failure_details["retry_after_seconds"] = (
                            market_data_error.retry_after_seconds
                        )
                        failure_details["backoff_seconds"] = sleep_seconds
                    last_failure_details = failure_details
                    last_held_legs = held_legs
                    if market_data_failures == 1:
                        log.warning("position_market_data_degraded", **failure_details)
                    if market_data_failures == MARKET_DATA_FAILURE_THRESHOLD:
                        set_readiness("market_data_unavailable")
                        log.error("position_market_data_unavailable", **failure_details)
                        if not market_data_alerted:
                            market_data_alerted = True
                            await self._best_effort(
                                "position_market_data_unavailable_event",
                                self.decision_queries.log_event(
                                    "position_market_data_unavailable",
                                    failure_details,
                                    underlying=self.config.strategy.underlying,
                                ),
                            )
                            alert_text = (
                                f"WARNING: {self.config.strategy.underlying} position market data "
                                f"is unavailable for trade {trade.trade_id}; "
                                "valuation-dependent exits suspended; position remains OPEN. "
                                + "; ".join(
                                    f"{leg['strike']:g} {candidate.direction}: {leg['reason']}"
                                    + (f" (quote age {leg['age_seconds']:.0f}s)"
                                       if leg['age_seconds'] is not None else "")
                                    for leg in held_legs if leg["reason"] != "usable"
                                )
                            )
                            if not incident_alerted:
                                incident_alerted = True
                                await self._notify_incident(
                                    alert_text, context="position_market_data_unavailable",
                                    critical=self.config.execution.paper_trading is False,
                                )
                    if (market_data_alerted
                            and failure_details["outage_seconds"] >= next_outage_alert_seconds):
                        # One reminder per poll; skip missed intervals rather than burst.
                        outage_seconds = failure_details["outage_seconds"]
                        next_outage_alert_seconds = (outage_seconds // 300 + 1) * 300
                        recovery_status = (
                            "primary_held_quotes" if use_primary_held_quotes
                            else last_recovery_status if self._held_quote_recovery is not None
                            else "disabled"
                        )
                        escalation = {
                            **failure_details, "targeted_recovery_status": recovery_status,
                        }
                        log.error("position_market_data_outage_prolonged", **escalation)
                        alert_text = (
                            f"WARNING: {self.config.strategy.underlying} trade {trade.trade_id}: "
                            f"valuation-dependent exits suspended for {outage_seconds:.0f}s; "
                            "position remains OPEN. "
                            + "; ".join(
                                f"{leg['strike']:g} {candidate.direction}: {leg['reason']}"
                                + (f" (quote age {leg['age_seconds']:.0f}s)"
                                   if leg["age_seconds"] is not None else "")
                                for leg in held_legs if leg["reason"] != "usable"
                            )
                            + f". Latest targeted recovery result: {recovery_status}."
                        )
                        await self._best_effort(
                            "position_market_data_outage_prolonged_event",
                            asyncio.wait_for(self.decision_queries.log_event(
                                "position_market_data_outage_prolonged", escalation,
                                underlying=self.config.strategy.underlying,
                            ), timeout=3.0),
                        )
                        await self._notify_incident(
                            alert_text, context="position_market_data_outage_prolonged",
                            critical=self.config.execution.paper_trading is False,
                        )
                    if (
                        use_primary_held_quotes
                        and held_quote_retry_at is not None
                        and monotonic() < held_quote_retry_at
                    ):
                        outage_alert_at = (
                            market_data_failure_started_at
                            + (
                                next_outage_alert_seconds
                                if market_data_alerted
                                else MARKET_DATA_FAILURE_THRESHOLD * monitor_poll_interval
                            )
                            if market_data_failure_started_at is not None
                            else None
                        )
                        await _wait_for_retry_or_deadline(
                            held_quote_retry_at,
                            trade_date=trade.trade_date,
                            outage_alert_at=outage_alert_at,
                        )
                    else:
                        await asyncio.sleep(sleep_seconds)
                    continue

                if market_data_failures:
                    outage_seconds = round(monotonic() - market_data_failure_started_at, 1)
                    clear_readiness("market_data_unavailable")
                    await self._best_effort(
                        "position_market_data_recovered_event",
                        self.decision_queries.log_event(
                            "position_market_data_recovered",
                            {
                                "trade_id": trade.trade_id,
                                "consecutive_failures": market_data_failures,
                                "outage_seconds": outage_seconds,
                            },
                            underlying=self.config.strategy.underlying,
                        ),
                    )
                    log.info(
                        "position_market_data_recovered",
                        trade_id=trade.trade_id,
                        consecutive_failures=market_data_failures,
                        outage_seconds=outage_seconds,
                    )
                    if market_data_alerted:
                        recovery_ok_pending = monotonic()
                        incident = (market_data_failure_started_at, next_outage_alert_seconds)
                    market_data_failures = 0
                    market_data_alerted = False
                    market_data_failure_started_at = None
                    next_outage_alert_seconds = 60.0
                    last_recovery_status = "not_attempted"
                if recovery_ok_pending is not None and (
                    monotonic() - recovery_ok_pending >= MARKET_DATA_RECOVERY_HOLD_SECONDS
                ):
                    await self._send_recovery_ok(trade.trade_id)
                    recovery_ok_pending = None
                    incident = None
                    incident_alerted = False
                chain_fetched_at = now_eastern()

                if trade.entry_time is not None:
                    pos_state.position_age_minutes = max(
                        0.0,
                        (chain_fetched_at - trade.entry_time.astimezone(EASTERN)).total_seconds()
                        / 60.0,
                    )

                # Value -> evaluate -> act -> record: DB telemetry is written only
                # after the exit decision has been acted on, and it never raises.
                signal = self.state_machine.evaluate(pos_state)
                current_profit_state = self.state_machine.state.name
                trigger_quote_task: asyncio.Task[None] | None = None
                monitoring_quotes_recorded = False

                if signal and operator_exit:
                    if manual_exit_signal is None:
                        manual_exit_signal = {
                            "reason": signal.reason,
                            "urgency": signal.urgency,
                            "signal_time": now_eastern().isoformat(),
                            "mark_at_signal": pos_state.current_value,
                            "peak_value": pos_state.peak_value,
                        }
                        log.warning(
                            "manual_exit_signal_suppressed",
                            trade_id=trade.trade_id,
                            **manual_exit_signal,
                        )
                        await self._best_effort(
                            "manual_exit_signal_event",
                            self.decision_queries.log_event(
                                "manual_exit_signal_suppressed",
                                {"trade_id": trade.trade_id, **manual_exit_signal},
                                underlying=self.config.strategy.underlying,
                            ),
                        )
                        if self.notifier:
                            await self._best_effort(
                                "manual_exit_signal_notify",
                                self.notifier.notify_text(
                                    f"Trade {trade.trade_id}: bot exit signal "
                                    f"{signal.reason} at mark {pos_state.current_value:.2f}. "
                                    "You own this exit: no bot order sent."
                                ),
                            )
                elif signal:
                    mark_watch.set(0)
                    valuation_watch_active = False
                    if monitor_progress is not None:
                        monitor_progress.record_exit_progress(trade.trade_id)
                    log.info(
                        "exit_signal",
                        reason=signal.reason,
                        urgency=signal.urgency,
                        value=pos_state.current_value,
                    )

                    # Persist the pending exit while the exit order works, so a slow
                    # or failing DB cannot delay the broker write. An interrupted exit keeps
                    # its first signal: that is when the decision to exit was made.
                    exit_attempt = exit_attempt or {
                        "reason": signal.reason,
                        "urgency": signal.urgency,
                        "signal_time": now_eastern().isoformat(),
                        "mark_at_signal": pos_state.current_value,
                        "pricing_rule": self.config.execution.exit_pricing,
                    }
                    pending_exit_task = asyncio.create_task(
                        self._best_effort(
                            "pending_exit_metadata",
                            self.trade_queries.merge_metadata(
                                trade.trade_id, {"pending_exit": exit_attempt},
                            ),
                        )
                    )
                    # Keep a reference so the task survives an execute_exit error.
                    self._background_tasks.add(pending_exit_task)
                    pending_exit_task.add_done_callback(self._background_tasks.discard)

                    if self.monitoring_leg_queries is not None:
                        trigger_quote_task = asyncio.create_task(
                            self._record_monitoring_leg_quotes(
                                trade=trade,
                                candidate=candidate,
                                expiration=expiration,
                                quotes=quotes,
                                ts=chain_fetched_at,
                                pos_state=pos_state,
                                spot_price=_chain_spot_price(chain_data),
                            )
                        )
                        self._background_tasks.add(trigger_quote_task)
                        trigger_quote_task.add_done_callback(self._background_tasks.discard)
                        monitoring_quotes_recorded = True

                    try:
                        exit_kwargs: dict[str, Any] = {
                            "exit_reason": signal.reason,
                            "trade_id": trade.trade_id,
                            "entry_time": trade.entry_time,
                        }
                        if monitor_progress is not None:
                            exit_kwargs["on_progress"] = (
                                lambda: monitor_progress.record_exit_progress(trade.trade_id)
                            )
                        if (
                            use_primary_held_quotes
                            and self.config.execution.paper_trading
                            and self.config.execution.paper_min_oi_per_leg == 0
                        ):
                            lo_q = quotes[candidate.lower_strike]
                            ce_q = quotes[candidate.center_strike]
                            up_q = quotes[candidate.upper_strike]
                            exit_kwargs["paper_spread"] = LiveSpread(
                                bid=lo_q.bid + up_q.bid - 2 * ce_q.ask,
                                mark=lo_q.mark + up_q.mark - 2 * ce_q.mark,
                                ask=lo_q.ask + up_q.ask - 2 * ce_q.bid,
                            )
                        fill = await self.order_manager.execute_exit(
                            candidate,
                            pos_state.current_value,
                            trade.quantity,
                            **exit_kwargs,
                        )
                    except BrokerStateUnknownError as unknown:
                        if monitor_progress is not None:
                            monitor_progress.record_exit_progress(trade.trade_id)
                        # Order state is uncertain. The bot keeps the exit and resumes the
                        # same walk. A stall the broker check can miss between attempts is
                        # escalated here once.
                        await pending_exit_task
                        if trigger_quote_task is not None:
                            await trigger_quote_task
                        log.warning(
                            "exit_blocked_broker_state_unknown",
                            trade_id=trade.trade_id, error=str(unknown),
                        )
                        if (
                            not exit_stall_alerted
                            and self.order_manager.exit_stalled_seconds(trade.trade_id)
                            >= EXIT_STALL_ALERT_SECONDS
                        ):
                            exit_stall_alerted = True
                            await self._alert_exit_stalled(trade, str(unknown))
                        await asyncio.sleep(poll_interval)
                        continue
                    except OperatorExitTakeoverError as takeover:
                        if monitor_progress is not None:
                            monitor_progress.record_exit_progress(trade.trade_id)
                        await pending_exit_task
                        if trigger_quote_task is not None:
                            await trigger_quote_task
                        if exit_stall_alerted:
                            exit_stall_alerted = False
                            clear_readiness("exit_blocked")
                        operator_exit = True
                        manual_close_alerted = False
                        clear_readiness("broker_state_unknown")
                        manual_exit_signal = {
                            "reason": signal.reason,
                            "urgency": signal.urgency,
                            "signal_time": now_eastern().isoformat(),
                            "mark_at_signal": pos_state.current_value,
                            "peak_value": pos_state.peak_value,
                        }
                        if not await self._announce_operator_exit(trade, str(takeover)):
                            unpersisted_operator_exit = str(takeover)
                        polls = 0  # look for the operator's fill on the next poll
                        await asyncio.sleep(poll_interval)
                        continue
                    except TerminalOrderError as terminal:
                        if monitor_progress is not None:
                            monitor_progress.record_exit_progress(trade.trade_id)
                        # Schwab refuses or expires exit orders once 0DTE trading ends; no
                        # order is working, and the fly now cash-settles. Only after close.
                        if is_market_open():
                            raise
                        await pending_exit_task
                        if trigger_quote_task is not None:
                            await trigger_quote_task
                        log.warning(
                            "exit_rejected_after_close_settling",
                            trade_id=trade.trade_id, status=terminal.status,
                        )
                        continue
                    if monitor_progress is not None:
                        monitor_progress.record_exit_progress(trade.trade_id)
                    await pending_exit_task
                    if trigger_quote_task is not None:
                        await trigger_quote_task

                    parity_ok, exit_mark_parity = await self._best_effort(
                        "exit_mark_parity_report",
                        self._exit_mark_parity_report(
                            candidate=candidate,
                            quotes=quotes,
                            pos_state=pos_state,
                            exit_reason=signal.reason,
                            chain_fetched_at=chain_fetched_at,
                        ),
                    )
                    if not parity_ok:
                        exit_mark_parity = {"status": "unavailable"}
                    exit_mark_parity["trade_id"] = trade.trade_id
                    await self._best_effort(
                        "exit_mark_parity_event",
                        self.decision_queries.log_event(
                            "exit_mark_parity",
                            exit_mark_parity,
                            underlying=self.config.strategy.underlying,
                        ),
                    )

                    await self._best_effort(
                        "exit_signal_fired_event",
                        self.decision_queries.log_event("exit_signal_fired", {
                            "trade_id": trade.trade_id,
                            "reason": signal.reason,
                            "urgency": signal.urgency,
                            "mark_value": pos_state.current_value,
                            "peak_value": pos_state.peak_value,
                            "drawdown_pct": round(pos_state.drawdown_from_peak * 100, 1),
                            "regime": pos_state.time_regime,
                            "entry_price": pos_state.entry_price,
                            "exit_mark_parity": exit_mark_parity,
                            "signal_time": exit_attempt.get("signal_time"),
                            "original_signal_time_unknown": exit_attempt.get(
                                "original_signal_time_unknown", False
                            ),
                        }, underlying=self.config.strategy.underlying),
                    )

                    if fill is None:
                        # Exit order failed — keep position OPEN and retry next iteration
                        log.error(
                            "exit_order_failed_retrying",
                            trade_id=trade.trade_id,
                            reason=signal.reason,
                            current_value=pos_state.current_value,
                        )
                        await self._best_effort(
                            "exit_order_failed_event",
                            self.decision_queries.log_event("exit_order_failed", {
                                "trade_id": trade.trade_id,
                                "reason": signal.reason,
                                "current_value": pos_state.current_value,
                            }, underlying=self.config.strategy.underlying),
                        )
                        now = time.monotonic()
                        if (
                            last_exit_failure_alert is None
                            or now - last_exit_failure_alert >= EXIT_FAILURE_ALERT_REPEAT_SECONDS
                        ):
                            last_exit_failure_alert = now
                            await self._notify_incident(
                                f"WARNING: EXIT ORDER FAILED for trade {trade.trade_id} "
                                f"({signal.reason}). Position still OPEN in Schwab. Retrying.",
                                context="exit_order_failed", critical=live,
                            )
                        # Do NOT set exited=True — loop continues and retries on next signal
                    else:
                        exit_price = fill["fill_price"]
                        exit_time = fill["fill_time"]
                        pnl = exit_price - trade.entry_price
                        exit_ladder_steps = fill.get("ladder_steps", [])

                        # A broker fill is irreversible: never submit another exit,
                        # even if local persistence or secondary work fails.
                        exited = True
                        clear_readiness("broker_state_unknown")
                        clear_readiness("manual_close_unresolved")
                        clear_readiness("exit_blocked")
                        await self._close_filled_trade(
                            trade,
                            exit_price,
                            exit_time,
                            signal.reason,
                            pnl,
                            pos_state.peak_value,
                            order_id=str(fill.get("order_id") or ""),
                            metadata={
                                "pending_exit": exit_attempt,
                                "exit_ladder_steps": exit_ladder_steps,
                                "exit_signal_reason": signal.reason,
                                "exit_mark_at_signal": pos_state.current_value,
                                "exit_mark_parity": exit_mark_parity,
                                "broker_fill_evidence": fill.get("broker_fill_evidence"),
                                "exit_broker_fill_evidence": fill.get("broker_fill_evidence"),
                                "exit_secondary_work_pending": True,
                                **(
                                    {
                                        "paper_fill_model": fill["paper_fill_model"],
                                        "exit_execution_diagnostics": fill[
                                            "execution_diagnostics"
                                        ],
                                    }
                                    if fill.get("paper_fill_model")
                                    else {}
                                ),
                            },
                        )

                        await self._record_exit_metrics(pnl, trade)

                        await self.decision_queries.log_event("trade_exited", {
                            "trade_id": trade.trade_id,
                            "exit_reason": signal.reason,
                            "entry_price": trade.entry_price,
                            "mark_at_signal": pos_state.current_value,
                            "spread_bid": fill.get("spread_bid"),
                            "spread_mark": fill.get("spread_mark"),
                            "spread_ask": fill.get("spread_ask"),
                            "fill_price": exit_price,
                            "pnl": pnl,
                            "peak_value": pos_state.peak_value,
                            "peak_bid": pos_state.peak_bid,
                            "bid_to_mark_at_exit": pos_state.bid_to_mark_ratio,
                            "forced": fill.get("forced", False),
                        }, underlying=self.config.strategy.underlying)
                        await self.decision_queries.log_event("exit_ladder_trace", {
                            "trade_id": trade.trade_id,
                            "exit_reason": signal.reason,
                            "entry_price": trade.entry_price,
                            "fill_price": exit_price,
                            "peak_value": pos_state.peak_value,
                            "exit_ladder_steps": exit_ladder_steps,
                            "forced": fill.get("forced", False),
                            "exit_mark_parity": exit_mark_parity,
                        }, underlying=self.config.strategy.underlying)

                        # Discord delivery is queued atomically by close_trade and
                        # consumed independently, including after process restart.
                        await self.trade_queries.merge_metadata(
                            trade.trade_id, {"exit_secondary_work_pending": False}
                        )

                        log.info(
                            "trade_exited",
                            trade_id=trade.trade_id,
                            pnl=pnl,
                            reason=signal.reason,
                        )

                await self._record_held_quote_recovery(recovery_evidence)
                if self.monitoring_leg_queries is not None and not monitoring_quotes_recorded:
                    await self._record_monitoring_leg_quotes(
                        trade=trade,
                        candidate=candidate,
                        expiration=expiration,
                        quotes=quotes,
                        ts=chain_fetched_at,
                        pos_state=pos_state,
                        spot_price=_chain_spot_price(chain_data),
                    )

                if pos_state.peak_update_rejected:
                    await self._best_effort(
                        "peak_update_rejected_event",
                        self.decision_queries.log_event(
                            "peak_update_rejected",
                            {
                                "trade_id": trade.trade_id,
                                "reason": pos_state.peak_rejection_reason,
                                "raw_mark": pos_state.current_value,
                                "accepted_peak": pos_state.peak_value,
                                "pending_peak": pos_state.pending_peak_value,
                                "pending_confirmation_count": (
                                    pos_state.pending_peak_confirmation_count
                                ),
                                "spread_bid": pos_state.spread_bid,
                                "spread_ask": pos_state.spread_ask,
                                "bid_to_mark_ratio": pos_state.bid_to_mark_ratio,
                                "max_leg_spread_to_mark_ratio": (
                                    pos_state.max_leg_spread_to_mark_ratio
                                ),
                                "max_leg_spread_abs": pos_state.max_leg_spread_abs,
                            },
                            underlying=self.config.strategy.underlying,
                        ),
                    )

                # Persist new peak to DB so it survives a restart. The in-memory
                # peak advances regardless; a failed write is retried next poll.
                if pos_state.peak_value > self._last_persisted_peak:
                    self._last_persisted_peak = pos_state.peak_value
                    peak_write_pending = True
                if peak_write_pending:
                    peak_written, _ = await self._best_effort(
                        "update_peak_value",
                        self.trade_queries.update_peak_value(
                            trade.trade_id, self._last_persisted_peak
                        ),
                    )
                    peak_write_pending = not peak_written

                # Persist tent boundaries for Grafana visualization
                await self._best_effort(
                    "tent_insert",
                    self.tent_queries.insert(
                        ts=now_eastern(),
                        underlying=self.config.strategy.underlying,
                        lower_tent=pos_state.lower_tent,
                        upper_tent=pos_state.upper_tent,
                    ),
                )

                # Log profit state transitions
                if current_profit_state != self._last_profit_state:
                    await self._best_effort(
                        "profit_state_transition_event",
                        self.decision_queries.log_event("profit_state_transition", {
                            "trade_id": trade.trade_id,
                            "from": self._last_profit_state,
                            "to": current_profit_state,
                            "mark_value": pos_state.current_value,
                            "peak_value": pos_state.peak_value,
                            "pnl": pos_state.pnl,
                            "regime": pos_state.time_regime,
                        }, underlying=self.config.strategy.underlying),
                    )
                    self._last_profit_state = current_profit_state

            except (
                AmbiguousOrderError,
                BrokerFillError,
                ExitPersistenceError,
                IntentPersistenceError,
                PartialFillError,
                TerminalOrderError,
            ):
                if trigger_quote_task is not None:
                    try:
                        await asyncio.wait_for(trigger_quote_task, timeout=3.0)
                    except Exception:
                        pass
                set_readiness("broker_order_state_unsafe")
                log.error("monitor_stopped_unknown_broker_state", trade_id=trade.trade_id)
                raise
            except Exception as e:
                log.error("monitor_error", error=str(e))
                if exited:
                    try:
                        await self.trade_queries.merge_metadata(
                            trade.trade_id,
                            {
                                "exit_secondary_work_pending": True,
                                "exit_secondary_work_error": str(e),
                            },
                        )
                    except Exception as metadata_error:
                        log.error(
                            "exit_secondary_work_error_persist_failed",
                            error=str(metadata_error),
                        )

            if not exited:
                await asyncio.sleep(monitor_poll_interval)

        mark_watch.set(0)
        if recovery_ok_pending is not None:
            await self._send_recovery_ok(trade.trade_id)
        if exited:
            self._start_post_exit_recording(trade, candidate, poll_interval)
            return

        # Market closed — XSP/SPX/NDX are cash-settled; no exit order needed.
        # Use the underlying index close to compute the actual cash-settlement value.
        log.info("market_closed_cash_settle", trade_id=trade.trade_id)
        settlement_value = 0.0
        settlement_spot: float | None = None
        settlement_source = "unknown"
        settlement_ts: dt.datetime | None = None
        settlement_metadata: dict[str, object] = {}
        exit_time = now_eastern()
        peak = max(self._last_persisted_peak, trade.peak_value or 0.0)
        if not self.config.execution.paper_trading:
            try:
                settlement = await self._provisional_cash_settlement(trade, candidate)
                if settlement is None:
                    settlement = await self._wait_for_broker_cash_settlement(
                        trade, monitor_progress=monitor_progress
                    )
            except Exception:
                set_readiness("settlement_evidence_unavailable")
                raise
            provisional = settlement.evidence.get("status") == "PROVISIONAL"
            settlement_value = settlement.settlement_value
            settlement_spot = settlement.settlement_spot
            settlement_source = (
                "provisional_final_1m_close" if provisional
                else "schwab_expiration_transactions"
            )
            settlement_ts = dt.datetime.combine(
                trade.trade_date,
                market_close_time(trade.trade_date),
                tzinfo=EASTERN,
            )
            exit_time = settlement_ts
            gross_pnl_dollars = (
                settlement_value - trade.entry_price
            ) * 100 * trade.quantity
            pnl = settlement.net_pnl_dollars / (100 * trade.quantity)
            settlement_metadata = {
                "gross_pnl_dollars": round(gross_pnl_dollars, 2),
                "net_pnl_dollars": settlement.net_pnl_dollars,
                "entry_net_amount": settlement.entry_net_amount,
                "settlement_net_amount": settlement.settlement_net_amount,
                "settlement_processing_time": settlement.processing_time.isoformat(),
                "broker_cash_settlement_evidence": settlement.evidence,
                # The next live startup replaces it with Schwab's posting.
                "settlement_provisional": provisional,
            }
        else:
            try:
                settlement_spot, settlement_source, settlement_ts = (
                    await self._settlement_spot_price(
                        self.config.strategy.underlying,
                        trade.trade_date,
                    )
                )
                settlement_value = fly_settlement_value(candidate, settlement_spot)
            except Exception as e:
                log.warning("eod_final_bar_unavailable", error=str(e))
                try:
                    settlement_spot = await self.trade_queries.get_official_settlement_close(
                        self.config.strategy.underlying, trade.trade_date,
                    )
                    if (
                        settlement_spot is None or not math.isfinite(settlement_spot)
                        or settlement_spot <= 0
                    ):
                        raise SettlementEvidenceError("official daily close unavailable")
                    settlement_source = "official_daily_close"
                    settlement_ts = dt.datetime.combine(
                        trade.trade_date, market_close_time(trade.trade_date), tzinfo=EASTERN,
                    )
                    settlement_value = fly_settlement_value(candidate, settlement_spot)
                except Exception as evidence_error:
                    log.error("eod_valuation_failed", error=str(evidence_error))
                    set_readiness("settlement_evidence_unavailable")
                    raise SettlementEvidenceError(
                        f"No settlement evidence for open trade {trade.trade_id}"
                    ) from evidence_error
            exit_time = dt.datetime.combine(
                trade.trade_date, market_close_time(trade.trade_date), tzinfo=EASTERN,
            )
            settlement_metadata["paper_settlement_provisional"] = (
                settlement_source != "official_daily_close"
            )
            peak = max(peak, settlement_value)
            pnl = settlement_value - trade.entry_price

        closed = await self.trade_queries.close_trade(
            trade.trade_id,
            settlement_value,
            exit_time,
            "cash_settled",
            pnl,
            peak,
            metadata={
                "exit_ladder_steps": [],
                "exit_signal_reason": "cash_settled",
                "exit_mark_at_signal": settlement_value,
                "settlement_source": settlement_source,
                "settlement_spot": settlement_spot,
                "settlement_spot_time": settlement_ts.isoformat() if settlement_ts else None,
                **({"pending_exit": exit_attempt} if exit_attempt else {}),
                **settlement_metadata,
            },
            pnl_dollars=trade_pnl_dollars(pnl, trade.quantity),
            max_daily_loss=self.config.risk.max_daily_loss,
        )
        if not closed:
            log.warning("cash_settlement_already_completed", trade_id=trade.trade_id)
            return
        await self._record_exit_metrics(pnl, trade)

        log.info(
            "cash_settle_complete",
            trade_id=trade.trade_id,
            settlement_value=settlement_value,
            pnl=pnl,
        )

    async def _provisional_cash_settlement(
        self, trade: TradeRecord, candidate: ButterflyCandidate,
    ) -> BrokerCashSettlement | None:
        """Book a live fly at the close the way paper does, or None to wait for Schwab.

        Schwab posts expiration transactions overnight, while the session closes out at
        13:15 PT. The fly is valued at the index's final regular-session 1-minute close (as
        paper is), and the net uses Schwab's opening transactions, fees included. The row is
        marked provisional; the next live startup replaces it with Schwab's posting.
        """
        try:
            transactions = await self.schwab.get_transactions_for_day(trade.trade_date)
        except Exception as e:
            log.warning("provisional_settlement_unavailable", trade_id=trade.trade_id, error=str(e))
            return None
        posted = broker_cash_settlement_from_transactions(transactions, trade)
        if posted is not None:
            return posted
        entry_net = broker_opening_net_from_transactions(transactions, trade)
        if entry_net is None:
            log.warning("provisional_settlement_no_opening_evidence", trade_id=trade.trade_id)
            return None
        try:
            spot, spot_source, spot_ts = await self._settlement_spot_price(
                self.config.strategy.underlying, trade.trade_date,
            )
        except Exception as e:
            log.warning("provisional_settlement_unavailable", trade_id=trade.trade_id, error=str(e))
            return None
        # Require the final minute before booking a provisional settlement.
        close_at = dt.datetime.combine(
            trade.trade_date, market_close_time(trade.trade_date), tzinfo=EASTERN,
        )
        if (
            spot_ts is None or not math.isfinite(spot) or spot <= 0
            or not close_at - dt.timedelta(minutes=1) <= spot_ts <= close_at
        ):
            log.warning("provisional_settlement_missing_final_bar", trade_id=trade.trade_id)
            return None
        value = fly_settlement_value(candidate, spot)
        settlement_net = round(value * 100 * trade.quantity, 2)
        log.info(
            "provisional_cash_settlement", trade_id=trade.trade_id, spot=spot,
            settlement_value=value, net_pnl_dollars=round(entry_net + settlement_net, 2),
        )
        return BrokerCashSettlement(
            settlement_value=round(value, 4),
            settlement_spot=spot,
            processing_time=now_utc(),
            entry_net_amount=entry_net,
            settlement_net_amount=settlement_net,
            net_pnl_dollars=round(entry_net + settlement_net, 2),
            evidence={
                "status": "PROVISIONAL",
                "spot_source": spot_source,
                "spot_time": spot_ts.isoformat() if spot_ts else None,
            },
        )

    async def true_up_provisional_settlements(self) -> int:
        """Replace provisional live settlements with Schwab's posted ones; returns the count.

        Corrects the row and the day's realized P&L by the difference, and posts it.
        """
        today = session_date()
        rows = await self.trade_queries.get_provisional_settlements(
            self.config.strategy.underlying
        )
        done = 0
        for row in rows:
            trade = TradeRecord(
                trade_id=row["id"], trade_date=row["trade_date"], direction=row["direction"],
                lower_strike=float(row["lower_strike"]),
                center_strike=float(row["center_strike"]),
                upper_strike=float(row["upper_strike"]),
                entry_price=float(row["entry_price"]),
                lower_symbol=row.get("lower_symbol") or "",
                center_symbol=row.get("center_symbol") or "",
                upper_symbol=row.get("upper_symbol") or "",
                quantity=int(row.get("quantity") or 1),
            )
            transactions: list[dict[str, Any]] = []
            day = trade.trade_date
            while day <= today:
                transactions.extend(await self.schwab.get_transactions_for_day(day))
                day += dt.timedelta(days=1)
            settlement = broker_cash_settlement_from_transactions(transactions, trade)
            if settlement is None:
                log.info("provisional_settlement_still_pending", trade_id=trade.trade_id)
                continue
            metadata = row.get("metadata") or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            provisional_net = float(metadata.get("net_pnl_dollars") or 0.0)
            delta = round(settlement.net_pnl_dollars - provisional_net, 2)
            updated = await self.trade_queries.finalize_provisional_settlement(
                trade.trade_id,
                settlement.settlement_value,
                settlement.net_pnl_dollars / (100 * trade.quantity),
                {
                    "settlement_provisional": False,
                    "settlement_source": "schwab_expiration_transactions",
                    "provisional_settlement_value": (
                        float(row["exit_price"]) if row.get("exit_price") is not None else None
                    ),
                    "provisional_net_pnl_dollars": provisional_net,
                    "settlement_value": settlement.settlement_value,
                    "settlement_spot": settlement.settlement_spot,
                    "net_pnl_dollars": settlement.net_pnl_dollars,
                    "entry_net_amount": settlement.entry_net_amount,
                    "settlement_net_amount": settlement.settlement_net_amount,
                    "settlement_processing_time": settlement.processing_time.isoformat(),
                    "broker_cash_settlement_evidence": settlement.evidence,
                },
                max_daily_loss=self.config.risk.max_daily_loss,
            )
            if not updated:
                continue
            done += 1
            log.info("provisional_settlement_finalized", trade_id=trade.trade_id, delta=delta)
            if self.notifier and abs(delta) >= 1.0:
                try:
                    await self.notifier.notify_text(
                        f"Trade {trade.trade_id} ({trade.trade_date}): Schwab's settlement "
                        f"posted ${settlement.net_pnl_dollars:.2f}; the close-time estimate "
                        f"was ${provisional_net:.2f} (corrected by ${delta:+.2f})."
                    )
                except Exception as e:
                    log.warning("settlement_true_up_notify_failed", error=str(e))
        return done

    async def _wait_for_broker_cash_settlement(
        self,
        trade: TradeRecord,
        monitor_progress: Any = None,
    ) -> BrokerCashSettlement:
        """Wait for Schwab to post all opening and expiration transactions.

        Keeps waiting indefinitely, but alerts once if settlement is still
        pending at the next trading session's open.
        """
        alert_at = _settlement_pending_alert_time(trade.trade_date)
        pending_alerted = False
        while True:
            today = session_date()
            try:
                transactions: list[dict[str, Any]] = []
                day = trade.trade_date
                while day <= today:
                    transactions.extend(await self.schwab.get_transactions_for_day(day))
                    day += dt.timedelta(days=1)
                settlement = broker_cash_settlement_from_transactions(transactions, trade)
                if settlement is not None:
                    log.info(
                        "broker_cash_settlement_available",
                        trade_id=trade.trade_id,
                        settlement_value=settlement.settlement_value,
                        net_pnl_dollars=settlement.net_pnl_dollars,
                    )
                    if pending_alerted:
                        text = f"OK: broker cash settlement posted for trade {trade.trade_id}."
                        await self._notify_incident(
                            text, context="broker_cash_settlement_posted", critical=True,
                        )
                    return settlement
            except SettlementEvidenceError:
                raise
            except Exception as e:
                log.warning(
                    "broker_cash_settlement_poll_failed",
                    trade_id=trade.trade_id,
                    error=str(e),
                )
            else:
                if monitor_progress is not None:
                    monitor_progress.record_exit_progress(trade.trade_id)
            log.debug("broker_cash_settlement_pending", trade_id=trade.trade_id)
            if not pending_alerted and now_eastern() >= alert_at:
                pending_alerted = True
                log.error(
                    "broker_cash_settlement_overdue",
                    trade_id=trade.trade_id,
                    trade_date=str(trade.trade_date),
                    alert_at=alert_at.isoformat(),
                )
                alert_text = (
                    f"WARNING: broker cash settlement for trade {trade.trade_id} "
                    f"({trade.trade_date}) is still not posted; trade remains OPEN "
                    "and settlement polling continues."
                )
                await self._notify_incident(
                    alert_text, context="broker_cash_settlement_pending", critical=True,
                )
            await asyncio.sleep(300)

    async def _settlement_spot_price(
        self,
        underlying: str,
        session_date: dt.date,
    ) -> tuple[float, str, dt.datetime | None]:
        """Use Schwab's final regular-session 1-minute close for cash settlement."""
        spot_symbol = SCHWAB_SPOT_SYMBOLS.get(underlying, f"${underlying}")
        candles = await self.market_data.get_intraday_bars_for_day(
            spot_symbol,
            session_date,
            include_extended_hours=False,
        )
        final_close = final_regular_session_close_from_candles(candles, session_date)
        if final_close is not None:
            close_ts, close_price = final_close
            log.info(
                "cash_settlement_final_1m_close",
                underlying=underlying,
                spot=close_price,
                bar_time=close_ts.isoformat(),
            )
            return close_price, "market_data_final_regular_session_1m_close", close_ts

        raise SettlementEvidenceError(
            f"final session bar unavailable for {underlying} {session_date}"
        )

    async def _manual_close_fill(
        self, trade: TradeRecord
    ) -> tuple[BrokerFill | None, str | None, bool]:
        """Return (closing fill, problem, operator active) for the fly in Schwab.

        Called between bot exit attempts; the operator evidence that OrderManager's exit
        check also uses decides ownership, and the bot's own orders (this process's and
        every durable intent's) are never that evidence. Changed positions alone are not
        operator evidence: Schwab can show a new fill's legs late, and an incomplete read
        proves nothing, so either is only a problem.
        """
        expected = {
            trade.lower_symbol: trade.quantity,
            trade.center_symbol: -2 * trade.quantity,
            trade.upper_symbol: trade.quantity,
        }
        if len(expected) != 3 or not all(expected):
            return None, "trade has no broker leg symbols", False
        try:
            positions, orders = await read_exit_broker_state(
                self.schwab, self.config.strategy.underlying
            )
            reason, closes = operator_exit_evidence(
                orders, set(expected), trade.entry_time,
                set(await self.order_manager.bot_order_ids()),
            )
        except BrokerStateUnknownError as e:
            return None, f"broker state unknown: {e}", False
        except Exception as e:  # a failed read proves nothing either; keep monitoring
            problem = f"broker state unknown: exit check failed ({broker_error_summary(e)})"
            return None, problem, False
        operator_active = reason is not None
        held = {symbol: positions.get(symbol, 0) for symbol in expected}
        if held == expected:
            # A filled close the account does not show yet: adopt it once it does.
            return None, None, operator_active
        if any(held.values()):
            return None, f"held legs no longer match the fly: {held}", operator_active
        # The bot's own filled exit is adopted by its ladder, never here.
        if len(closes) != 1:
            return None, (
                f"legs are flat but {len(closes)} filled closing fly orders were found"
            ), operator_active
        if not closes_exactly(closes[0], expected):
            # Enough to keep the bot's orders away, not to book a fill and its P&L.
            return None, (
                "the closing fly order does not close the held fly exactly "
                "(each contract's side and quantity, for a credit)"
            ), True
        try:
            fill = parse_broker_fill(closes[0], trade.quantity)
        except BrokerFillError as e:
            return None, f"closing fly order has unusable fill evidence: {e}", True
        if not fill.order_id:
            # Its identity is what lets a lost DB reply be recovered without a false match.
            return None, "closing fly order has no broker order id", True
        return fill, None, True

    async def _close_filled_trade(
        self,
        trade: TradeRecord,
        exit_price: float,
        exit_time: dt.datetime,
        exit_reason: str,
        pnl: float,
        peak_value: float,
        metadata: dict[str, Any],
        order_id: str,
    ) -> None:
        """Save a filled exit and its realized P&L, or raise ExitPersistenceError.

        The guarded close records the day's risk P&L in the same statement, so it is
        counted exactly when the close commits. Only that DB statement is retried, never
        the broker order. A close that matches no OPEN row is accepted only when the row
        already holds this very execution (order id, reason, time and price), as it does
        when an earlier attempt committed but its reply was lost.
        """
        metadata = {**metadata, "exit_order_id": order_id}
        error = "the trade was not OPEN"
        for attempt in range(EXIT_PERSIST_ATTEMPTS):
            if attempt:
                await asyncio.sleep(EXIT_PERSIST_RETRY_SECONDS)
            try:
                if await self.trade_queries.close_trade(
                    trade.trade_id, exit_price, exit_time, exit_reason, pnl, peak_value,
                    metadata=metadata,
                    pnl_dollars=trade_pnl_dollars(pnl, trade.quantity),
                    max_daily_loss=self.config.risk.max_daily_loss,
                ):
                    return
                rows = await self.trade_queries.get_trades_for_date(
                    trade.trade_date, self.config.strategy.underlying
                )
            except Exception as e:
                error = str(e)
                log.error(
                    "exit_fill_persist_failed",
                    trade_id=trade.trade_id, attempt=attempt + 1, error=error,
                )
                continue
            row = next((r for r in rows if r.get("id") == trade.trade_id), None)
            if row is not None and _row_holds_exit(
                row, order_id, exit_reason, exit_time, exit_price
            ):
                log.warning("exit_fill_already_saved", trade_id=trade.trade_id)
                return
            # The guarded close matched no OPEN row; retrying cannot help.
            error = "the trade is not OPEN and does not hold this exit"
            break
        raise ExitPersistenceError(
            f"broker exit fill for trade {trade.trade_id} at {exit_price:.2f} "
            f"was not saved: {error}"
        )

    async def _record_manual_close(
        self,
        trade: TradeRecord,
        fill: BrokerFill,
        suppressed_signal: dict[str, object] | None,
        pending_exit: dict[str, object] | None = None,
    ) -> None:
        pnl = fill.net_fill_price - trade.entry_price
        peak = max(self._last_persisted_peak, trade.peak_value or 0.0)
        await self._close_filled_trade(
            trade,
            fill.net_fill_price,
            fill.execution_time,
            "manual_close",
            pnl,
            peak,
            order_id=fill.order_id,
            metadata={
                "manual_close_order_id": fill.order_id,
                "broker_fill_evidence": fill.evidence,
                "exit_broker_fill_evidence": fill.evidence,
                "suppressed_exit_signal": suppressed_signal,
                **({"pending_exit": pending_exit} if pending_exit else {}),
            },
        )
        await self._record_exit_metrics(pnl, trade)
        await self._best_effort(
            "manual_close_event",
            self.decision_queries.log_event("trade_exited", {
                "trade_id": trade.trade_id,
                "exit_reason": "manual_close",
                "entry_price": trade.entry_price,
                "fill_price": fill.net_fill_price,
                "pnl": pnl,
                "peak_value": peak,
                "suppressed_exit_signal": suppressed_signal,
            }, underlying=self.config.strategy.underlying),
        )
        log.info("trade_exited", trade_id=trade.trade_id, pnl=pnl, reason="manual_close")

    async def _persist_operator_exit(self, trade: TradeRecord, reason: str) -> bool:
        """Record on the trade row that the operator owns its exit; never raises.

        Until it is saved, a restart would resume bot exits: readiness stays degraded and
        the alert repeats on Telegram and Discord. Exits stay suppressed in memory.
        """
        try:
            await self.trade_queries.merge_metadata(
                trade.trade_id,
                {"operator_exit": {"reason": reason, "handed_at": now_eastern().isoformat()}},
            )
        except Exception as error:
            log.error(
                "operator_exit_persist_failed", trade_id=trade.trade_id, error=str(error)
            )
            set_readiness("operator_exit_unpersisted")
            last = getattr(self, "_operator_exit_alerted_at", None)
            now = time.monotonic()
            if last is None or now - last >= OPERATOR_EXIT_ALERT_REPEAT_SECONDS:
                self._operator_exit_alerted_at = now
                text = (
                    f"CRITICAL: trade {trade.trade_id}: your exit handoff could not be "
                    "saved (DB write failing, retrying). The bot sends no exit orders now, "
                    "but if it restarts before the handoff saves it WILL resume bot exits. "
                    "Do not restart it; check the live DB."
                )
                await self._notify_incident(
                    text, context="operator_exit_unpersisted", critical=True,
                )
            return False
        trade.operator_exit = True
        if getattr(self, "_operator_exit_alerted_at", None) is not None:
            self._operator_exit_alerted_at = None
            clear_readiness("operator_exit_unpersisted")
            text = f"OK: trade {trade.trade_id}: exit handoff saved."
            await self._notify_incident(text, context="operator_exit_saved", critical=True)
        return True

    async def _announce_operator_exit(self, trade: TradeRecord, reason: str) -> bool:
        """Persist the handoff, then announce it; False while it is not yet persisted."""
        log.warning("exit_handed_to_operator", trade_id=trade.trade_id, reason=reason)
        persisted = await self._persist_operator_exit(trade, reason)
        await self._best_effort(
            "exit_handed_to_operator_event",
            self.decision_queries.log_event(
                "exit_handed_to_operator",
                {"trade_id": trade.trade_id, "reason": reason},
                underlying=self.config.strategy.underlying,
            ),
        )
        if self.notifier:
            await self._best_effort(
                "exit_handed_to_operator_notify",
                self.notifier.notify_text(
                    f"Trade {trade.trade_id}: manual action in Schwab ({reason}). "
                    "The bot sends no more exit orders for this trade; it will record "
                    "your closing fill."
                    + (
                        ""
                        if persisted
                        else " WARNING: the handoff is not saved yet (DB write failed, "
                        "retrying); a restart before it saves would resume bot exits."
                    )
                ),
            )
        return persisted

    async def _alert_exit_stalled(self, trade: TradeRecord, problem: str) -> None:
        set_readiness("exit_blocked")
        log.error("exit_stalled", trade_id=trade.trade_id, problem=problem)
        # Only what is known: the stall exists because order state cannot be established.
        text = (
            f"WARNING: trade {trade.trade_id} exit blocked. Broker order state remains "
            f"uncertain ({EXIT_STALL_ALERT_SECONDS:g}s+: {problem}). The bot has paused new "
            "exit submissions and retains exit responsibility. Verify current positions and "
            "working orders in Schwab before intervening."
        )
        await self._notify_incident(text, context="exit_stalled", critical=True)

    async def _alert_exit_reconciliation(
        self, trade: TradeRecord, problem: str, operator_exit: bool
    ) -> None:
        # The handoff is sticky, including after restart or a failed handoff write.
        if operator_exit:
            reason = "manual_close_unresolved"
            action = (
                "The operator owns this exit. The bot sends no further exit orders. "
                "Verify positions, working orders and fills in Schwab before reconciliation."
            )
        else:
            reason = "broker_state_unknown"
            action = (
                "The bot still owns this exit and may submit once checks pass. "
                "Verify positions and working orders in Schwab before intervening."
            )
        set_readiness(reason)
        log.error(reason, trade_id=trade.trade_id, problem=problem)
        text = f"WARNING: trade {trade.trade_id} exit check: {problem}. {action}"
        await self._notify_incident(text, context=reason, critical=True)

    async def _record_exit_metrics(self, pnl: float, trade: TradeRecord) -> None:
        """Record trade exit metrics; the close itself already recorded the risk P&L."""
        underlying = self.config.strategy.underlying
        pnl_dollars = trade_pnl_dollars(pnl, trade.quantity)
        self.risk_engine.clear_committed_exposure(trade.trade_date)

        # Update prometheus metrics
        trades_active.labels(underlying=underlying).set(0)
        position_value.labels(underlying=underlying).set(0)
        position_peak_value.labels(underlying=underlying).set(0)
        position_pnl.labels(underlying=underlying).set(0)
        trades_total.labels(
            underlying=underlying,
            direction=trade.direction,
            outcome="win" if pnl > 0 else "loss",
        ).inc()
        daily_pnl.labels(underlying=underlying).inc(pnl_dollars)

    async def send_pending_eod_charts(self, trade_date: dt.date) -> int:
        """Send full-session EOD charts for closed trades after market close."""
        if not self.notifier:
            return 0

        pending = await self.trade_queries.get_trades_pending_eod_chart(
            trade_date, self.config.strategy.underlying
        )
        sent = 0
        for row in pending:
            try:
                chart_png, tent_hit = await self._build_exit_chart_from_row(row, full_session=True)
                if chart_png is None:
                    continue
                trade_date_val = row["trade_date"]
                if isinstance(trade_date_val, dt.datetime):
                    trade_date_val = trade_date_val.date()
                await self.notifier.notify_eod_chart(
                    trade_id=row["id"],
                    underlying=row["underlying"],
                    trade_date=trade_date_val,
                    direction=row["direction"],
                    exit_reason=row.get("exit_reason") or "unknown",
                    pnl=float(row.get("pnl") or 0),
                    quantity=int(row.get("quantity") or 1),
                    tent_hit=tent_hit,
                    chart_png=chart_png,
                )
                await self.trade_queries.mark_eod_chart_sent(row["id"])
                sent += 1
                log.info("eod_chart_sent", trade_id=row["id"], trade_date=str(trade_date))
            except Exception as e:
                log.warning("eod_chart_send_failed", trade_id=row["id"], error=str(e))
        return sent

    async def _build_exit_chart_from_row(
        self,
        row: dict,
        *,
        full_session: bool,
    ) -> tuple[bytes | None, bool | None]:
        entry_time = row.get("entry_time")
        if entry_time is None:
            return None, None
        if entry_time.tzinfo is None:
            entry_time = entry_time.replace(tzinfo=dt.timezone.utc)

        metadata = row.get("metadata") or {}
        if isinstance(metadata, str):
            import json
            metadata = json.loads(metadata)
        entry_spot = metadata.get("entry_spot")

        underlying = row["underlying"]
        spot_sym = SCHWAB_SPOT_SYMBOLS.get(underlying, f"${underlying}")
        candles = await self.market_data.get_intraday_bars(spot_sym, days_back=1)
        spec = ButterflyChartSpec(
            underlying=underlying,
            direction=row["direction"],
            lower_strike=float(row["lower_strike"]),
            center_strike=float(row["center_strike"]),
            upper_strike=float(row["upper_strike"]),
            wing_width=int(row["wing_width"]),
            entry_price=float(row["entry_price"]),
            entry_time=entry_time,
            entry_spot=float(entry_spot) if entry_spot is not None else None,
            exit_time=row.get("exit_time"),
            exit_reason=row.get("exit_reason"),
            trade_id=row["id"],
            exit_price=float(row["exit_price"]) if row.get("exit_price") is not None else None,
        )
        marks = await load_fly_marks(self.trade_queries.db, row["id"])
        return await render_chart(
            summarize_exit_chart, spec, candles, full_session=full_session, marks=marks,
        )

    async def _record_held_quote_recovery(self, evidence: dict) -> None:
        """Bounded diagnostics, after the exit action or when no valuation is possible."""
        if evidence:
            await self._best_effort(
                "held_quote_recovery_event",
                asyncio.wait_for(
                    self.decision_queries.log_event(
                        "position_held_quote_recovery", evidence,
                        underlying=self.config.strategy.underlying,
                    ), timeout=3.0,
                ),
            )

    async def _notify_incident(self, text: str, *, context: str, critical: bool = False) -> None:
        """Page both transports independently for urgent position incidents."""
        async def telegram_copy() -> None:
            try:
                if not await asyncio.wait_for(notify_telegram(text), timeout=3.0):
                    log.warning("position_telegram_notice_failed", context=context)
            except Exception as error:
                log.warning(
                    "position_telegram_notice_failed", context=context,
                    error_type=type(error).__name__,
                )

        if critical or self.error_notifier is None:
            await asyncio.gather(self._notify_discord_copy(text, context=context), telegram_copy())
        else:
            await self._notify_discord_copy(text, context=context)

    async def _notify_discord_copy(self, text: str, *, context: str) -> None:
        """Send an incident or recovery to the shared Discord errors channel."""
        if self.error_notifier is None:
            return
        try:
            await asyncio.wait_for(self.error_notifier.notify_text(text), timeout=5.0)
        except Exception as notify_error:
            log.warning(
                "position_discord_notice_failed",
                context=context,
                error_type=type(notify_error).__name__,
            )

    async def _best_effort(self, name: str, operation: Awaitable[Any]) -> tuple[bool, Any]:
        """Await non-critical DB telemetry; log and count failures, never raise.

        Alerts once when one operation fails TELEMETRY_FAILURE_THRESHOLD times in
        a row, and clears the readiness flag when every alerted operation recovers.
        """
        try:
            result = await operation
        except Exception as error:
            failures = self._telemetry_failures.get(name, 0) + 1
            self._telemetry_failures[name] = failures
            log.warning(
                "position_telemetry_failed",
                trade_id=self._telemetry_trade_id,
                operation=name,
                consecutive_failures=failures,
                error=str(error),
            )
            if failures == TELEMETRY_FAILURE_THRESHOLD:
                self._telemetry_alerted.add(name)
                set_readiness("position_telemetry_unavailable")
                log.error(
                    "position_telemetry_unavailable",
                    trade_id=self._telemetry_trade_id,
                    operation=name,
                    consecutive_failures=failures,
                )
                alert_text = (
                    f"WARNING: position DB writes ({name}) are failing for trade "
                    f"{self._telemetry_trade_id}; exits remain active, telemetry "
                    "is being dropped."
                )
                await self._notify_incident(alert_text, context="position_telemetry_unavailable")
            return False, None

        if self._telemetry_failures.pop(name, 0) and name in self._telemetry_alerted:
            self._telemetry_alerted.discard(name)
            log.info(
                "position_telemetry_recovered",
                trade_id=self._telemetry_trade_id,
                operation=name,
            )
            if not self._telemetry_alerted:
                clear_readiness("position_telemetry_unavailable")
                text = f"OK: position DB writes recovered for trade {self._telemetry_trade_id}."
                await self._notify_incident(text, context="position_telemetry_recovered")
        return True, result

    async def _exit_mark_parity_report(
        self,
        *,
        candidate: ButterflyCandidate,
        quotes: dict[float, OptionQuote],
        pos_state,
        exit_reason: str,
        chain_fetched_at: dt.datetime,
    ) -> dict[str, object]:
        """Compare live Schwab exit marks with the nearest DB collector snapshot."""
        expiration = get_0dte_expiration()
        underlying = self.config.strategy.underlying
        at_utc = chain_fetched_at.astimezone(dt.timezone.utc)
        snapshot = await self.chain_queries.get_nearest_snapshot_chain(
            underlying,
            expiration,
            at_utc,
            max_lag_seconds=DB_EXIT_PARITY_MAX_LAG_SECONDS,
        )
        settings = self.config.profit_management
        regime = settings.regimes.get(pos_state.time_regime)
        threshold = effective_drawdown_threshold(
            strategy=settings.strategy, entry_price=pos_state.entry_price,
            peak_value=pos_state.peak_value, regime_config=regime,
            protector_settings=settings.profitprotector,
        ) if regime is not None else None
        return build_exit_mark_parity(
            candidate=candidate,
            live_quotes=quotes,
            live_fly_mark=pos_state.current_value,
            live_peak=pos_state.peak_value,
            live_drawdown_pct=round(pos_state.drawdown_from_peak * 100, 1),
            exit_reason=exit_reason,
            live_spread_bid=pos_state.spread_bid,
            snapshot=snapshot,
            underlying=underlying,
            expiration=expiration,
            drawdown_threshold=threshold,
        )

    async def _record_monitoring_leg_quotes(
        self,
        *,
        trade: TradeRecord,
        candidate: ButterflyCandidate,
        expiration: dt.date,
        quotes: dict[float, OptionQuote],
        ts: dt.datetime,
        pos_state,
        spot_price: float | None,
    ) -> None:
        """Persist the three live-polled legs so DB replay can match monitor timing."""
        rows = []
        for strike in (candidate.lower_strike, candidate.center_strike, candidate.upper_strike):
            quote = quotes.get(strike)
            if quote is None:
                continue
            rows.append(
                {
                    "strike": quote.strike,
                    "option_type": quote.option_type,
                    "bid": quote.bid,
                    "ask": quote.ask,
                    "mark": quote.mark,
                    "symbol": quote.symbol,
                }
            )
        try:
            await self.monitoring_leg_queries.insert_quotes(
                ts=ts,
                trade_id=trade.trade_id,
                underlying=self.config.strategy.underlying,
                expiration=expiration,
                quotes=rows,
                spot_price=spot_price,
                fly_mark=pos_state.current_value,
                peak_value=pos_state.peak_value,
                drawdown_pct=round(pos_state.drawdown_from_peak * 100, 4),
            )
        except Exception as e:
            log.warning(
                "monitoring_leg_quote_persist_failed",
                trade_id=trade.trade_id,
                error=str(e),
            )

    async def stop_background_tasks(self) -> None:
        """Cancel and join detached position work (pending-exit metadata writes, post-exit
        leg recording) before the runtime closes the DB and market-data clients."""
        tasks = [*getattr(self, "_background_tasks", ())]
        post_exit = getattr(self, "_post_exit_task", None)
        if post_exit is not None:
            tasks.append(post_exit)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _start_post_exit_recording(
        self, trade: TradeRecord, candidate: ButterflyCandidate, poll_interval: float,
    ) -> None:
        """Keep polling the closed fly's legs until the close, detached from trading."""
        if self.monitoring_leg_queries is None:
            return
        previous = getattr(self, "_post_exit_task", None)
        if previous is not None:
            previous.cancel()
        self._post_exit_task = asyncio.create_task(
            self._post_exit_recording(
                trade, candidate,
                self.config.position_data.post_exit_poll_interval_seconds or poll_interval,
            )
        )

    async def _post_exit_recording(
        self, trade: TradeRecord, candidate: ButterflyCandidate, poll_interval: float,
    ) -> None:
        """Recording only: no valuation, peak, exit signal or broker call. Never raises."""
        chain_symbol = SCHWAB_CHAIN_SYMBOLS.get(
            self.config.strategy.underlying, self.config.strategy.underlying,
        )
        strikes = (candidate.lower_strike, candidate.center_strike, candidate.upper_strike)
        failures = 0
        recorder = getattr(self, "post_exit_market_data", None)
        last_receipt = None
        earliest_receipt = trade.exit_time or now_eastern()
        log.info("post_exit_recording_started", trade_id=trade.trade_id,
                 source="gateway" if recorder is not None else "primary")
        while is_market_open() and trade.trade_date == session_date():
            try:
                expiration = get_0dte_expiration()
                recorded_at = now_eastern()
                if recorder is not None:
                    chain_data, observation = await recorder.get_option_chain_observed(
                        chain_symbol, expiration,
                    )
                    receipt = observation.gateway_received_at
                    if receipt is None or (
                        last_receipt is not None and receipt <= last_receipt
                    ) or receipt < earliest_receipt:
                        await asyncio.sleep(poll_interval)
                        continue
                    recorded_at = receipt
                else:
                    chain_data = await self.market_data.get_option_chain(chain_symbol, expiration)
                quotes = self._extract_quotes(chain_data, expiration, candidate)
                fly_mark = (
                    quotes[strikes[0]].mark + quotes[strikes[2]].mark
                    - 2 * quotes[strikes[1]].mark
                    if all(strike in quotes for strike in strikes) else None
                )
                await self.monitoring_leg_queries.insert_post_exit_quotes(
                    ts=recorded_at,
                    trade_id=trade.trade_id,
                    underlying=self.config.strategy.underlying,
                    expiration=expiration,
                    quotes=[
                        {"strike": q.strike, "option_type": q.option_type, "bid": q.bid,
                         "ask": q.ask, "mark": q.mark, "symbol": q.symbol}
                        for strike in strikes if (q := quotes.get(strike)) is not None
                    ],
                    spot_price=_chain_spot_price(chain_data),
                    fly_mark=fly_mark,
                )
                if recorder is not None:
                    last_receipt = recorded_at
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failures += 1
                if failures in (1, 30):
                    log.warning("post_exit_recording_failed", trade_id=trade.trade_id,
                                failures=failures, error=str(e))
            await asyncio.sleep(poll_interval)
        log.info("post_exit_recording_stopped", trade_id=trade.trade_id)

    def _extract_quotes(
        self,
        chain_data: dict,
        expiration: dt.date,
        candidate: ButterflyCandidate,
    ) -> dict[float, OptionQuote]:
        """Extract the three butterfly leg quotes from the chain for position valuation."""
        if self.config.execution.live_test_date is not None and not all((
            candidate.lower_symbol, candidate.center_symbol, candidate.upper_symbol,
        )):
            return {}
        target_symbols = {
            candidate.lower_strike: candidate.lower_symbol
            or (candidate.lower_quote.symbol if candidate.lower_quote is not None else ""),
            candidate.center_strike: candidate.center_symbol
            or (candidate.center_quote.symbol if candidate.center_quote is not None else ""),
            candidate.upper_strike: candidate.upper_symbol
            or (candidate.upper_quote.symbol if candidate.upper_quote is not None else ""),
        }
        require_symbols = (not self.config.execution.paper_trading) or any(target_symbols.values())
        if require_symbols:
            raw_contracts = find_chain_contracts_by_symbol(
                chain_data, expiration, candidate.direction, target_symbols,
            )
        else:
            raw_contracts = {
                strike: opt
                for strike, _, opt in iter_chain_options(
                    chain_data, expiration, direction=candidate.direction
                )
                if strike in target_symbols
            }
        underlying = self.config.strategy.underlying
        quotes: dict[float, OptionQuote] = {}
        execution = self.config.execution
        received_at = now_utc()
        for strike, opt in raw_contracts.items():
            if execution.live_test_date is not None and not valid_pilot_leg(
                opt, underlying, expiration, candidate.direction, strike, received_at,
                execution.live_test_quote_max_age_seconds,
            ):
                continue
            bid = opt.get("bid")
            ask = opt.get("ask")
            mark = opt.get("mark")
            if not valid_quote_prices(bid, ask, mark):
                log.warning(
                    "position_quote_invalid",
                    strike=strike,
                    symbol=opt.get("symbol"),
                    bid=bid,
                    ask=ask,
                    mark=mark,
                )
                continue
            quotes[strike] = OptionQuote(
                symbol=opt.get("symbol", ""),
                underlying=underlying,
                expiration=expiration,
                strike=strike,
                option_type=candidate.direction,
                bid=float(bid),
                ask=float(ask),
                mark=float(mark),
                # Schwab returns null/-999 for index options (SPX, NDX);
                # treat as 0 here and let compute_tent_boundaries impute via BS inverse
                iv=float(opt.get("volatility") or 0.0),
            )
        return quotes


def _chain_spot_price(chain_data: dict) -> float | None:
    for key in ("underlyingPrice", "underlying_price", "lastPrice", "last"):
        value = chain_data.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None
