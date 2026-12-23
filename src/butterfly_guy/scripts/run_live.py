"""Main orchestrator: runs collector + trading + position monitor concurrently."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import signal
from typing import Any

from dotenv import dotenv_values
from schwab_gateway_sdk.client import GatewayMarketDataClient
from schwab_gateway_sdk.config import GatewayClientSettings

from butterfly_guy.core import instance_role as role_guard
from butterfly_guy.core.account_guard import AccountGuardError
from butterfly_guy.core.config import AppConfig, load_config
from butterfly_guy.core.logging import get_logger, setup_logging
from butterfly_guy.core.metrics import (
    butterfly_candidates_found,
    clear_readiness,
    daily_pnl,
    daily_trade_count,
    entry_loop_errors,
    set_readiness,
    start_metrics_server,
    trades_active,
)
from butterfly_guy.core.time_utils import (
    get_0dte_expiration,
    is_market_open,
    is_trading_day,
    market_close_time,
    now_eastern,
    session_date,
)
from butterfly_guy.data.collector import OptionChainCollector
from butterfly_guy.data.providers import (
    CollectorMarketDataProvider,
    DirectSchwabMarketDataProvider,
    GatewayAuthoritativeMarketDataProvider,
)
from butterfly_guy.data.schemas import ButterflyCandidate, TradeRecord
from butterfly_guy.data.schwab_client import (
    SCHWAB_CHAIN_SYMBOLS,
    SCHWAB_SPOT_SYMBOLS,
    SchwabClientWrapper,
)
from butterfly_guy.db.connection import DatabasePool
from butterfly_guy.db.migrations.run_migrations import run_migrations
from butterfly_guy.db.queries import (
    CandidateQueries,
    ChainQueries,
    DailyBarQueries,
    DecisionQueries,
    MonitoringLegQueries,
    OrderIntentQueries,
    RiskQueries,
    SpotQueries,
    TentQueries,
    TradeQueries,
)
from butterfly_guy.execution.order_builder import ButterflyOrderBuilder
from butterfly_guy.execution.order_manager import (
    CANCEL_PENDING_STATUSES,
    PARTIAL_FILL_STATUSES,
    TERMINAL_ORDER_STATUSES,
    WORKING_ORDER_STATUSES,
    AmbiguousOrderError,
    BrokerFill,
    BrokerFillError,
    EntryOrderReplacedError,
    IntentPersistenceError,
    OrderManager,
    PartialFillError,
    TerminalOrderError,
    order_ids,
    order_statuses,
    parse_broker_fill,
    walk_orders,
)
from butterfly_guy.execution.order_manager import (
    broker_option_positions as _broker_option_positions,
)
from butterfly_guy.execution.order_manager import (
    matches_underlying as _matches_underlying,
)
from butterfly_guy.gateway_client.shadow import ShadowComparingMarketDataProvider
from butterfly_guy.notify import send_async as notify_telegram
from butterfly_guy.reports.live_performance import trade_pnl_dollars
from butterfly_guy.reports.trade_accounting import trade_accounting
from butterfly_guy.risk.risk_engine import RiskEngine
from butterfly_guy.services.account_monitor import AccountMonitor
from butterfly_guy.services.exit_notifications import (
    ExitNotifications,
    trade_notifier,
)
from butterfly_guy.services.notifier import (
    AlertmanagerNotifier,
    DiscordNotifier,
    TelegramNotifier,
)
from butterfly_guy.services.position_service import (
    ExitPersistenceError,
    PositionService,
    SettlementEvidenceError,
    broker_cash_settlement_from_transactions,
)
from butterfly_guy.services.trade_service import TradeService
from butterfly_guy.strategy.butterfly_builder import ButterflyBuilder
from butterfly_guy.strategy.butterfly_selector import ButterflySelector
from butterfly_guy.strategy.direction_filter import DirectionFilter
from butterfly_guy.strategy.gap_regime_filter import GapRegimeFilter
from butterfly_guy.strategy.regime_classifier import Regime, RegimeClassifier

log = get_logger("run_live")

LIVE_ACCOUNT_ALLOCATION = 20_000.0
LIVE_MAX_DAILY_LOSS = {"SPX": 500.0, "XSP": 50.0}
ENTRY_LOOP_ERROR_THRESHOLD = 3
# How often to check whether the token document has been re-authorized. Re-auth is a
# weekly event, so this only has to be short enough to make the change quick to verify.
TOKEN_RELOAD_INTERVAL = 300.0
# The gateway may legitimately queue the third protected request behind two
# three-second Schwab operations before granting it a fresh execution budget.
GATEWAY_HTTP_TIMEOUT_SECONDS = 12.0
GATEWAY_READINESS_PROBE_INTERVAL_SECONDS = 60.0
GATEWAY_RUNTIME_PHASE_PERIOD_SECONDS = 2.0
GATEWAY_RUNTIME_PHASE_SECONDS = {
    "SPX": 0.0,
    "NDX": 2.0 / 3.0,
    "XSP": 4.0 / 3.0,
}


def gateway_runtime_phase_delay(underlying: str, clock_seconds: float) -> float:
    """Return a bounded startup delay that spreads gateway PAPER runtimes evenly.

    Linux containers on one host share the same monotonic clock. Aligning each
    underlying to a distinct phase therefore staggers collector warm-up, entry scans,
    and any recovered position monitor without changing their established cadence.
    """
    phase = GATEWAY_RUNTIME_PHASE_SECONDS.get(underlying.upper(), 0.0)
    delay = (
        phase - clock_seconds % GATEWAY_RUNTIME_PHASE_PERIOD_SECONDS
    ) % GATEWAY_RUNTIME_PHASE_PERIOD_SECONDS
    if delay < 0.001 or GATEWAY_RUNTIME_PHASE_PERIOD_SECONDS - delay < 0.001:
        return 0.0
    return delay


async def gateway_market_data_readiness_loop(
    market_data: GatewayAuthoritativeMarketDataProvider,
    underlying: str,
) -> None:
    """Warm missing gateway surfaces without entering or managing a trade."""
    spot_symbol = SCHWAB_SPOT_SYMBOLS.get(underlying, f"${underlying}")
    chain_symbol = SCHWAB_CHAIN_SYMBOLS.get(underlying, underlying)
    was_market_open: bool | None = None
    while True:
        now = now_eastern()
        market_open = is_market_open(now)
        if market_open:
            if not was_market_open:
                market_data.begin_readiness_tracking()
            try:
                await market_data.warm_readiness(
                    spot_symbol=spot_symbol,
                    chain_symbol=chain_symbol,
                    expiration=get_0dte_expiration(now),
                )
            except Exception as exc:
                log.warning("gateway_market_data_readiness_probe_failed", error=str(exc))
        elif was_market_open is not False:
            market_data.pause_readiness_tracking()
            log.info("gateway_market_data_readiness_market_closed", underlying=underlying)
        was_market_open = market_open
        await asyncio.sleep(GATEWAY_READINESS_PROBE_INTERVAL_SECONDS)


def _build_collector_market_data(
    schwab: SchwabClientWrapper,
    settings: GatewayClientSettings | None = None,
    *,
    held_quote_client: GatewayMarketDataClient | None = None,
) -> tuple[
    CollectorMarketDataProvider,
    ShadowComparingMarketDataProvider | None,
    GatewayMarketDataClient | None,
]:
    """Select one authoritative read path without changing broker boundaries."""
    gateway_settings = settings or GatewayClientSettings()

    direct = DirectSchwabMarketDataProvider(schwab)
    if gateway_settings.access_mode == "gateway":
        gateway = GatewayMarketDataClient(
            gateway_settings.gateway_url,
            gateway_settings.gateway_api_key.get_secret_value(),
            timeout_seconds=GATEWAY_HTTP_TIMEOUT_SECONDS,
        )
        log.info("gateway_market_data_authoritative")
        return GatewayAuthoritativeMarketDataProvider(
            gateway, held_quote_client=held_quote_client
        ), None, gateway

    if not gateway_settings.shadow_reads:
        return direct, None, None

    gateway = GatewayMarketDataClient(
        gateway_settings.gateway_url,
        gateway_settings.gateway_api_key.get_secret_value(),
        timeout_seconds=GATEWAY_HTTP_TIMEOUT_SECONDS,
    )
    shadow = ShadowComparingMarketDataProvider(
        direct,
        gateway,
        shadow_reads=True,
    )
    log.info("gateway_shadow_reads_enabled")
    return shadow, shadow, gateway


async def _close_runtime_resources(
    shadow_market_data: ShadowComparingMarketDataProvider | None,
    gateway_client: GatewayMarketDataClient | None,
    schwab: SchwabClientWrapper | None,
    db: DatabasePool,
) -> None:
    """Drain shadow work and close every owned resource, even if one close fails."""
    try:
        if shadow_market_data is not None:
            await shadow_market_data.wait_for_shadow_reads()
    finally:
        try:
            if gateway_client is not None:
                await gateway_client.close()
        finally:
            try:
                if schwab is not None:
                    await schwab.close()
            finally:
                await db.close()


def _order_symbols(order: dict[str, Any]) -> set[str]:
    symbols: set[str] = set()
    for node in walk_orders(order):
        for leg in node.get("orderLegCollection") or []:
            symbol = (leg.get("instrument") or {}).get("symbol")
            if symbol:
                symbols.add(str(symbol))
    return symbols


def _open_trade_positions(open_rows: list[dict]) -> dict[str, float]:
    positions: dict[str, float] = {}
    for row in open_rows:
        raw_quantity = row.get("quantity")
        quantity = float(1 if raw_quantity is None else raw_quantity)
        symbols = tuple(
            str(row.get(key) or "")
            for key in ("lower_symbol", "center_symbol", "upper_symbol")
        )
        if not all(symbols):
            raise RuntimeError("DB OPEN butterfly is missing leg symbol(s)")
        if len(set(symbols)) != 3 or quantity <= 0:
            raise RuntimeError("DB OPEN butterfly has invalid leg symbols or quantity")
        for symbol, multiplier in zip(symbols, (1, -2, 1), strict=True):
            positions[symbol] = positions.get(symbol, 0) + quantity * multiplier
    return {symbol: quantity for symbol, quantity in positions.items() if quantity}


def _intent_order_ids(intents: list[dict[str, Any]]) -> set[str]:
    return {
        str(intent["broker_order_id"])
        for intent in intents
        if intent.get("broker_order_id")
    }


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        return json.loads(value)
    return {}


def _recovered_trade_record(row: dict[str, Any]) -> TradeRecord:
    """Restore the OPEN trade, its original exit signal and operator ownership."""
    metadata = _json_dict(row.get("metadata"))
    pending_exit = metadata.get("pending_exit")
    if "pending_exit" in metadata:
        pending_exit = dict(pending_exit) if isinstance(pending_exit, dict) else {}
        try:
            signal_time = dt.datetime.fromisoformat(pending_exit.get("signal_time"))
            valid_signal = signal_time.utcoffset() is not None
        except (TypeError, ValueError):
            valid_signal = False
        if not valid_signal or pending_exit.get("original_signal_time_unknown"):
            # A prior decision exists. A new timestamp would understate its latency.
            pending_exit.update(signal_time=None, original_signal_time_unknown=True)
    return TradeRecord(
        trade_id=row["id"],
        trade_date=row["trade_date"],
        direction=row["direction"],
        wing_width=row["wing_width"],
        center_strike=float(row["center_strike"]),
        lower_strike=float(row["lower_strike"]),
        upper_strike=float(row["upper_strike"]),
        entry_price=float(row["entry_price"]),
        entry_time=row["entry_time"],
        lower_symbol=row.get("lower_symbol") or "",
        center_symbol=row.get("center_symbol") or "",
        upper_symbol=row.get("upper_symbol") or "",
        quantity=row.get("quantity") or 1,
        status=row.get("status") or "OPEN",
        operator_exit=bool(metadata.get("operator_exit")),
        pending_exit=pending_exit if isinstance(pending_exit, dict) else None,
    )


def _explicit_fill_details(
    order: dict[str, Any], requested_quantity: int | float
) -> BrokerFill | None:
    if order.get("status") != "FILLED":
        return None
    return parse_broker_fill(order, requested_quantity)


async def _repair_filled_entry_intent(
    intent: dict[str, Any],
    broker_positions: dict[str, float],
    trade_queries: TradeQueries,
) -> dict[str, Any]:
    payload = _json_dict(intent.get("raw_broker_payload"))
    snapshot = _json_dict(intent.get("candidate_snapshot"))
    quantity = intent.get("quantity")
    quantity = 1 if quantity is None else quantity
    expected_positions = _open_trade_positions(
        [{**snapshot, "quantity": quantity}]
    )
    if expected_positions != broker_positions:
        raise RuntimeError("filled entry intent legs/quantities do not match broker positions")
    fill = _explicit_fill_details(payload, quantity)
    if fill is None:
        raise RuntimeError("filled entry intent missing explicit fill price/time")

    fill_price, fill_time = fill.net_fill_price, fill.execution_time
    trade_id = await trade_queries.insert_trade(
        {
            "underlying": intent["underlying"],
            "trade_date": intent["trade_date"],
            "direction": snapshot["direction"],
            "wing_width": snapshot["wing_width"],
            "center_strike": snapshot["center_strike"],
            "lower_strike": snapshot["lower_strike"],
            "upper_strike": snapshot["upper_strike"],
            "entry_price": fill_price,
            "entry_time": fill_time,
            "lower_symbol": snapshot.get("lower_symbol"),
            "center_symbol": snapshot.get("center_symbol"),
            "upper_symbol": snapshot.get("upper_symbol"),
            "quantity": quantity,
            "metadata": {
                "broker_reconciled_entry_intent_id": intent["id"],
                "broker_fill_evidence": fill.evidence,
            },
        }
    )
    return {**intent, "trade_id": trade_id}


async def _repair_filled_exit_intent(
    intent: dict[str, Any],
    open_trade: dict[str, Any],
    trade_queries: TradeQueries,
) -> None:
    payload = _json_dict(intent.get("raw_broker_payload"))
    quantity = intent.get("quantity")
    quantity = 1 if quantity is None else quantity
    fill = _explicit_fill_details(payload, quantity)
    if fill is None:
        raise RuntimeError("filled exit intent missing explicit fill price/time")
    # The saved close names its execution; refuse one that has none or contradicts itself.
    order_id = str(intent.get("broker_order_id") or "").strip()
    if not order_id:
        raise RuntimeError("filled exit intent has no broker order id; reconcile by hand")
    if fill.order_id and fill.order_id != order_id:
        raise RuntimeError(
            f"filled exit intent's broker order id {order_id} does not match its fill's "
            f"order id {fill.order_id}; reconcile by hand"
        )
    fill_price, fill_time = fill.net_fill_price, fill.execution_time
    entry_price = float(open_trade["entry_price"])
    pnl = fill_price - entry_price
    snapshot = _json_dict(intent.get("candidate_snapshot"))
    closed = await trade_queries.close_trade(
        int(open_trade["id"]),
        fill_price,
        fill_time,
        str(snapshot.get("exit_reason") or "broker_reconciled_exit"),
        pnl,
        float(open_trade.get("peak_value") or entry_price),
        metadata={
            "broker_reconciled_exit_intent_id": intent["id"],
            "broker_fill_evidence": fill.evidence,
            "exit_order_id": order_id,
        },
    )
    if not closed:
        raise RuntimeError("filled exit intent did not close exactly one OPEN trade")


async def _expired_trade_has_broker_settlement(
    schwab: SchwabClientWrapper,
    row: dict[str, Any],
    today: dt.date,
) -> bool:
    trade_date = row.get("trade_date")
    if not isinstance(trade_date, dt.date) or trade_date >= today:
        return False
    transactions: list[dict[str, Any]] = []
    day = trade_date
    while day <= today:
        transactions.extend(await schwab.get_transactions_for_day(day))
        day += dt.timedelta(days=1)
    trade = TradeRecord(
        trade_id=int(row["id"]),
        trade_date=trade_date,
        direction=str(row["direction"]),
        lower_strike=float(row["lower_strike"]),
        center_strike=float(row["center_strike"]),
        upper_strike=float(row["upper_strike"]),
        entry_price=float(row["entry_price"]),
        lower_symbol=str(row["lower_symbol"]),
        center_symbol=str(row["center_symbol"]),
        upper_symbol=str(row["upper_symbol"]),
        quantity=int(row.get("quantity") or 1),
    )
    return broker_cash_settlement_from_transactions(transactions, trade) is not None


class LiveTradingHaltedError(RuntimeError):
    """A live bot stopped on unsafe broker state; the process exits non-zero.

    Docker's on-failure restart then runs the startup reconcile, which re-adopts the fly
    once every bot order is final and the broker matches the DB, and refuses otherwise.
    """


class BrokerStateGate:
    def __init__(self) -> None:
        self.reason: str | None = None

    @property
    def unsafe(self) -> bool:
        return self.reason is not None

    def set_unsafe(self, reason: str) -> None:
        self.reason = reason

    def clear(self) -> None:
        self.reason = None


class ActiveMonitor:
    """The trade whose monitor_loop is running, shared by entry_loop and the reconciler.

    The monitor owns its trade's DB row while it runs, so the runtime reconciler reads
    this to leave an in-flight exit to it instead of closing the row underneath it.
    """

    def __init__(self) -> None:
        self._trade_id: int | None = None
        self._task: asyncio.Task | None = None

    def track(self, trade_id: int, task: asyncio.Task) -> None:
        self._trade_id = trade_id
        self._task = task

    @property
    def trade_id(self) -> int | None:
        if self._task is None or self._task.done():
            return None
        return self._trade_id


async def _assert_broker_state_matches_db(
    schwab: SchwabClientWrapper,
    underlying: str,
    open_rows: list[dict],
    intent_queries: OrderIntentQueries | None = None,
    trade_queries: TradeQueries | None = None,
    trade_date: dt.date | None = None,
    allow_repair: bool = True,
    monitored_trade_id: int | None = None,
) -> None:
    """Raise unless broker and DB agree; at startup, repair a fill the DB missed.

    Repair writes trade rows, so it is startup-only (*allow_repair*). At runtime the
    same mismatches raise instead, except a filled exit for the trade whose monitor
    is still running (*monitored_trade_id*): that monitor persists its own close.
    The operator's Schwab close of that monitored trade, working or filled, is also
    left to its monitor, which hands the exit over and adopts the fill.
    """
    today = trade_date or session_date()
    account_snapshot = await schwab.get_account_snapshot()
    broker_positions = _broker_option_positions(account_snapshot, underlying)
    expected_positions = _open_trade_positions(open_rows)
    intents = (
        await intent_queries.intents_for_day(underlying, today)
        if intent_queries is not None
        else []
    )
    if intent_queries is not None and allow_repair:
        # An OPEN trade's active EXIT intent holds its index whatever its date (a fly
        # from an earlier session, or a mismatched date), so the startup checks need it.
        seen = {intent.get("id") for intent in intents}
        intents += [
            intent
            for intent in await intent_queries.active_exit_intents_for_trades(
                underlying, [int(row["id"]) for row in open_rows if row.get("id") is not None]
            )
            if intent.get("id") not in seen
        ]
    known_order_ids = _intent_order_ids(intents)
    manual_close_symbols: set[str] = set()
    if monitored_trade_id is not None:
        manual_close_symbols = {
            str(row[key])
            for row in open_rows
            if row.get("id") == monitored_trade_id
            for key in ("lower_symbol", "center_symbol", "upper_symbol")
            if row.get(key)
        }

    todays_orders = await schwab.get_todays_orders()
    if intent_queries is not None:
        intent_by_order_id = {
            str(intent["broker_order_id"]): intent
            for intent in intents
            if intent.get("broker_order_id")
        }
        for top_order in todays_orders:
            for order in walk_orders(top_order):
                order_id = str(order.get("orderId") or order.get("order_id") or "")
                intent = intent_by_order_id.get(order_id)
                if intent is None or not order.get("status"):
                    continue
                # A final intent never reopens: Schwab lists an order edited in ToS as
                # REPLACED all session, and the runbook closes that intent by hand. A
                # still-live order is refused below from Schwab's own status.
                if (
                    intent.get("status") in TERMINAL_ORDER_STATUSES
                    and str(order["status"]) not in TERMINAL_ORDER_STATUSES
                ):
                    continue
                intent["status"] = str(order["status"])
                intent["raw_broker_payload"] = order
                await intent_queries.update_broker_status(
                    int(intent["id"]), str(order["status"]), order
                )

    relevant_orders = [
        order
        for order in todays_orders
        if any(_matches_underlying(sym, underlying) for sym in _order_symbols(order))
    ]
    if any(not node.get("status") for order in relevant_orders for node in walk_orders(order)):
        raise RuntimeError(f"Broker has missing {underlying} order status")

    known_statuses = (
        WORKING_ORDER_STATUSES
        | PARTIAL_FILL_STATUSES
        | CANCEL_PENDING_STATUSES
        | TERMINAL_ORDER_STATUSES
        | {"REPLACED"}  # an order edited in Schwab; its replacement is a new order
    )
    unmapped_statuses = set().union(
        *(order_statuses(order) - known_statuses for order in relevant_orders)
    )
    if unmapped_statuses:
        raise RuntimeError(
            f"Broker has unmapped {underlying} order status(es): "
            f"{', '.join(sorted(unmapped_statuses))}"
        )

    active_orders = [
        order for order in relevant_orders
        if order_statuses(order)
        & (WORKING_ORDER_STATUSES | PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES)
        and order_ids(order).isdisjoint(known_order_ids)
    ]
    manual_close_orders = [
        order for order in active_orders
        if manual_close_symbols and _order_symbols(order) <= manual_close_symbols
    ]
    if manual_close_orders:
        log.info(
            "manual_close_order_working",
            trade_id=monitored_trade_id,
            orders=len(manual_close_orders),
        )
        active_orders = [order for order in active_orders if order not in manual_close_orders]
    if active_orders:
        raise RuntimeError(
            f"Broker has {len(active_orders)} unknown active {underlying} order(s); "
            "refusing live startup"
        )

    # At startup a bot-owned order that is still working belongs to the previous process:
    # nothing in this one waits on it, and the monitor would take it for the operator's.
    unsafe_statuses = PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES
    if allow_repair:
        unsafe_statuses = unsafe_statuses | WORKING_ORDER_STATUSES
    unsafe_known = [
        order for order in todays_orders
        if not order_ids(order).isdisjoint(known_order_ids)
        and order_statuses(order) & unsafe_statuses
    ]
    if unsafe_known:
        raise RuntimeError(
            f"Broker has {len(unsafe_known)} partial/cancel-pending"
            f"{'/working' if allow_repair else ''} bot-owned "
            f"{underlying} order(s); manual reconciliation required"
        )

    if broker_positions and not open_rows:
        filled_entries = [
            intent for intent in intents
            if intent.get("side") == "ENTRY"
            and intent.get("status") == "FILLED"
            and not intent.get("trade_id")
        ]
        if len(filled_entries) == 1 and not allow_repair:
            # Repair is startup-only: a trade row created here would have no
            # monitor, no risk trade count, and no settlement close.
            raise RuntimeError(
                f"Broker has {len(broker_positions)} {underlying} option position(s) "
                f"from filled entry intent {filled_entries[0]['id']} with no OPEN "
                "trade; restart to repair and adopt it"
            )
        if trade_queries is not None and len(filled_entries) == 1:
            repaired = await _repair_filled_entry_intent(
                filled_entries[0],
                broker_positions,
                trade_queries,
            )
            if intent_queries is not None:
                await intent_queries.link_trade(int(repaired["id"]), int(repaired["trade_id"]))
            log.warning(
                "broker_filled_entry_repaired",
                intent_id=repaired["id"],
                trade_id=repaired["trade_id"],
            )
            return
        raise RuntimeError(
            f"Broker has {len(broker_positions)} {underlying} option position(s) "
            "but DB has no OPEN trade"
        )
    if open_rows and not broker_positions:
        if manual_close_symbols and len(open_rows) == 1:
            log.info("manual_close_awaiting_monitor", trade_id=monitored_trade_id)
            return
        filled_exits = [
            intent for intent in intents
            if intent.get("side") == "EXIT"
            and intent.get("status") == "FILLED"
            and intent.get("trade_id") in {row.get("id") for row in open_rows}
        ]
        if len(open_rows) == 1 and len(filled_exits) == 1 and not allow_repair:
            trade_id = open_rows[0].get("id")
            if trade_id is not None and trade_id == monitored_trade_id:
                log.info(
                    "broker_filled_exit_awaiting_monitor",
                    intent_id=filled_exits[0]["id"],
                    trade_id=trade_id,
                )
                return
            # Closing the row here would skip the monitor's risk P&L and exit
            # bookkeeping, so runtime only reports it.
            raise RuntimeError(
                f"Broker filled exit intent {filled_exits[0]['id']} for {underlying} "
                f"trade {trade_id} but DB trade is still OPEN and no monitor owns it; "
                "restart to repair"
            )
        if trade_queries is not None and len(open_rows) == 1 and len(filled_exits) == 1:
            await _repair_filled_exit_intent(filled_exits[0], open_rows[0], trade_queries)
            log.warning(
                "broker_filled_exit_repaired",
                intent_id=filled_exits[0]["id"],
                trade_id=open_rows[0]["id"],
            )
            return
        if len(open_rows) == 1 and await _expired_trade_has_broker_settlement(
            schwab, open_rows[0], today
        ):
            log.info(
                "broker_cash_settlement_ready_for_db_close",
                trade_id=open_rows[0]["id"],
            )
            return
        raise RuntimeError(
            f"DB has {len(open_rows)} OPEN {underlying} trade(s) but broker is flat"
        )
    if expected_positions != broker_positions:
        expected_symbols = set(expected_positions)
        broker_symbols = set(broker_positions)
        missing = sorted(expected_symbols - broker_symbols)
        unexpected = sorted(broker_symbols - expected_symbols)
        wrong_quantity = sorted(
            symbol
            for symbol in expected_symbols & broker_symbols
            if expected_positions[symbol] != broker_positions[symbol]
        )
        details = []
        if missing:
            details.append(f"missing broker leg symbol(s): {', '.join(missing)}")
        if unexpected:
            details.append(f"unexpected broker leg symbol(s): {', '.join(unexpected)}")
        if wrong_quantity:
            details.append(
                "quantity mismatch(es): "
                + ", ".join(
                    f"{symbol} expected {expected_positions[symbol]:g}, "
                    f"broker {broker_positions[symbol]:g}"
                    for symbol in wrong_quantity
                )
            )
        raise RuntimeError(
            f"Broker/DB OPEN {underlying} leg mismatch; {'; '.join(details)}"
        )

    # Any active intent from the previous process holds its unique index, including
    # REPLACED after an operator edit: an EXIT one its OPEN trade's exits, an ENTRY one
    # today's entries. Runtime skips this: every submit briefly has an active intent
    # without an order id.
    if allow_repair:
        broker_order_ids = set().union(*(order_ids(order) for order in todays_orders))
        open_ids = {row.get("id") for row in open_rows}
        for intent in intents:
            side = intent.get("side")
            if intent.get("status") in TERMINAL_ORDER_STATUSES or not (
                side == "ENTRY" or (side == "EXIT" and intent.get("trade_id") in open_ids)
            ):
                continue
            owner = f"OPEN {underlying} trade" if side == "EXIT" else underlying
            kind = str(side).lower()
            order_id = intent.get("broker_order_id")
            if order_id and str(order_id) in broker_order_ids:
                raise RuntimeError(
                    f"{owner} has an unresolved {kind} intent "
                    f"(order {intent.get('status')}); manual reconciliation required"
                )
            raise RuntimeError(
                f"{owner} has an {kind} intent that cannot be matched to a "
                f"broker order ({intent.get('status')}, "
                f"{'order not found' if order_id else 'no order id'}); "
                "manual reconciliation required"
            )


async def _reconcile_broker_state(
    schwab: SchwabClientWrapper,
    underlying: str,
    open_rows: list[dict] | None,
    intent_queries: OrderIntentQueries | None,
    trade_queries: TradeQueries | None,
    critical_notifier: AlertmanagerNotifier | None,
    trade_date: dt.date | None = None,
    allow_repair: bool = True,
    monitored_trade_id: int | None = None,
) -> None:
    try:
        if open_rows is None:
            if trade_queries is None:
                raise RuntimeError("trade queries are required for runtime reconciliation")
            open_rows = await trade_queries.get_open_trades(underlying)
        await _assert_broker_state_matches_db(
            schwab,
            underlying,
            open_rows,
            intent_queries,
            trade_queries,
            trade_date,
            allow_repair,
            monitored_trade_id,
        )
    except Exception:
        if critical_notifier:
            await critical_notifier.notify_critical("reconciliation_failure")
        raise


def _startup_realized_pnl(today_trades: list[dict]) -> float:
    """The day's realized dollar P&L from its closed rows; startup SETs risk state to it.

    So a close booked with its P&L (the guarded close) and one repaired at startup
    without it both count exactly once, however many restarts follow. For closed live
    intraday rows with confirmed, non-stale broker fee attribution, uses net cash P&L
    so a restart never reverts ``daily_risk_state.realized_pnl`` back to gross.
    """
    total = 0.0
    for trade in today_trades:
        if trade.get("pnl") is None:
            continue
        if (
            trade.get("exit_reason") != "cash_settled"
            and trade.get("exit_price") is not None
            and trade.get("entry_price") is not None
        ):
            acct = trade_accounting(trade)
            if acct.get("fee_status") == "confirmed" and acct.get("net_pnl_usd") is not None:
                total += float(acct["net_pnl_usd"])
                continue
        total += trade_pnl_dollars(trade["pnl"], int(trade.get("quantity") or 1))
    return total


async def _sync_startup_risk_pnl(
    risk_engine: RiskEngine,
    realized_pnl: float,
    recovered_trade: TradeRecord | None,
    today: dt.date,
) -> None:
    """Restore realized P&L; hold an open trade's entry cost as committed exposure.

    The entry cost is the worst-case loss while the trade is open, so it counts
    against the daily loss limit, but it is kept out of realized_pnl because the
    trade's full P&L is added via record_pnl when it closes.
    """
    await risk_engine.sync_realized_pnl(realized_pnl, today)
    if recovered_trade is not None and recovered_trade.trade_date == today:
        open_trade_entry = trade_pnl_dollars(
            recovered_trade.entry_price, recovered_trade.quantity
        )
        risk_engine.set_committed_exposure(open_trade_entry, today)
        log.info(
            "startup_pnl_sync_with_open_trade",
            realized_pnl=realized_pnl,
            open_trade_entry=open_trade_entry,
            worst_case_pnl=realized_pnl - open_trade_entry,
        )


async def broker_reconciler_loop(
    schwab: SchwabClientWrapper,
    underlying: str,
    trade_queries: TradeQueries,
    intent_queries: OrderIntentQueries,
    gate: BrokerStateGate,
    interval_seconds: int = 15,
    critical_notifier: AlertmanagerNotifier | None = None,
    active_monitor: ActiveMonitor | None = None,
) -> None:
    while True:
        try:
            await _reconcile_broker_state(
                schwab,
                underlying,
                None,
                intent_queries,
                trade_queries,
                critical_notifier,
                allow_repair=False,
                monitored_trade_id=active_monitor.trade_id if active_monitor else None,
            )
            if critical_notifier:
                await critical_notifier.retry_pending_resolutions()
            if gate.unsafe:
                log.info("broker_state_gate_cleared")
                gate.clear()
                clear_readiness("broker_reconciliation_unsafe")
                if critical_notifier:
                    await critical_notifier.resolve_critical("reconciliation_failure")
        except Exception as e:
            gate.set_unsafe(str(e))
            set_readiness("broker_reconciliation_unsafe")
            log.error("broker_state_unsafe", error=str(e))
        await asyncio.sleep(interval_seconds)


def _assert_live_config_supported(
    config: AppConfig,
    gateway_settings: GatewayClientSettings,
) -> None:
    def confirmed_float(name: str, expected: float) -> None:
        try:
            value = float(os.getenv(name, ""))
        except ValueError as e:
            raise RuntimeError(f"Live trading requires {name}={expected:g}") from e
        if value != expected:
            raise RuntimeError(f"Live trading requires {name}={expected:g}")

    if config.execution.paper_trading:
        return
    if gateway_settings.access_mode == "gateway":
        raise RuntimeError(
            "Live trading requires SCHWAB_ACCESS_MODE=direct until the gateway "
            "provides a separately reviewed force-fresh option-chain contract"
        )
    if not config.execution.allow_live_trading:
        raise RuntimeError(
            "Live trading requires execution.allow_live_trading=true or ALLOW_LIVE_TRADING=true"
        )
    underlying = config.strategy.underlying.upper()
    if underlying not in LIVE_MAX_DAILY_LOSS:
        raise RuntimeError(
            "Live trading is SPX/XSP-canary-only; "
            f"{config.strategy.underlying} must stay paper/research until explicitly approved"
        )
    if underlying == "XSP":
        if os.getenv("LIVE_XSP_CANARY", "").lower() not in {"1", "true", "yes"}:
            raise RuntimeError("XSP live trading requires LIVE_XSP_CANARY=true")
        if config.risk.max_position_size != 1:
            raise RuntimeError("XSP live trading requires risk.max_position_size=1")
    expected_account = os.getenv("LIVE_EXPECTED_SCHWAB_ACCOUNT_ID", "")
    if not expected_account or expected_account != config.schwab.account_id:
        raise RuntimeError(
            "Live trading requires LIVE_EXPECTED_SCHWAB_ACCOUNT_ID matching SCHWAB_ACCOUNT_ID"
        )
    confirmed_float("LIVE_ACCOUNT_ALLOCATION", LIVE_ACCOUNT_ALLOCATION)
    max_daily_loss = LIVE_MAX_DAILY_LOSS[underlying]
    confirmed_float("LIVE_MAX_ACCOUNT_DAILY_LOSS", max_daily_loss)
    if config.risk.max_daily_loss != max_daily_loss:
        raise RuntimeError(
            f"Live trading requires risk.max_daily_loss={max_daily_loss:g}"
        )


async def entry_loop(
    trade_service: TradeService,
    position_service: PositionService,
    recovered_trade: TradeRecord | None = None,
    recovered_candidate: ButterflyCandidate | None = None,
    recovered_peak: float | None = None,
    broker_gate: BrokerStateGate | None = None,
    token_reload_gate: BrokerStateGate | None = None,
    critical_notifier: AlertmanagerNotifier | None = None,
    active_monitor: ActiveMonitor | None = None,
    allow_entries: bool = True,
) -> None:
    """Periodically attempt entries during the entry window."""
    active_trade: TradeRecord | None = recovered_trade
    monitor_task: asyncio.Task | None = None
    consecutive_errors = 0

    try:
        if recovered_trade is not None and recovered_candidate is not None:
            log.info("resuming_monitor_for_recovered_trade", trade_id=recovered_trade.trade_id)
            monitor_task = asyncio.create_task(
                position_service.monitor_loop(
                    recovered_trade,
                    recovered_candidate,
                    recovered_peak=recovered_peak,
                ),
                name=f"monitor_{recovered_trade.trade_id}",
            )
            if active_monitor is not None:
                active_monitor.track(recovered_trade.trade_id, monitor_task)

        while True:
            # Check if monitor task has finished — reset active_trade so we can re-enter.
            # This runs before the market-hours gate so a failure raised after the
            # close (e.g. missing settlement evidence) alerts now, not at the next open.
            if monitor_task is not None and monitor_task.done():
                exc = monitor_task.exception()
                if exc:
                    log.error("monitor_task_error", error=str(exc))
                    # A live monitor that died for any reason may leave its fly open at the
                    # broker; re-arming would only drop it silently (one trade a day).
                    live = position_service.config.execution.paper_trading is False
                    if live or isinstance(
                        exc,
                        (
                            BrokerFillError,
                            AmbiguousOrderError,
                            ExitPersistenceError,
                            PartialFillError,
                            SettlementEvidenceError,
                            TerminalOrderError,
                        ),
                    ):
                        set_readiness("broker_order_state_unsafe")
                        log.error("entry_loop_stopped_unknown_broker_state")
                        if critical_notifier:
                            condition = (
                                "settlement_failure"
                                if isinstance(exc, SettlementEvidenceError)
                                else "reconciliation_failure"
                                if isinstance(exc, ExitPersistenceError)
                                else "broker_ambiguity"
                            )
                            await critical_notifier.notify_critical(condition)
                        if live:
                            raise LiveTradingHaltedError(f"monitor stopped: {exc}") from exc
                        return
                active_trade = None
                monitor_task = None

            if active_trade is None and not allow_entries:
                log.info("entry_loop_collector_only_complete")
                return

            if not is_market_open():
                await asyncio.sleep(30)
                continue

            # If no active position, try entry
            if active_trade is None:
                if broker_gate is not None and broker_gate.unsafe:
                    log.error("entry_blocked_broker_state_unsafe", reason=broker_gate.reason)
                    await asyncio.sleep(15)
                    continue
                if token_reload_gate is not None and token_reload_gate.unsafe:
                    log.error("entry_blocked_token_reload_unsafe", reason=token_reload_gate.reason)
                    await asyncio.sleep(15)
                    continue
                try:
                    result = await trade_service.attempt_entry()
                    if consecutive_errors >= ENTRY_LOOP_ERROR_THRESHOLD:
                        clear_readiness("entry_loop_repeated_failures")
                        log.info("entry_loop_recovered")
                    consecutive_errors = 0
                    if result:
                        active_trade, candidate = result
                        log.info("entry_loop_got_trade", trade_id=active_trade.trade_id)
                        monitor_task = asyncio.create_task(
                            position_service.monitor_loop(active_trade, candidate),
                            name=f"monitor_{active_trade.trade_id}",
                        )
                        if active_monitor is not None:
                            active_monitor.track(active_trade.trade_id, monitor_task)
                except Exception as e:
                    log.error("entry_loop_error", error=str(e))
                    if isinstance(
                        e,
                        (
                            AmbiguousOrderError,
                            BrokerFillError,
                            EntryOrderReplacedError,
                            IntentPersistenceError,
                            PartialFillError,
                            TerminalOrderError,
                        ),
                    ):
                        set_readiness("broker_order_state_unsafe")
                        log.error("entry_loop_stopped_unknown_broker_state")
                        if critical_notifier:
                            await critical_notifier.notify_critical("broker_ambiguity")
                        if position_service.config.execution.paper_trading is False:
                            raise LiveTradingHaltedError(f"entry stopped: {e}") from e
                        return
                    consecutive_errors += 1
                    underlying = trade_service.config.strategy.underlying
                    entry_loop_errors.labels(underlying=underlying).inc()
                    if consecutive_errors >= ENTRY_LOOP_ERROR_THRESHOLD:
                        set_readiness("entry_loop_repeated_failures")
                    try:
                        await trade_service.decision_queries.log_event(
                            "entry_loop_error",
                            {"error": str(e), "consecutive_failures": consecutive_errors},
                            underlying=underlying,
                        )
                    except Exception as audit_error:
                        log.error("entry_loop_audit_error", error=str(audit_error))

            await asyncio.sleep(15)
    finally:
        # The monitor runs outside main()'s TaskGroup: stop it before main() closes
        # the broker client and DB it uses.
        await _drain_monitor(monitor_task)


async def _drain_monitor(monitor_task: asyncio.Task | None) -> None:
    """Cancel the monitor and wait until it has finished, however often we are cancelled.

    A repeated cancel (a second SIGTERM, the TaskGroup) is deferred until the monitor's
    own cleanup is done, then re-raised, so shared resources never close under it.
    """
    if monitor_task is None or monitor_task.done():
        return
    monitor_task.cancel()
    interrupted = False
    while not monitor_task.done():
        try:
            await asyncio.wait([monitor_task])
        except asyncio.CancelledError:
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError


EOD_CHART_DELAY_MINUTES = 5


async def eod_chart_loop(position_service: PositionService) -> None:
    """Send deferred full-session EOD charts after the cash close."""
    while True:
        await asyncio.sleep(60)
        if position_service.notifier is None:
            continue

        now = now_eastern()
        if not is_trading_day(now.date()):
            continue

        close = market_close_time(now.date())
        eod_at = dt.datetime.combine(now.date(), close, tzinfo=now.tzinfo) + dt.timedelta(
            minutes=EOD_CHART_DELAY_MINUTES
        )
        eod_ready = now >= eod_at
        if not eod_ready:
            continue

        sent = await position_service.send_pending_eod_charts(now.date())
        if sent:
            log.info("eod_chart_batch_complete", sent=sent, trade_date=str(now.date()))


# After the collector's first-snapshot daily-bar refresh at the 09:30 open, and
# before the entry window opens.
REGIME_RECLASSIFY_TIME = dt.time(9, 45)


async def classify_market_regime(
    daily_bar_queries: DailyBarQueries, underlying: str
) -> Regime:
    """Classify the market regime from stored daily closes and the latest VIX close."""
    regime_classifier = RegimeClassifier()
    recent_closes = await daily_bar_queries.get_recent_closes(
        underlying, days=regime_classifier.lookback_days + 5
    )
    vix_closes = await daily_bar_queries.get_recent_closes("$VIX", days=1)
    vix_level = vix_closes[0] if vix_closes else 0.0
    regime = regime_classifier.classify(recent_closes, vix_level)
    log.info(
        "regime_classified",
        regime=regime.value,
        spx_bars=len(recent_closes),
        vix=vix_level,
    )
    return regime


async def daily_reset_loop(
    risk_queries: RiskQueries,
    underlying: str,
    trade_service: TradeService | None = None,
    daily_bar_queries: DailyBarQueries | None = None,
) -> None:
    """Reset daily risk state at midnight, then reclassify the regime before entry.

    Containers run for weeks, so the regime is refreshed each trading day instead of
    only at startup. A failed reclassification keeps the previous regime.
    """
    while True:
        now = now_eastern()
        # Sleep until next day
        next_midnight = (now + dt.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        sleep_secs = (next_midnight - now).total_seconds()
        await asyncio.sleep(sleep_secs)
        today = session_date()
        await risk_queries.get_or_create(today, underlying)
        daily_trade_count.labels(underlying=underlying).set(0)
        trades_active.labels(underlying=underlying).set(0)
        daily_pnl.labels(underlying=underlying).set(0)
        log.info("daily_risk_reset", date=str(today))

        if trade_service is None or daily_bar_queries is None or not is_trading_day(today):
            continue
        now = now_eastern()
        reclassify_at = dt.datetime.combine(today, REGIME_RECLASSIFY_TIME, tzinfo=now.tzinfo)
        if reclassify_at > now:
            await asyncio.sleep((reclassify_at - now).total_seconds())
        try:
            trade_service.regime = await classify_market_regime(daily_bar_queries, underlying)
        except Exception as e:
            log.error(
                "regime_reclassify_failed", error=str(e), regime=trade_service.regime.value
            )


async def token_reload_loop(
    schwab: SchwabClientWrapper,
    token_reload_gate: BrokerStateGate,
    interval: float = TOKEN_RELOAD_INTERVAL,
) -> None:
    """Pick up a re-authorized Schwab token without restarting the container.

    schwab-py reads the token document exactly once, when the client is built, so a
    re-authorization is invisible to a running process. That is the only reason a
    re-auth has meant restarting every token consumer.

    A failed reload must never take the trading loop down: exits and reconciliation
    can continue through the old client. New entries are blocked until the candidate
    token validates, because its authorization state is no longer trustworthy.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            # Recovery must validate the current document even when its marker is
            # unchanged, or one transient lock timeout blocks entries indefinitely.
            if await schwab.reload_if_reauthorized(force_reload=token_reload_gate.unsafe):
                if token_reload_gate.unsafe:
                    token_reload_gate.clear()
                    clear_readiness("schwab_token_reload_unsafe")
                log.info("schwab_token_reload_applied")
        except Exception as e:
            token_reload_gate.set_unsafe(str(e))
            set_readiness("schwab_token_reload_unsafe")
            log.error("schwab_token_reload_failed", error=str(e))


def install_shutdown_handler(tasks: list[asyncio.Task[Any]]) -> None:
    """Cancel the supervised loops on SIGTERM so main()'s cleanup block runs.

    The app runs as PID 1 in its container, and the kernel does not deliver a
    default-action signal to PID 1. Without this handler SIGTERM is discarded
    outright and Docker escalates to SIGKILL, which is the exit 137 on shutdown.

    Cancelling the children rather than the parent keeps the shutdown clean:
    asyncio.TaskGroup ignores a child that was cancelled from outside, so the
    group exits normally and the caller's finally block closes the pool.
    """

    def _on_sigterm() -> None:
        log.info("shutdown_signal_received", signal="SIGTERM", tasks=len(tasks))
        for task in tasks:
            task.cancel()

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, _on_sigterm)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="configs/config.yaml", help="Path to config YAML file")
    args = parser.parse_args()
    config = load_config(args.config)
    setup_logging(config.monitoring.log_level, json_output=True)

    # Opt-in paper/live role guard: refuse a misconfigured container before any DB or
    # Schwab work. Unset BUTTERFLY_INSTANCE_ROLE leaves startup unchanged.
    try:
        instance_role = role_guard.instance_role()
        role_guard.check_config(config, instance_role)
    except role_guard.InstanceRoleError as e:
        log.critical("instance_role_refused", reason=str(e))
        raise SystemExit(2) from e

    # Validate opt-in gateway settings before opening the DB or direct Schwab client.
    gateway_settings = GatewayClientSettings()
    _assert_live_config_supported(config, gateway_settings)
    post_exit_key = os.getenv("SCHWAB_POST_EXIT_GATEWAY_API_KEY", "")
    position_key = os.getenv("SCHWAB_POSITION_GATEWAY_API_KEY", "")
    if config.position_data.post_exit_gateway and not (
        post_exit_key and gateway_settings.gateway_url
    ):
        raise ValueError("post-exit gateway recording requires a scoped key and gateway URL")
    if position_key and gateway_settings.access_mode != "gateway":
        raise ValueError("the position quote key requires authoritative gateway market data")

    log.info(
        "live_trading_starting",
        underlying=config.strategy.underlying,
        config_path=args.config,
        strike_selection_method=config.entry.strike_selection_method,
        wing_widths=config.strategy.wing_widths,
        vix_width_buckets=[
            {"vix_max": bucket.vix_max, "widths": bucket.widths}
            for bucket in (config.strategy.vix_width_buckets or [])
        ],
        rr_min=config.strategy.rr_min,
        rr_max=config.strategy.rr_max,
        rr_target=config.strategy.rr_target,
        center_tolerance=config.entry.center_tolerance,
    )
    start_metrics_server(config.monitoring.metrics_port, underlying=config.strategy.underlying)

    # Init DB
    db = DatabasePool(config.database.dsn)
    schwab: SchwabClientWrapper | None = None
    shadow_market_data: ShadowComparingMarketDataProvider | None = None
    gateway_client: GatewayMarketDataClient | None = None
    auxiliary_gateway_clients: list[GatewayMarketDataClient] = []
    position_service: PositionService | None = None
    trade_service: TradeService | None = None
    order_manager: OrderManager | None = None
    task_group_failed = False
    try:
        await db.initialize()
        try:
            await role_guard.check_database(db.pool, instance_role)
        except role_guard.InstanceRoleError as e:
            log.critical("instance_role_refused", reason=str(e))
            raise SystemExit(2) from e
        await run_migrations(db)

        # Init direct broker client even in gateway market-data mode. It exclusively
        # owns account, order, transaction, reconciliation, and token operations.
        schwab = SchwabClientWrapper(config.schwab)
        await schwab.initialize()
        if not config.execution.paper_trading:
            digest_path = os.getenv("LIVE_APPROVED_ACCOUNT_DIGEST_PATH", "").strip()
            if digest_path:
                try:
                    verified_digest = schwab.verify_approved_account_file(digest_path)
                except (AccountGuardError, OSError, RuntimeError) as e:
                    log.critical(
                        "approved_account_refused",
                        reason=str(e),
                        digest_path=digest_path,
                    )
                    raise SystemExit(2) from e
                log.info("approved_account_verified", digest=verified_digest)
        position_client = None
        post_exit_market_data = None
        if position_key:
            position_client = GatewayMarketDataClient(
                gateway_settings.gateway_url, position_key,
                timeout_seconds=GATEWAY_HTTP_TIMEOUT_SECONDS,
            )
            auxiliary_gateway_clients.append(position_client)
        if config.position_data.post_exit_gateway:
            post_exit_client = GatewayMarketDataClient(
                gateway_settings.gateway_url, post_exit_key,
                timeout_seconds=GATEWAY_HTTP_TIMEOUT_SECONDS,
            )
            auxiliary_gateway_clients.append(post_exit_client)
            post_exit_market_data = GatewayAuthoritativeMarketDataProvider(
                post_exit_client, max_attempts=1, track_readiness=False,
            )
        market_data, shadow_market_data, gateway_client = _build_collector_market_data(
            schwab, gateway_settings, held_quote_client=position_client,
        )

        # Build query objects
        chain_q = ChainQueries(db)
        spot_q = SpotQueries(db)
        trade_q = TradeQueries(db, instance_role=instance_role)
        risk_q = RiskQueries(db)
        decision_q = DecisionQueries(db)
        intent_q = OrderIntentQueries(db)
        monitoring_leg_q = MonitoringLegQueries(db)
        candidate_q = CandidateQueries(db)
        daily_bar_q = DailyBarQueries(db)
        tent_q = TentQueries(db)

        # SPX trade receipts and operational alerts use distinct destinations.
        webhook = os.environ.get("DISCORD_WEBHOOK_URL") or dotenv_values(".env").get(
            "DISCORD_WEBHOOK_URL",
            "",
        )
        alertmanager_url = os.getenv("ALERTMANAGER_URL", "")
        critical_notifier = (
            AlertmanagerNotifier(
                alertmanager_url, config.strategy.underlying, instance_role=instance_role
            )
            if alertmanager_url
            else None
        )
        live_webhook = os.environ.get("DISCORD_WEBHOOK_URL_SPX_LIVE") or dotenv_values(
            ".env"
        ).get("DISCORD_WEBHOOK_URL_SPX_LIVE", "")
        notifier = trade_notifier(
            config.strategy.underlying, instance_role, webhook, live_webhook,
            paper_trading=config.execution.paper_trading,
        )
        error_webhook = os.environ.get("DISCORD_ERROR_WEBHOOK_URL") or dotenv_values(
            ".env"
        ).get("DISCORD_ERROR_WEBHOOK_URL", "")
        role = instance_role or ("paper" if config.execution.paper_trading else "live")
        error_notifier = (
            DiscordNotifier(
                error_webhook,
                prefix=f"**ButterflyGuy · {config.strategy.underlying} · {role.upper()}**\n",
            ) if error_webhook else None
        )
        if error_notifier is None:
            log.warning("discord_error_webhook_not_configured")
        risk_notifier = TelegramNotifier(instance_role=instance_role, discord=error_notifier)
        exit_notifications = ExitNotifications(
            db, config.strategy.underlying, instance_role, notifier,
            enabled=config.strategy.underlying == "SPX",
            broker=schwab if not config.execution.paper_trading else None,
            paper_trading=config.execution.paper_trading,
            max_daily_loss=config.risk.max_daily_loss,
        )
        # Account warnings use Discord for every asset, independently of trade alerts.
        account_monitor = AccountMonitor(
            db, schwab, config.account_monitor,
            error_notifier,
        ) if config.should_monitor_account else None

        # Classify today's market regime (must precede TradeService construction);
        # daily_reset_loop refreshes it each trading day.
        regime = await classify_market_regime(daily_bar_q, config.strategy.underlying)

        gap_regime_filter = GapRegimeFilter(
            bull_call_bias=config.entry.bull_call_bias,
            min_gap_pct=config.entry.min_gap_pct,
        )

        # Build service objects
        risk_engine = RiskEngine(
            config.risk,
            risk_q,
            config.strategy.underlying,
            notifier=risk_notifier,
        )
        order_builder = ButterflyOrderBuilder()
        order_manager = OrderManager(
            config.execution,
            schwab,
            order_builder,
            config.strategy.underlying,
            intent_queries=intent_q,
            market_data=market_data,
        )

        trade_service = TradeService(
            config=config,
            schwab=schwab,
            risk_engine=risk_engine,
            order_manager=order_manager,
            builder=ButterflyBuilder(config.strategy),
            selector=ButterflySelector(config.strategy),
            direction_filter=DirectionFilter(),
            chain_queries=chain_q,
            trade_queries=trade_q,
            candidate_queries=candidate_q,
            decision_queries=decision_q,
            notifier=notifier,
            regime=regime,
            gap_regime_filter=gap_regime_filter,
            market_data=market_data,
        )

        position_service = PositionService(
            config=config,
            schwab=schwab,
            order_manager=order_manager,
            risk_engine=risk_engine,
            trade_queries=trade_q,
            decision_queries=decision_q,
            chain_queries=chain_q,
            monitoring_leg_queries=monitoring_leg_q,
            tent_queries=tent_q,
            notifier=notifier,
            market_data=market_data,
            post_exit_market_data=post_exit_market_data,
            error_notifier=error_notifier,
        )

        collector = OptionChainCollector(
            config=config,
            schwab=market_data,
            chain_queries=chain_q,
            spot_queries=spot_q,
            daily_bar_queries=daily_bar_q,
            notifier=error_notifier,
        )

        # Recover any open trade and initialize daily metrics from DB
        underlying = config.strategy.underlying
        recovered_trade: TradeRecord | None = None
        recovered_candidate: ButterflyCandidate | None = None

        trades_active.labels(underlying=underlying).set(0)
        entry_loop_errors.labels(underlying=underlying).inc(0)

        recovered_peak: float | None = None

        today = session_date()
        open_rows = await trade_q.get_open_trades(underlying)
        if not config.execution.paper_trading:
            await _reconcile_broker_state(
                schwab,
                underlying,
                open_rows,
                intent_q,
                trade_q,
                critical_notifier,
                today,
            )
            if critical_notifier:
                for condition in (
                    "reconciliation_failure",
                    "broker_ambiguity",
                    "settlement_failure",
                ):
                    await critical_notifier.resolve_critical(condition)
            open_rows = await trade_q.get_open_trades(underlying)
            try:
                finalized = await position_service.true_up_provisional_settlements()
                if finalized:
                    log.info("provisional_settlements_finalized", count=finalized)
            except Exception as e:
                # The provisional row stays; the next startup tries again.
                log.error("provisional_settlement_true_up_failed", error=str(e))

        if open_rows:
            row = open_rows[0]
            recovered_trade = _recovered_trade_record(row)
            recovered_candidate = ButterflyCandidate(
                direction=recovered_trade.direction,
                wing_width=recovered_trade.wing_width,
                center_strike=recovered_trade.center_strike,
                lower_strike=recovered_trade.lower_strike,
                upper_strike=recovered_trade.upper_strike,
                cost=recovered_trade.entry_price,
                max_profit=0.0,
                reward_risk=0.0,
                lower_be=0.0,
                upper_be=0.0,
                distance_from_spot=0.0,
                spot_price=0.0,
                lower_symbol=recovered_trade.lower_symbol,
                center_symbol=recovered_trade.center_symbol,
                upper_symbol=recovered_trade.upper_symbol,
            )
            # Restore persisted peak so drawdown thresholds are correct after restart
            raw_peak = row.get("peak_value")
            recovered_peak = float(raw_peak) if raw_peak is not None else None
            trades_active.labels(underlying=underlying).set(len(open_rows))
            log.info(
                "recovered_open_trade",
                trade_id=recovered_trade.trade_id,
                underlying=underlying,
                recovered_peak=recovered_peak,
            )

        # Initialize daily counters from DB so metrics survive restarts
        today_trades = await trade_q.get_trades_for_date(today, underlying)
        daily_trade_count.labels(underlying=underlying).set(len(today_trades))
        await risk_engine.sync_trade_count(len(today_trades), today)
        realized_pnl = _startup_realized_pnl(today_trades)

        await _sync_startup_risk_pnl(risk_engine, realized_pnl, recovered_trade, today)

        daily_pnl.labels(underlying=underlying).set(realized_pnl)
        broker_gate = BrokerStateGate()
        token_reload_gate = BrokerStateGate()
        active_monitor = ActiveMonitor()

        # Seed candidates_found from the most recent scan today
        last_scan_count = await db.pool.fetchval(
            """
            SELECT COUNT(*) FROM butterfly_candidates
            WHERE underlying = $1
              AND scan_time = (
                  SELECT MAX(scan_time) FROM butterfly_candidates
                  WHERE underlying = $1 AND scan_time::date = $2
              )
            """,
            underlying, today,
        )
        if last_scan_count:
            butterfly_candidates_found.labels(underlying=underlying).set(last_scan_count)

        set_readiness(None)
        if isinstance(market_data, GatewayAuthoritativeMarketDataProvider):
            market_data.begin_readiness_tracking()
            phase_delay = gateway_runtime_phase_delay(
                underlying,
                asyncio.get_running_loop().time(),
            )
            if phase_delay:
                log.info(
                    "gateway_runtime_phase_waiting",
                    underlying=underlying,
                    delay_seconds=round(phase_delay, 3),
                )
                await asyncio.sleep(phase_delay)
        supervised: list[asyncio.Task[Any]] = []
        try:
            async with asyncio.TaskGroup() as tg:
                supervised.append(
                    tg.create_task(exit_notifications.run(), name="exit_notifications")
                )
                if account_monitor is not None:
                    supervised.append(
                        tg.create_task(account_monitor.run(), name="account_monitor")
                    )
                supervised.append(tg.create_task(collector.run_loop(), name="collector"))
                if isinstance(market_data, GatewayAuthoritativeMarketDataProvider):
                    supervised.append(
                        tg.create_task(
                            gateway_market_data_readiness_loop(
                                market_data,
                                underlying,
                            ),
                            name="gateway_market_data_readiness",
                        )
                    )
                if config.collector.collector_only and recovered_trade is None:
                    log.info("collector_only_mode_enabled", underlying=underlying)
                else:
                    if config.collector.collector_only and recovered_trade is not None:
                        log.info(
                            "collector_only_mode_draining_open_trade",
                            underlying=underlying,
                            trade_id=recovered_trade.trade_id,
                        )
                    supervised.append(
                        tg.create_task(
                            entry_loop(
                                trade_service,
                                position_service,
                                recovered_trade,
                                recovered_candidate,
                                recovered_peak,
                                broker_gate,
                                token_reload_gate,
                                critical_notifier,
                                active_monitor,
                                allow_entries=not config.collector.collector_only,
                            ),
                            name="entry_loop",
                        )
                    )
                if not config.execution.paper_trading:
                    supervised.append(
                        tg.create_task(
                            broker_reconciler_loop(
                                schwab,
                                underlying,
                                trade_q,
                                intent_q,
                                broker_gate,
                                critical_notifier=critical_notifier,
                                active_monitor=active_monitor,
                            ),
                            name="broker_reconciler",
                        )
                    )
                supervised.append(
                    tg.create_task(
                        daily_reset_loop(
                            risk_q,
                            config.strategy.underlying,
                            trade_service,
                            daily_bar_q,
                        ),
                        name="daily_reset",
                    )
                )
                supervised.append(
                    tg.create_task(
                        token_reload_loop(schwab, token_reload_gate), name="token_reload"
                    )
                )
                if notifier:
                    supervised.append(
                        tg.create_task(eod_chart_loop(position_service), name="eod_charts")
                    )
                install_shutdown_handler(supervised)
        except* Exception as eg:
            task_group_failed = True
            for exc in eg.exceptions:
                log.error("task_group_error", error=str(exc))
                if error_notifier:
                    await error_notifier.notify_error(str(exc), context="TaskGroup")
                if not config.execution.paper_trading:
                    await notify_telegram(
                        f"CRITICAL: ButterflyGuy {config.strategy.underlying} {role.upper()} "
                        f"TaskGroup failed: {exc}"
                    )
    finally:
        set_readiness("shutting_down")
        try:
            # entry_loop has already drained the monitor; this joins its detached work.
            if position_service is not None:
                await position_service.stop_background_tasks()
            if trade_service is not None:
                await trade_service.stop_background_tasks()
            if order_manager is not None:
                await order_manager.stop_background_tasks()
        finally:
            try:
                await asyncio.gather(*(client.close() for client in auxiliary_gateway_clients))
            finally:
                await _close_runtime_resources(
                    shadow_market_data,
                    gateway_client,
                    schwab,
                    db,
                )
    if task_group_failed:
        # Non-zero so a restart policy (live: on-failure:3) sees a failure, not a clean stop.
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
