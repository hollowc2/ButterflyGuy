"""Main orchestrator: runs collector + trading + position monitor concurrently."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import inspect
import json
import math
import os
import signal
import time
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from schwab_gateway_sdk.client import GatewayMarketDataClient
from schwab_gateway_sdk.config import GatewayClientSettings

from butterfly_guy.core import instance_role as role_guard
from butterfly_guy.core.account_guard import AccountGuardError
from butterfly_guy.core.config import AppConfig, load_config
from butterfly_guy.core.entry_pricing import entry_fill_within_limit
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
    IntentStatusUpdate,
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
    ActiveEntry,
    AmbiguousOrderError,
    BrokerFill,
    BrokerFillError,
    EntryAttemptSnapshot,
    EntryOrderReplacedError,
    EntryOutcome,
    IntentPersistenceError,
    OrderManager,
    PartialFillError,
    TerminalOrderError,
    _order_legs,
    closes_exactly,
    order_has_execution,
    order_ids,
    order_status_unknown,
    order_statuses,
    parse_broker_fill,
    walk_orders,
)
from butterfly_guy.execution.order_manager import (
    broker_option_positions as _broker_option_positions,
)
from butterfly_guy.execution.order_manager import (
    entry_payload_signed_positions as _entry_payload_signed_positions,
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
            instrument = leg.get("instrument")
            if not isinstance(instrument, dict):
                continue
            symbol = instrument.get("symbol")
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
        _normalize_order_id(intent["broker_order_id"])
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
    order: dict[str, Any],
    requested_quantity: int | float,
    *,
    order_id: str | None = None,
) -> BrokerFill | None:
    if order.get("status") != "FILLED":
        return None
    return parse_broker_fill(order, requested_quantity, order_id=order_id)


def _normalize_order_id(value: Any) -> str:
    return str(value or "").strip()


def _parse_iso_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return dt.date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _parse_aware_datetime(value: Any) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value if value.utcoffset() is not None else None
    if isinstance(value, str) and value.strip():
        try:
            parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.utcoffset() is not None else None
    return None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0 or not value.is_integer():
            return None
        return int(value)
    return None


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _node_order_ids(node: dict[str, Any]) -> set[str]:
    found = {
        _normalize_order_id(node.get(key))
        for key in ("orderId", "order_id")
    }
    found.discard("")
    return found


def _order_id_from_intent_and_payload(
    intent: dict[str, Any],
    payload: dict[str, Any],
    *,
    label: str,
) -> str:
    order_id = _normalize_order_id(intent.get("broker_order_id"))
    if not order_id:
        raise RuntimeError(f"{label} has no broker order id; reconcile by hand")
    if payload:
        payload_ids = _node_order_ids(payload)
        for node in walk_orders(payload):
            if node is not payload and node.get("status") == "FILLED":
                payload_ids |= _node_order_ids(node)
        contradictory = sorted(pid for pid in payload_ids if pid != order_id)
        if contradictory:
            raise RuntimeError(
                f"{label}'s broker order id {order_id} contradicts payload "
                f"order id(s) {', '.join(contradictory)}; reconcile by hand"
            )
    return order_id


def _execution_evidence_signature(evidence: dict[str, Any]) -> tuple[Any, ...] | None:
    executions = evidence.get("executions")
    if not isinstance(executions, list) or not executions:
        return None
    parsed_execs: list[tuple[str, float, float, dt.datetime]] = []
    for item in executions:
        if not isinstance(item, dict):
            return None
        instruction = str(item.get("instruction") or "").strip()
        qty = _finite_float(item.get("quantity"))
        price = _finite_float(item.get("price"))
        ts = _parse_aware_datetime(item.get("time"))
        if not instruction or qty is None or price is None or ts is None:
            return None
        parsed_execs.append((instruction, round(qty, 6), round(price, 6), ts))
    req_qty = _finite_float(evidence.get("requested_quantity"))
    filled_qty = _finite_float(evidence.get("filled_quantity"))
    rem_qty = _finite_float(evidence.get("remaining_quantity"))
    if req_qty is None or filled_qty is None or rem_qty is None:
        return None
    return (
        str(evidence.get("status") or ""),
        str(evidence.get("order_type") or ""),
        round(req_qty, 6),
        round(filled_qty, 6),
        round(rem_qty, 6),
        tuple(sorted(parsed_execs)),
    )


def _verified_entry_fill(
    intent: dict[str, Any],
    broker_positions: dict[str, float],
    *,
    underlying: str | None = None,
    require_payload_symbols: bool = False,
) -> tuple[str, int, dict[str, Any], BrokerFill]:
    if intent.get("side") not in (None, "ENTRY"):
        raise RuntimeError("entry repair requires an ENTRY intent")
    if intent.get("status") != "FILLED":
        raise RuntimeError("entry repair requires a FILLED intent")
    if underlying is not None:
        intent_underlying = str(intent.get("underlying") or "").strip().upper()
        if not intent_underlying or intent_underlying != underlying.strip().upper():
            raise RuntimeError(
                f"filled entry intent underlying {intent.get('underlying')!r} "
                f"does not match {underlying}"
            )
    raw_quantity = intent.get("quantity")
    if raw_quantity is None:
        raise RuntimeError("filled entry intent is missing quantity")
    quantity = _positive_int(raw_quantity)
    if quantity is None:
        raise RuntimeError("DB OPEN butterfly has invalid leg symbols or quantity")
    snapshot = _json_dict(intent.get("candidate_snapshot"))
    expected_positions = _open_trade_positions([{**snapshot, "quantity": quantity}])
    if expected_positions != broker_positions:
        raise RuntimeError("filled entry intent legs/quantities do not match broker positions")
    payload = _json_dict(intent.get("raw_broker_payload"))
    order_id = _order_id_from_intent_and_payload(
        intent, payload, label="filled entry intent"
    )
    if require_payload_symbols:
        _assert_fill_tree(payload, order_id)
    signed_payload = _entry_payload_signed_positions(
        payload, require_symbols=require_payload_symbols
    )
    if signed_payload is not None and signed_payload != broker_positions:
        raise RuntimeError(
            "filled entry intent payload legs/quantities do not match broker positions"
        )
    fill = _explicit_fill_details(payload, quantity, order_id=order_id)
    if fill is None:
        raise RuntimeError("filled entry intent missing explicit fill price/time")
    if fill.order_id and fill.order_id != order_id:
        raise RuntimeError(
            f"filled entry intent's broker order id {order_id} does not match its fill's "
            f"order id {fill.order_id}; reconcile by hand"
        )
    _assert_finite_execution(fill)
    raw_limit = intent.get("limit_price")
    if raw_limit is not None:
        limit_price = _finite_float(raw_limit)
        if limit_price is None or limit_price <= 0:
            raise RuntimeError("filled entry intent has invalid limit_price")
        if not entry_fill_within_limit(fill.net_fill_price, limit_price):
            raise RuntimeError(
                f"Entry fill {fill.net_fill_price:.4f} exceeds submitted limit {limit_price:.4f}"
            )
    day = _parse_iso_date(intent.get("trade_date"))
    if day is not None and any(
        _parse_aware_datetime(item["time"]).astimezone(EASTERN).date() != day
        for item in fill.evidence["executions"]
    ):
        raise RuntimeError("Entry execution date conflicts with intent trade_date")
    return order_id, quantity, snapshot, fill


def _assert_entry_matches_open_trade(
    intent: dict[str, Any],
    open_trade: dict[str, Any],
    broker_positions: dict[str, float],
    underlying: str,
) -> str:
    label = f"filled entry intent {intent.get('id')}"
    if open_trade.get("status", "OPEN") != "OPEN":
        raise RuntimeError(f"{label} target trade {open_trade.get('id')} is not OPEN")
    expected_underlying = underlying.strip().upper()
    intent_underlying = str(intent.get("underlying") or "").strip().upper()
    trade_underlying = str(open_trade.get("underlying") or "").strip().upper()
    if intent_underlying and intent_underlying != expected_underlying:
        raise RuntimeError(f"{label} underlying does not match {expected_underlying}")
    if trade_underlying and trade_underlying != expected_underlying:
        raise RuntimeError(
            f"OPEN trade {open_trade.get('id')} underlying does not match {expected_underlying}"
        )
    if (not intent_underlying or not trade_underlying):
        raise RuntimeError(f"{label} or OPEN trade is missing underlying")

    intent_date = _parse_iso_date(intent.get("trade_date"))
    trade_date = _parse_iso_date(open_trade.get("trade_date"))
    if intent_date is not None and trade_date is not None and intent_date != trade_date:
        raise RuntimeError(
            f"{label} trade_date {intent_date} does not match OPEN trade date {trade_date}"
        )
    if (intent_date is None or trade_date is None):
        raise RuntimeError(f"{label} or OPEN trade is missing valid trade_date")

    payload = _json_dict(intent.get("raw_broker_payload"))
    order_id = _order_id_from_intent_and_payload(intent, payload, label=label)
    metadata = _json_dict(open_trade.get("metadata"))
    reconciled_id = metadata.get("broker_reconciled_entry_intent_id")
    if reconciled_id is not None and str(reconciled_id) != str(intent.get("id")):
        raise RuntimeError(
            f"OPEN trade {open_trade.get('id')} references different entry intent {reconciled_id}"
        )
    recorded_order_id = _normalize_order_id(metadata.get("entry_order_id"))
    if recorded_order_id and recorded_order_id != order_id:
        raise RuntimeError(
            f"OPEN trade {open_trade.get('id')} entry_order_id {recorded_order_id} "
            f"does not match {order_id}"
        )

    snapshot = _json_dict(intent.get("candidate_snapshot"))
    if snapshot:
        snap_dir = str(snapshot.get("direction") or "").strip().upper()
        trade_dir = str(open_trade.get("direction") or "").strip().upper()
        if snap_dir and trade_dir and snap_dir != trade_dir:
            raise RuntimeError(
                f"{label} direction {snap_dir} does not match OPEN trade {trade_dir}"
            )
        for key in ("lower_symbol", "center_symbol", "upper_symbol"):
            snap_sym = str(snapshot.get(key) or "").strip()
            trade_sym = str(open_trade.get(key) or "").strip()
            if snap_sym and trade_sym and snap_sym != trade_sym:
                raise RuntimeError(f"{label} {key} does not match OPEN trade")
        for key in ("wing_width", "center_strike", "lower_strike", "upper_strike"):
            if snapshot.get(key) is not None and open_trade.get(key) is not None:
                snap_val = _finite_float(snapshot.get(key))
                trade_val = _finite_float(open_trade.get(key))
                if snap_val is None or trade_val is None or abs(snap_val - trade_val) > 1e-6:
                    raise RuntimeError(f"{label} {key} does not match OPEN trade")

    order_id, intent_qty, snapshot, fill = _verified_entry_fill(
        intent, broker_positions, underlying=underlying, require_payload_symbols=True
    )
    trade_qty = _positive_int(open_trade.get("quantity"))
    if trade_qty is None or trade_qty != intent_qty:
        raise RuntimeError(f"{label} quantity {intent_qty} does not match OPEN trade quantity")
    if _open_trade_positions([open_trade]) != broker_positions:
        raise RuntimeError(f"OPEN trade {open_trade.get('id')} legs do not match broker positions")

    snap_dir = str(snapshot.get("direction") or "").strip().upper()
    trade_dir = str(open_trade.get("direction") or "").strip().upper()
    if snap_dir not in {"CALL", "PUT"} or snap_dir != trade_dir:
        raise RuntimeError(f"{label} direction does not match OPEN trade")
    for key in ("wing_width", "center_strike", "lower_strike", "upper_strike"):
        snap_val = _finite_float(snapshot.get(key))
        trade_val = _finite_float(open_trade.get(key))
        if snap_val is None or trade_val is None or abs(snap_val - trade_val) > 1e-6:
            raise RuntimeError(f"{label} {key} is missing or does not match OPEN trade")
    snap_symbols = tuple(
        str(snapshot.get(key) or "").strip()
        for key in ("lower_symbol", "center_symbol", "upper_symbol")
    )
    trade_symbols = tuple(
        str(open_trade.get(key) or "").strip()
        for key in ("lower_symbol", "center_symbol", "upper_symbol")
    )
    if not all(snap_symbols) or len(set(snap_symbols)) != 3 or snap_symbols != trade_symbols:
        raise RuntimeError(f"{label} signed leg symbols do not match OPEN trade")

    trade_price = _finite_float(open_trade.get("entry_price"))
    if trade_price is None or abs(trade_price - fill.net_fill_price) > 1e-6:
        raise RuntimeError(
            f"{label} execution price {fill.net_fill_price} does not match OPEN trade "
            f"entry_price {open_trade.get('entry_price')!r}"
        )
    trade_time = _parse_aware_datetime(open_trade.get("entry_time"))
    if trade_time is None or trade_time != fill.execution_time:
        raise RuntimeError(
            f"{label} execution time {fill.execution_time.isoformat()} does not match "
            f"OPEN trade entry_time {open_trade.get('entry_time')!r}"
        )

    fill_sig = _execution_evidence_signature(fill.evidence)
    # On close the generic field is replaced by the EXIT. Only the dedicated
    # entry field remains authoritative on such a row.
    keys = ["entry_broker_fill_evidence"]
    if not metadata.get("exit_order_id"):
        keys.append("broker_fill_evidence")
    for key in keys:
        stored = metadata.get(key)
        if stored is None:
            continue
        if not isinstance(stored, dict):
            raise RuntimeError(f"OPEN trade {open_trade.get('id')} has invalid {key}")
        stored_sig = _execution_evidence_signature(stored)
        if stored_sig is None or stored_sig != fill_sig:
            raise RuntimeError(
                f"OPEN trade {open_trade.get('id')} {key} does not match {label} fill evidence"
            )
    return order_id


def _assert_unique_entry_intent_identity(intents: list[dict[str, Any]]) -> None:
    seen_order_ids: dict[str, int] = {}
    seen_trade_ids: dict[int, int] = {}
    for intent in intents:
        if intent.get("side") != "ENTRY":
            continue
        intent_id = int(intent["id"])
        order_id = _normalize_order_id(intent.get("broker_order_id"))
        if order_id:
            if order_id in seen_order_ids:
                raise RuntimeError(
                    f"Duplicate ENTRY intents ({seen_order_ids[order_id]} and {intent_id}) "
                    f"share broker order id {order_id}; manual reconciliation required"
                )
            seen_order_ids[order_id] = intent_id
        if intent.get("status") != "FILLED":
            continue
        if not order_id:
            raise RuntimeError(
                f"FILLED entry intent {intent_id} has no broker order id; "
                "manual reconciliation required"
            )
        trade_id = intent.get("trade_id")
        if trade_id is not None:
            tid = int(trade_id)
            if tid in seen_trade_ids:
                raise RuntimeError(
                    f"Duplicate FILLED entry intents ({seen_trade_ids[tid]} and {intent_id}) "
                    f"linked to trade {tid}; manual reconciliation required"
                )
            seen_trade_ids[tid] = intent_id


def _assert_no_competing_startup_intents(
    intents: list[dict[str, Any]],
    open_rows: list[dict[str, Any]],
    todays_orders: list[dict[str, Any]],
    underlying: str,
) -> None:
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
        order_id = _normalize_order_id(intent.get("broker_order_id"))
        if order_id and order_id in broker_order_ids:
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


async def _verify_durable_entry_recovery(
    trade_queries: TradeQueries,
    intent_queries: OrderIntentQueries,
    underlying: str,
    today: dt.date,
    intent_id: int,
    trade_id: int,
    order_id: str,
    broker_positions: dict[str, float],
    todays_orders: list[dict[str, Any]],
) -> None:
    fresh_open_rows = await trade_queries.get_open_trades(underlying)
    if len(fresh_open_rows) != 1 or fresh_open_rows[0].get("id") != trade_id:
        raise RuntimeError(
            f"Post-repair verification failed: expected single OPEN trade {trade_id}"
        )
    if _open_trade_positions(fresh_open_rows) != broker_positions:
        raise RuntimeError(
            f"Post-repair verification failed: OPEN trade {trade_id} legs do not match broker"
        )
    fresh_intents = await intent_queries.intents_for_day(underlying, today)
    seen = {row.get("id") for row in fresh_intents}
    fresh_intents += [
        row
        for row in await intent_queries.active_exit_intents_for_trades(underlying, [trade_id])
        if row.get("id") not in seen
    ]
    _assert_unique_entry_intent_identity(fresh_intents)
    _assert_no_competing_startup_intents(
        fresh_intents, fresh_open_rows, todays_orders, underlying
    )
    matching = [row for row in fresh_intents if row.get("id") == intent_id]
    if len(matching) != 1:
        raise RuntimeError(
            f"Post-repair verification failed: entry intent {intent_id} missing"
        )
    repaired_intent = matching[0]
    if (
        repaired_intent.get("side") != "ENTRY"
        or repaired_intent.get("status") != "FILLED"
        or repaired_intent.get("trade_id") != trade_id
        or _normalize_order_id(repaired_intent.get("broker_order_id")) != order_id
    ):
        raise RuntimeError(
            f"Post-repair verification failed: entry intent {intent_id} is not durably "
            f"linked to trade {trade_id} with order {order_id}"
        )
    unlinked = [
        row
        for row in fresh_intents
        if row.get("side") == "ENTRY"
        and row.get("status") == "FILLED"
        and row.get("trade_id") is None
    ]
    if unlinked:
        raise RuntimeError(
            "Post-repair verification failed: unlinked FILLED entry intent(s) remain"
        )
    _assert_entry_matches_open_trade(
        repaired_intent,
        fresh_open_rows[0],
        broker_positions,
        underlying,
    )


async def _repair_filled_entry_intent(
    intent: dict[str, Any],
    broker_positions: dict[str, float],
    trade_queries: TradeQueries,
    *,
    underlying: str | None = None,
) -> dict[str, Any]:
    order_id, quantity, snapshot, fill = _verified_entry_fill(
        intent,
        broker_positions,
        underlying=underlying,
        require_payload_symbols=True,
    )
    intent_date = _parse_iso_date(intent.get("trade_date"))
    if intent_date is None:
        raise RuntimeError("filled entry intent is missing valid trade_date")
    if (
        snapshot.get("direction") not in {"CALL", "PUT"}
        or any((_finite_float(snapshot.get(key)) or 0) <= 0 for key in (
            "wing_width", "lower_strike", "center_strike", "upper_strike",
        ))
    ):
        raise RuntimeError("Invalid direction or strikes in entry candidate")
    fill_price, fill_time = fill.net_fill_price, fill.execution_time
    trade_id = await trade_queries.insert_trade(
        {
            "underlying": intent["underlying"],
            "trade_date": intent_date,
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
                "entry_order_id": order_id,
                "broker_fill_evidence": fill.evidence,
            },
        }
    )
    return {**intent, "trade_id": trade_id, "broker_order_id": order_id}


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
            "exit_broker_fill_evidence": fill.evidence,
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
    *,
    include_today: bool = False,
) -> bool:
    trade_date = row.get("trade_date")
    if not isinstance(trade_date, dt.date) or trade_date > today:
        return False
    if trade_date == today:
        if not include_today or now_eastern().time() < market_close_time(today):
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
        self.revision = 0
        self.startup_pending = False
        self.requires_review = False

    @property
    def unsafe(self) -> bool:
        return self.reason is not None

    def set_unsafe(self, reason: str) -> None:
        self.reason = reason
        self.revision += 1

    def clear(self) -> None:
        if not self.requires_review:
            self.reason = None
            self.startup_pending = False


class ActiveMonitor:
    """The trade whose monitor_loop is running, shared by entry_loop and the reconciler.

    The monitor owns its trade's DB row while it runs, so the runtime reconciler reads
    this to leave an in-flight exit to it instead of closing the row underneath it.
    When progress bounds are configured, ownership alone is insufficient: the monitor
    must also prove an initial usable mark evaluation and continued valuation or
    exit/settlement progress.
    """

    def __init__(
        self,
        *,
        initial_mark_grace_seconds: float | None = None,
        max_mark_age_seconds: float | None = None,
        exit_progress_timeout_seconds: float | None = None,
        settlement_progress_timeout_seconds: float = 360.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._trade_id: int | None = None
        self._task: asyncio.Task | None = None
        self._initial_mark_grace_seconds = initial_mark_grace_seconds
        self._max_mark_age_seconds = max_mark_age_seconds
        self._exit_progress_timeout_seconds = exit_progress_timeout_seconds
        self._settlement_progress_timeout_seconds = settlement_progress_timeout_seconds
        self._clock = clock
        self._tracked_at: float | None = None
        self._last_usable_mark_at: float | None = None
        self._valuation_paused_at: float | None = None
        self._valuation_resumed_at: float | None = None
        self._last_exit_progress_at: float | None = None
        self._market_closed_at: float | None = None

    @property
    def tracks_progress(self) -> bool:
        return (
            self._initial_mark_grace_seconds is not None
            or self._max_mark_age_seconds is not None
            or self._exit_progress_timeout_seconds is not None
        )

    def track(self, trade_id: int, task: asyncio.Task) -> None:
        now = self._clock()
        self._trade_id = trade_id
        self._task = task
        self._tracked_at = now
        self._last_usable_mark_at = None
        self._valuation_paused_at = None
        self._valuation_resumed_at = None
        self._last_exit_progress_at = None
        self._market_closed_at = None

    def record_usable_mark(self, trade_id: int) -> None:
        if trade_id != self._trade_id:
            return
        self._last_usable_mark_at = self._clock()
        self._valuation_paused_at = None
        self._valuation_resumed_at = None

    def record_exit_progress(self, trade_id: int) -> None:
        if trade_id != self._trade_id:
            return
        now = self._clock()
        if self._valuation_paused_at is None:
            self._valuation_paused_at = now
        self._last_exit_progress_at = now

    def resume_valuation(self, trade_id: int) -> None:
        if trade_id != self._trade_id:
            return
        if self._valuation_paused_at is not None:
            self._valuation_paused_at = None
            self._last_exit_progress_at = None
            self._valuation_resumed_at = self._clock()

    def progress_error(
        self,
        trade_id: int,
        *,
        market_open: bool = True,
        require_proven: bool = False,
    ) -> str | None:
        if not self.tracks_progress:
            return None
        if trade_id != self._trade_id or self.ownership is None:
            return "Monitor does not own the OPEN trade"
        now = self._clock()
        if market_open:
            self._market_closed_at = None
            if self._valuation_paused_at is not None:
                timeout = self._exit_progress_timeout_seconds
                if timeout is None:
                    return None
                anchor = (
                    self._last_exit_progress_at
                    if self._last_exit_progress_at is not None
                    else self._valuation_paused_at
                )
                age = now - anchor
                if age > timeout:
                    return (
                        f"Monitor exit has made no progress for {age:.1f}s "
                        f"(limit {timeout:.1f}s)"
                    )
                return None
            if self._last_usable_mark_at is None:
                if require_proven:
                    return "Monitor has not yet recorded an initial usable mark"
                grace = self._initial_mark_grace_seconds
                if grace is not None and self._tracked_at is not None:
                    age = now - self._tracked_at
                    if age > grace:
                        return (
                            f"Monitor has not recorded an initial usable mark "
                            f"within {grace:.1f}s (elapsed {age:.1f}s)"
                        )
                return None
            if self._max_mark_age_seconds is not None:
                anchor = (
                    max(self._last_usable_mark_at, self._valuation_resumed_at)
                    if self._valuation_resumed_at is not None
                    else self._last_usable_mark_at
                )
                age = now - anchor
                if age > self._max_mark_age_seconds:
                    return (
                        f"Monitor has no usable mark for {age:.1f}s "
                        f"(limit {self._max_mark_age_seconds:.1f}s)"
                    )
            return None

        if self._market_closed_at is None:
            self._market_closed_at = now
        if self._last_exit_progress_at is not None:
            timeout = max(
                self._exit_progress_timeout_seconds or 0.0,
                self._settlement_progress_timeout_seconds,
            )
            age = now - self._last_exit_progress_at
            if age > timeout:
                return (
                    f"Monitor settlement has made no progress for {age:.1f}s "
                    f"(limit {timeout:.1f}s)"
                )
            return None
        if require_proven and self._last_usable_mark_at is None:
            return "Monitor has not yet recorded an initial usable mark or settlement progress"
        grace = (
            self._exit_progress_timeout_seconds
            or self._initial_mark_grace_seconds
            or self._settlement_progress_timeout_seconds
        )
        age = now - self._market_closed_at
        if age > grace:
            return (
                f"Monitor settlement has made no progress for {age:.1f}s "
                f"(limit {grace:.1f}s)"
            )
        return None

    @property
    def ownership(self) -> tuple[int, asyncio.Task] | None:
        task, trade_id = self._task, self._trade_id
        if task is None or trade_id is None or task.done() or task.cancelling():
            return None
        return trade_id, task

    @property
    def trade_id(self) -> int | None:
        owner = self.ownership
        return owner[0] if owner else None


class RuntimeAcceptance(NamedTuple):
    """Evidence that must still hold when the entry gate is cleared."""

    monitor: tuple[int, asyncio.Task] | None = None
    pending_entry: bool = False

    def unproven_reason(self, active_monitor: ActiveMonitor | None) -> str | None:
        if self.monitor is None or active_monitor is None:
            return None
        return active_monitor.progress_error(
            self.monitor[0],
            market_open=is_market_open(),
            require_proven=True,
        )

    def validate(
        self,
        active_monitor: ActiveMonitor | None,
        *,
        require_proven: bool = False,
    ) -> None:
        if self.monitor is not None:
            if active_monitor is None or active_monitor.ownership != self.monitor:
                raise RuntimeError("The accepting monitor no longer owns the OPEN trade")
            progress_err = active_monitor.progress_error(
                self.monitor[0],
                market_open=is_market_open(),
                require_proven=require_proven,
            )
            if progress_err is not None:
                raise RuntimeError(progress_err)


def _entry_positions(intent: dict) -> dict[str, float]:
    snapshot = _json_dict(intent.get("candidate_snapshot"))
    quantity = _positive_int(intent.get("quantity"))
    if quantity is None:
        raise RuntimeError("ENTRY intent has invalid quantity")
    return _open_trade_positions([{**snapshot, "quantity": quantity}])


def _assert_fill_tree(payload: dict, order_id: str) -> None:
    for node in walk_orders(payload):
        if node.get("status") != "FILLED" or _node_order_ids(node) != {order_id}:
            raise RuntimeError("Missing or inconsistent FILLED order identity or child status")


def _check_execution_update(previous: dict, current: dict, order_id: str) -> None:
    """A late fill may add proof. It must preserve any execution already seen."""
    if not order_has_execution(previous):
        return
    if current.get("status") != "FILLED":
        raise RuntimeError("Intent retains unresolved execution on a non-FILLED order")
    if previous.get("status") == "FILLED":
        _assert_fill_tree(previous, order_id)
    if _order_symbols(previous) and _order_symbols(previous) != _order_symbols(current):
        raise RuntimeError(f"Broker execution symbols conflict for order {order_id}")
    for key in ("orderType", "quantity"):
        if key in previous and previous[key] != current.get(key):
            raise RuntimeError(f"Broker execution terms conflict for order {order_id}")
    if float(previous.get("filledQuantity", 0)) > float(current.get("filledQuantity", 0)):
        raise RuntimeError(f"Broker executed quantity decreased for order {order_id}")
    if previous.get("childOrderStrategies") != current.get("childOrderStrategies"):
        raise RuntimeError(f"Broker child executions conflict for order {order_id}")
    for key in ("orderLegCollection", "orderActivityCollection"):
        if any(item not in current.get(key, []) for item in previous.get(key) or []):
            raise RuntimeError(f"Broker executions conflict for order {order_id}")


def _runtime_orders(
    orders: list[dict],
    underlying: str,
    known_ids: set[str],
    unverified_executions: dict[str, dict],
    unresolved_working: set[str] | None = None,
) -> dict[str, dict]:
    """Resolve whole actionable trees before assigning ownership or syncing a node."""
    relevant: dict[str, dict] = {}
    nonfinal_execution = False
    for order in orders:
        readable = True
        symbols = set()
        nodes = list(walk_orders(order))
        ids = set().union(*(_node_order_ids(node) for node in nodes))
        readable_ids = all(
            type(node[key]) in (int, str)
            for node in nodes for key in ("orderId", "order_id")
            if node.get(key) is not None
        )
        for node in nodes:
            legs = node.get("orderLegCollection") or []
            if (
                node.get("status") in WORKING_ORDER_STATUSES | PARTIAL_FILL_STATUSES
                | CANCEL_PENDING_STATUSES | {"FILLED"} and not legs
            ):
                readable = False
            for leg in legs:
                symbol = (leg.get("instrument") or {}).get("symbol")
                if isinstance(symbol, str) and symbol.strip():
                    symbols.add(symbol)
                else:
                    readable = False
        if (
            readable and symbols and not ids & known_ids
            and not any(_matches_underlying(symbol, underlying) for symbol in symbols)
        ):
            continue
        statuses = order_statuses(order)
        executed = order_has_execution(order)
        if unresolved_working is not None and (
            statuses & (WORKING_ORDER_STATUSES | PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES)
            or order_status_unknown(order)
        ):
            unresolved_working.update(ids or {""})
        if executed and (len(ids) != 1 or not readable_ids):
            # A later omission cannot tie this execution to any durable order.
            unverified_executions[""] = order
        elif executed:
            order_id = next(iter(ids))
            earlier = unverified_executions.get(order_id)
            if earlier is not None and earlier.get("status") != "FILLED" and (
                order.get("status") == "FILLED"
            ):
                _check_execution_update(earlier, order, order_id)
            if earlier is None or earlier.get("status") != "FILLED":
                unverified_executions[order_id] = order
            elif order.get("status") == "FILLED" and earlier != order:
                current = parse_broker_fill(order, order.get("quantity"), order_id=order_id)
                _assert_finite_execution(current)
                try:
                    previous = parse_broker_fill(
                        earlier, earlier.get("quantity"), order_id=order_id,
                    )
                    _assert_finite_execution(previous)
                except (RuntimeError, TypeError, ValueError):
                    # History first reported a fill without complete executions.
                    unverified_executions[order_id] = order
                else:
                    if not _same_execution(previous, current) or (
                        _order_symbols(earlier) != _order_symbols(order)
                    ):
                        raise RuntimeError(
                            f"Refreshed broker executions conflict for order {order_id}"
                        )
        if order_status_unknown(order):
            raise RuntimeError(f"Broker has unreadable or unmapped {underlying} order status")
        if statuses & (PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES):
            raise RuntimeError(f"Broker has a partial or cancel-pending {underlying} order")
        if executed and order.get("status") != "FILLED":
            nonfinal_execution = True
        if executed or statuses & WORKING_ORDER_STATUSES:
            if (
                not readable or not readable_ids or not symbols or len(ids) != 1
                or any(not _node_order_ids(node) for node in nodes)
                or not _node_order_ids(order)
                or (executed and statuses != {"FILLED"})
            ):
                raise RuntimeError("Broker has unreadable or mixed-ownership actionable order")
            if any(
                node.get("status") in WORKING_ORDER_STATUSES and (
                    not node.get("orderLegCollection")
                    or any(
                        leg.get("instruction") not in {
                            "BUY_TO_OPEN", "SELL_TO_OPEN", "BUY_TO_CLOSE", "SELL_TO_CLOSE",
                        } or (_finite_float(leg.get("quantity")) or 0) <= 0
                        for leg in node["orderLegCollection"]
                    )
                )
                for node in nodes
            ):
                raise RuntimeError("Broker has a working order with unreadable legs")
        if len(nodes) != 1 and not (executed or statuses & WORKING_ORDER_STATUSES):
            if ids & known_ids:
                raise RuntimeError("Terminal broker tree contains a known order identity")
            # A terminal ancestor does not assign its identity to a different child.
            continue
        if len(ids) > 1:
            raise RuntimeError("Broker order has contradictory order ids")
        if ids:
            order_id = next(iter(ids))
            if order_id in relevant and order != relevant[order_id]:
                raise RuntimeError(f"Broker history conflicts for order {order_id}")
            relevant[order_id] = order
    if "" in unverified_executions:
        raise RuntimeError("Broker reported an execution without a unique order identity")
    if nonfinal_execution or any(
        order.get("status") != "FILLED" for order in unverified_executions.values()
    ):
        raise RuntimeError("Broker has unresolved execution on a non-FILLED order")
    if unresolved_working is not None:
        missing = unresolved_working - relevant.keys()
        if missing:
            raise RuntimeError("Previously active broker order omitted without terminal proof")
        unresolved_working.difference_update(
            key for key, order in relevant.items() if order["status"] in TERMINAL_ORDER_STATUSES
        )
    return relevant


def _runtime_entry_fill(intent: dict, underlying: str) -> BrokerFill:
    _, _, _, fill = _verified_entry_fill(
        intent, _entry_positions(intent), underlying=underlying, require_payload_symbols=True,
    )
    return fill


def _assert_finite_execution(fill: BrokerFill) -> None:
    if _execution_evidence_signature(fill.evidence) is None or not math.isfinite(
        fill.net_fill_price
    ):
        raise RuntimeError("Broker returned non-finite or incomplete execution evidence")


def _same_execution(left: BrokerFill, right: BrokerFill) -> bool:
    signature = _execution_evidence_signature(left.evidence)
    return signature is not None and signature == _execution_evidence_signature(right.evidence)


async def _sync_runtime_intents(
    intent_queries: OrderIntentQueries,
    read_intents: Callable[[], Awaitable[list[dict]]],
    intents: list[dict],
    orders: dict[str, dict],
    underlying: str,
    active_order_id: str | None = None,
) -> list[dict]:
    """Consume guarded writes without replacing refused evidence in the runtime view."""
    refused: dict[int, tuple[str, str]] = {}
    for intent in intents:
        order_id = _normalize_order_id(intent.get("broker_order_id"))
        order = orders.get(order_id)
        if order is None:
            continue
        status = order["status"]
        original_status = intent.get("status")
        payload = _json_dict(intent.get("raw_broker_payload"))

        if original_status == "FILLED" and status != "FILLED":
            continue  # Preserve the durable fill and evaluate both observations below.
        if original_status in PARTIAL_FILL_STATUSES and status != "FILLED":
            raise RuntimeError("Broker observation does not resolve the intent's partial fill")
        if original_status in CANCEL_PENDING_STATUSES and status in WORKING_ORDER_STATUSES:
            if active_order_id == order_id and intent.get("side") == "ENTRY":
                # A local cancellation request can predate a fill seen by the poller.
                # Leave it intact and verify the bounded handoff below.
                continue
            raise RuntimeError("Working broker status does not resolve the intent's pending cancel")
        if original_status in TERMINAL_ORDER_STATUSES and status not in TERMINAL_ORDER_STATUSES:
            continue
        if payload:
            _order_id_from_intent_and_payload(intent, payload, label=f"Intent {intent['id']}")
            if (
                order_has_execution(payload) and payload.get("status") != "FILLED"
                and status != "FILLED"
            ):
                raise RuntimeError("Intent retains unresolved execution on a non-FILLED order")
        if status == "FILLED":
            _check_execution_update(payload, order, order_id)
            observed = {**intent, "status": status, "raw_broker_payload": order}
            if intent.get("side") == "ENTRY":
                fill = _runtime_entry_fill(observed, underlying)
            else:
                fill = parse_broker_fill(order, intent.get("quantity"), order_id=order_id)
                _assert_finite_execution(fill)
            if original_status == "FILLED" and payload:
                if _order_symbols(payload) != _order_symbols(order) or not _same_execution(
                    fill, parse_broker_fill(
                        payload, intent.get("quantity"), order_id=order_id,
                    ),
                ):
                    raise RuntimeError(f"Broker executions conflict for order {order_id}")
                continue
        if original_status == status and payload == order:
            continue
        intent_id = int(intent["id"])
        result = await intent_queries.update_broker_status(intent_id, status, order)
        if not result.applied:
            if status == "FILLED":
                raise RuntimeError(f"Conflicting execution write for order {order_id}")
            if result.status is None:
                raise RuntimeError(f"Intent {intent_id} disappeared during broker status sync")
            refused[intent_id] = order_id, result.status
            continue
        if result.status != status:
            raise RuntimeError(f"Unexpected durable status after syncing order {order_id}")
        intent["status"] = status
        intent["raw_broker_payload"] = order
    if refused:
        # The winning write can have supplied a fill, its complete payload and/or the link.
        refreshed = await read_intents()
        refreshed_by_id = {int(row["id"]): row for row in refreshed}
        for intent_id, (order_id, status) in refused.items():
            row = refreshed_by_id.get(intent_id, {})
            if _normalize_order_id(row.get("broker_order_id")) != order_id:
                raise RuntimeError("Intent identity changed during broker status sync")
            if row.get("status") not in {status, "FILLED"}:
                raise RuntimeError("Refused status update conflicts with refreshed durable state")
        return refreshed
    return intents


def _runtime_exit_fill(order_id: str, order: dict, row: dict) -> BrokerFill:
    if (
        not order_id or _node_order_ids(order) != {order_id}
        or any(_node_order_ids(node) - {order_id} for node in walk_orders(order))
    ):
        raise RuntimeError("Closing execution has no unambiguous broker order id")
    _assert_fill_tree(order, order_id)
    if not closes_exactly(order, _open_trade_positions([row])):
        raise RuntimeError("Closing execution does not close the exact butterfly")
    fill = parse_broker_fill(order, row["quantity"], order_id=order_id)
    _assert_finite_execution(fill)
    entry_time = _parse_aware_datetime(row.get("entry_time"))
    if entry_time is None or any(
        _parse_aware_datetime(item["time"]) < entry_time
        for item in fill.evidence["executions"]
    ):
        raise RuntimeError("Closing execution cannot be attributed to this entry time")
    return fill


def _runtime_closed_by_fill(
    row: dict, exits: dict[str, dict], intents_by_order: dict[str, dict],
) -> str | None:
    metadata = _json_dict(row.get("metadata"))
    order_id = _normalize_order_id(metadata.get("exit_order_id"))
    order = exits.get(order_id)
    if order is None:
        return None
    intent = intents_by_order.get(order_id)
    if intent is not None and (
        intent.get("side") != "EXIT" or intent.get("trade_id") != row["id"]
    ):
        raise RuntimeError("Durable exit intent names a different trade")
    fill = _runtime_exit_fill(order_id, order, row)
    if (
        _parse_aware_datetime(row.get("exit_time")) != fill.execution_time
        or _finite_float(row.get("exit_price")) != fill.net_fill_price
    ):
        raise RuntimeError("Closing execution disagrees with the durable CLOSED trade")
    evidence = metadata.get("exit_broker_fill_evidence", metadata.get("broker_fill_evidence"))
    if evidence is not None and _execution_evidence_signature(evidence) != (
        _execution_evidence_signature(fill.evidence)
    ):
        raise RuntimeError("Closing executions disagree with the durable CLOSED trade")
    return order_id


def _working_close_signed_quantities(
    order: dict, expected: dict[str, float]
) -> dict[str, float] | None:
    """Return signed closing quantities if every leg closes a subset of *expected*."""
    totals: dict[str, float] = {}
    for node in walk_orders(order):
        for leg in node.get("orderLegCollection") or []:
            instrument = leg.get("instrument")
            if not isinstance(instrument, dict):
                return None
            symbol = instrument.get("symbol")
            held = expected.get(symbol, 0) if isinstance(symbol, str) else 0
            instruction = "SELL_TO_CLOSE" if held > 0 else "BUY_TO_CLOSE"
            qty = _finite_float(leg.get("quantity"))
            if not held or leg.get("instruction") != instruction or qty is None or qty <= 0:
                return None
            signed_delta = -qty if held > 0 else qty
            totals[symbol] = totals.get(symbol, 0.0) + signed_delta
    if not totals:
        return None
    if not all(abs(delta) <= abs(expected[sym]) + 1e-9 for sym, delta in totals.items()):
        return None
    return totals


def _conflicting_prior_execution_reason(
    intents: list[dict],
    by_order: dict[str, dict],
    orders: dict[str, dict],
    observed_fills: dict[str, dict],
    attempt: EntryAttemptSnapshot | None,
    latest: EntryAttemptSnapshot | None,
    rows: list[dict] = (),
) -> str | None:
    """Return a conflict reason when an unowned/unlinked prior execution exists."""
    owned_order_id = (
        attempt.order_id
        if attempt is not None
        else (
            latest.order_id
            if latest is not None
            and latest.outcome is EntryOutcome.SUCCEEDED
            and not latest.deadline_expired
            else None
        )
    )
    owned_intent_id = (
        attempt.intent_id
        if attempt is not None
        else (
            latest.intent_id
            if latest is not None
            and latest.outcome is EntryOutcome.SUCCEEDED
            and not latest.deadline_expired
            else None
        )
    )
    has_known_trade = bool(rows) or any(
        intent.get("side") == "ENTRY"
        and intent.get("status") == "FILLED"
        and intent.get("trade_id") is not None
        for intent in intents
    )
    for intent in intents:
        if intent.get("side") != "ENTRY" or intent.get("trade_id") is not None:
            continue
        if owned_intent_id is not None and intent.get("id") == owned_intent_id:
            continue
        payload = _json_dict(intent.get("raw_broker_payload"))
        if intent.get("status") == "FILLED" or order_has_execution(payload):
            return (
                f"Prior ENTRY intent {intent.get('id')} executed without a linked trade"
            )
    combined = {**orders, **observed_fills}
    for order_id, order in combined.items():
        if order_id not in observed_fills and not order_has_execution(order):
            continue
        if owned_order_id and order_id == owned_order_id:
            continue
        intent = by_order.get(order_id)
        if intent is not None:
            if intent.get("side") == "ENTRY" and (
                intent.get("trade_id") is None or intent.get("status") != "FILLED"
            ):
                return (
                    f"Prior ENTRY order {order_id} executed without a linked FILLED intent"
                )
            continue
        _, instructions, readable = _order_legs(order)
        if not (
            has_known_trade
            and readable
            and all(instr.endswith("_TO_CLOSE") for instr in instructions)
        ):
            return f"Unaccounted broker execution on order {order_id}"
    return None


class _RuntimeSnapshotConflictError(RuntimeError):
    """The account and durable state may have been read across a transition."""


async def _assert_runtime_broker_state(
    schwab: SchwabClientWrapper,
    underlying: str,
    today: dt.date,
    open_rows: list[dict] | None,
    intent_queries: OrderIntentQueries | None,
    trade_queries: TradeQueries | None,
    active_entry: ActiveEntry | None,
    active_monitor: ActiveMonitor | None,
    observed_fills: dict[str, dict],
    unresolved_working: set[str] | None,
    on_conflict: Callable[[str], None] | None = None,
) -> RuntimeAcceptance:
    if trade_queries is None and open_rows is None:
        raise RuntimeError("Runtime reconciliation requires a DB OPEN trade read")
    handoff: tuple[int, str] | None = None
    dates = {today}
    settled: dict[int, dict] = {}
    retried_conflict = False
    while True:
        before = active_entry.latest_snapshot() if active_entry else None
        if trade_queries is not None:
            rows = await trade_queries.get_open_trades(underlying)
        else:
            rows = open_rows or []
        dates.update(filter(None, (_parse_iso_date(row.get("trade_date")) for row in rows)))

        async def read_intents() -> list[dict]:
            if intent_queries is None:
                return []
            return [
                dict(intent)
                for day in sorted(dates)
                for intent in await intent_queries.intents_for_day(underlying, day)
            ]

        intents = await read_intents()
        positions = _broker_option_positions(await schwab.get_account_snapshot(), underlying)
        attempt = active_entry.snapshot() if active_entry else None
        if attempt is not None and attempt.order_id and active_entry is not None and positions:
            candidate = next((row for row in intents if row["id"] == attempt.intent_id), None)
            if candidate is None and intent_queries is not None:
                intents = await read_intents()
                candidate = next((row for row in intents if row["id"] == attempt.intent_id), None)
            if candidate is not None and positions == _entry_positions(candidate):
                active_entry.observe_fill(
                    attempt.intent_id, order_id=attempt.order_id, attempt_id=attempt.attempt_id,
                )
        history = await schwab.get_todays_orders()
        attempt = active_entry.snapshot() if active_entry else None
        if attempt is not None and attempt.order_id and active_entry is not None:
            candidate = next((row for row in intents if row["id"] == attempt.intent_id), None)
            if (
                any(
                    _node_order_ids(order) == {attempt.order_id} and order.get("status") == "FILLED"
                    for order in history
                )
                or (candidate is not None and positions and positions == _entry_positions(
                    candidate
                ))
            ):
                active_entry.observe_fill(
                    attempt.intent_id, order_id=attempt.order_id, attempt_id=attempt.attempt_id,
                )
        if intent_queries is not None and attempt is not None and attempt.order_id:
            if not any(
                row["id"] == attempt.intent_id
                and _normalize_order_id(row.get("broker_order_id")) == attempt.order_id
                for row in intents
            ):
                pre_by_order = _runtime_intents_by_order(intents)
                pre_known = set(pre_by_order) | {attempt.order_id}
                pre_orders = {
                    next(iter(_node_order_ids(o))): o
                    for o in history
                    if len(_node_order_ids(o)) == 1
                    and (
                        (_node_order_ids(o) & pre_known)
                        or not _order_symbols(o)
                        or any(_matches_underlying(s, underlying) for s in _order_symbols(o))
                    )
                }
                pre_conflict = _conflicting_prior_execution_reason(
                    intents,
                    pre_by_order,
                    pre_orders,
                    observed_fills,
                    attempt,
                    active_entry.latest_snapshot() if active_entry else None,
                    rows=rows,
                )
                if pre_conflict is not None:
                    if active_entry is not None:
                        active_entry.invalidate_admission(pre_conflict)
                    if on_conflict is not None:
                        on_conflict(pre_conflict)
                intents = await read_intents()  # The acknowledgement may have committed meanwhile.
                attempt = active_entry.snapshot()
        by_order = _runtime_intents_by_order(intents)
        known_ids = set(by_order)
        if attempt is not None and attempt.order_id:
            known_ids.add(attempt.order_id)
        if handoff is not None and unresolved_working is not None:
            # A direct poll can prove the exact order filled even if the history
            # endpoint now omits it. The link and live monitor are still required.
            durable = by_order.get(handoff[1])
            if durable and durable["id"] == handoff[0] and durable["status"] == "FILLED":
                _runtime_entry_fill(durable, underlying)
                unresolved_working.discard(handoff[1])
        orders = _runtime_orders(
            history, underlying, known_ids, observed_fills, unresolved_working,
        )
        conflict_reason = _conflicting_prior_execution_reason(
            intents,
            by_order,
            orders,
            observed_fills,
            attempt,
            active_entry.latest_snapshot() if active_entry else None,
            rows=rows,
        )
        if conflict_reason is not None:
            if active_entry is not None:
                active_entry.invalidate_admission(conflict_reason)
            if on_conflict is not None:
                on_conflict(conflict_reason)
        if intent_queries is not None:
            intents = await _sync_runtime_intents(
                intent_queries, read_intents, intents, orders, underlying,
                attempt.order_id if attempt else None,
            )
            by_order = _runtime_intents_by_order(intents)

        if active_entry is not None:
            latest = active_entry.latest_snapshot()
            if latest and (
                (before and before.is_active and latest.attempt_id != before.attempt_id)
                or (attempt and latest.attempt_id != attempt.attempt_id)
            ):
                raise RuntimeError("Entry attempt replaced during reconciliation")
            # The owner can finish inside any of the DB/broker awaits, before
            # wait_for_persistence starts. Only a later pass can recover a late fill.
            if latest and not latest.is_active and (
                before is None or before.is_active or before.attempt_id != latest.attempt_id
            ):
                if latest.deadline_expired:
                    raise TimeoutError(
                        f"entry intent {latest.intent_id} missed persistence deadline"
                    )
                if latest.outcome == EntryOutcome.SUCCEEDED and latest.order_id:
                    if handoff is not None:
                        raise RuntimeError("Multiple completed entries during reconciliation")
                    handoff = latest.intent_id, latest.order_id
                    continue
                if latest.outcome != EntryOutcome.CANCELLED or latest.deadline is not None:
                    raise RuntimeError("Entry owner failed during reconciliation")
                if not retried_conflict:
                    retried_conflict = True
                    continue
        attempt = active_entry.snapshot() if active_entry else None
        if attempt is not None:
            intent = next((row for row in intents if row["id"] == attempt.intent_id), None)
            if intent is None or intent.get("side") != "ENTRY":
                raise RuntimeError("Active entry has no matching durable intent")
            durable_id = _normalize_order_id(intent.get("broker_order_id"))
            order_id = attempt.order_id
            if durable_id and durable_id != order_id:
                raise RuntimeError("Active entry broker order id differs from its durable intent")
            if order_id and order_id in by_order and by_order[order_id]["id"] != intent["id"]:
                raise RuntimeError("Active entry broker order id belongs to a different intent")
            if order_id:
                observed = observed_fills.get(order_id)
                candidate = _entry_positions(intent)
                if observed is not None:
                    _runtime_entry_fill({
                        **intent, "broker_order_id": order_id, "status": "FILLED",
                        "raw_broker_payload": observed,
                    }, underlying)
                if intent["status"] == "FILLED" or observed is not None or positions == candidate:
                    if intent["status"] == "FILLED":
                        _runtime_entry_fill(intent, underlying)
                    if positions and positions != candidate:
                        raise RuntimeError("Active entry does not match exact broker positions")
                    if rows and (
                        len(rows) != 1 or _open_trade_positions(rows) != candidate
                        or intent.get("trade_id") not in (None, rows[0]["id"])
                    ):
                        raise RuntimeError("Active entry does not match the OPEN trade")
                    if handoff is not None:
                        raise RuntimeError("Entry owner changed while verifying the handoff")
                    # Reject competing orders/executions before waiting. A successful wait
                    # must go around again and prove the durable link and current management.
                    _assert_entry_wait_orders(orders, observed_fills, intents, order_id, intent)
                    if not await active_entry.wait_for_persistence(
                        attempt.intent_id, order_id, attempt_id=attempt.attempt_id,
                    ):
                        raise RuntimeError("Filled entry has no matching live owner")
                    handoff = (attempt.intent_id, order_id)
                    continue

        owner = active_monitor.ownership if active_monitor else None
        try:
            result = await _accept_runtime_state(
                schwab, trade_queries, underlying, today, rows, positions,
                intents, by_order, orders, observed_fills, owner, attempt, handoff, settled,
                unresolved_working,
            )
        except _RuntimeSnapshotConflictError:
            if retried_conflict or trade_queries is None:
                raise
            retried_conflict = True
            continue
        if result is None:
            # Settlement lookup performed I/O. Recheck broker state before using its proof.
            continue
        result.validate(active_monitor)
        return result


def _runtime_intents_by_order(intents: list[dict]) -> dict[str, dict]:
    orders: dict[str, dict] = {}
    for intent in intents:
        order_id = _normalize_order_id(intent.get("broker_order_id"))
        if order_id:
            if order_id in orders:
                raise RuntimeError(f"Several intents share broker order {order_id}")
            orders[order_id] = intent
    return orders


def _assert_entry_wait_orders(
    orders: dict[str, dict],
    fills: dict[str, dict],
    intents: list[dict],
    order_id: str,
    intent: dict,
) -> None:
    if any(
        key != order_id and order_statuses(order) & WORKING_ORDER_STATUSES
        for key, order in orders.items()
    ):
        raise RuntimeError("Additional working order during entry handoff")
    if any(
        row["id"] != intent["id"] and row["side"] == "ENTRY" and (
            row["status"] not in TERMINAL_ORDER_STATUSES
            or (row.get("trade_id") is None and (
                row["status"] == "FILLED"
                or _normalize_order_id(row.get("broker_order_id")) in fills
            ))
        )
        for row in intents
    ):
        raise RuntimeError("Competing ENTRY intent during handoff")
    for other in fills.keys() - _intent_order_ids(intents) - {order_id}:
        # A rapid operator close must still pass the full exit proof after the wait.
        if not closes_exactly(fills[other], _entry_positions(intent)):
            raise RuntimeError("Unowned execution during entry handoff")
    observed = orders.get(order_id)
    if (
        observed is not None
        and order_statuses(observed) & WORKING_ORDER_STATUSES
        and _entry_payload_signed_positions(observed, require_symbols=True)
        != _entry_positions(intent)
    ):
        raise RuntimeError("Working entry order does not match exact intended legs")


async def _accept_runtime_state(
    schwab: SchwabClientWrapper,
    trade_queries: TradeQueries | None,
    underlying: str,
    today: dt.date,
    rows: list[dict],
    positions: dict[str, float],
    intents: list[dict],
    by_order: dict[str, dict],
    orders: dict[str, dict],
    observed_fills: dict[str, dict],
    owner: tuple[int, asyncio.Task] | None,
    attempt: EntryAttemptSnapshot | None,
    handoff: tuple[int, str] | None,
    settled: dict[int, dict],
    unresolved_working: set[str] | None,
) -> RuntimeAcceptance | None:
    if len(rows) > 1:
        raise RuntimeError("Multiple OPEN trades require reconciliation")
    row = rows[0] if rows else None
    open_id = row["id"] if row else None
    expected = _open_trade_positions(rows)
    managed = owner is not None and owner[0] == open_id
    pending_entry = False
    if row and not managed:
        raise _RuntimeSnapshotConflictError("OPEN trade is unmanaged: no monitor owns it")

    if positions != expected and (positions or not row):
        if not row:
            raise _RuntimeSnapshotConflictError("Broker has positions with no OPEN trade")
        raise _RuntimeSnapshotConflictError("Broker/DB OPEN leg or quantity mismatch")

    aggregate_working_closes: dict[str, float] = {}
    for order_id, order in orders.items():
        if not order_statuses(order) & WORKING_ORDER_STATUSES:
            continue
        intent = by_order.get(order_id)
        if intent is not None:
            if intent.get("status") in TERMINAL_ORDER_STATUSES:
                raise _RuntimeSnapshotConflictError(
                    f"Working broker order {order_id} conflicts with final intent"
                )
            if (
                intent.get("side") == "EXIT" and managed and intent.get("trade_id") == open_id
                and closes_exactly(order, expected)
            ):
                deltas = _working_close_signed_quantities(order, expected)
                if deltas is None:
                    raise RuntimeError(
                        f"Working bot exit order {order_id} exceeds held {underlying} position"
                    )
                for sym, delta in deltas.items():
                    aggregate_working_closes[sym] = aggregate_working_closes.get(sym, 0.0) + delta
                continue
        if (
            attempt is not None and attempt.order_id == order_id and not attempt.owner_done
            and not attempt.owner_cancelled and not attempt.is_expired()
            and any(
                row["id"] == attempt.intent_id and row["side"] == "ENTRY"
                and _entry_payload_signed_positions(order, require_symbols=True)
                == _entry_positions(row)
                for row in intents
            )
        ):
            pending_entry = True
            continue
        if intent is None and managed and positions == expected:
            deltas = _working_close_signed_quantities(order, expected)
            if deltas is not None:
                for sym, delta in deltas.items():
                    aggregate_working_closes[sym] = aggregate_working_closes.get(sym, 0.0) + delta
                continue
        raise RuntimeError(f"Unknown or unowned active {underlying} order {order_id}")
    for sym, total_delta in aggregate_working_closes.items():
        held = expected.get(sym, 0.0)
        if (
            abs(total_delta) > abs(held) + 1e-9
            or (held > 0 and total_delta > 0)
            or (held < 0 and total_delta < 0)
        ):
            raise RuntimeError(
                f"Concurrent working close orders exceed held {underlying} position on {sym}"
            )

    entries: list[dict] = []
    exits = dict(observed_fills)
    for intent in intents:
        order_id = _normalize_order_id(intent.get("broker_order_id"))
        payload = _json_dict(intent.get("raw_broker_payload"))
        if payload:
            _order_id_from_intent_and_payload(intent, payload, label=f"Intent {intent['id']}")
            if order_has_execution(payload) and (
                intent["status"] != "FILLED" or payload.get("status") != "FILLED"
            ):
                raise RuntimeError("Intent has unresolved executed quantity")
        if intent["status"] != "FILLED":
            if order_id in observed_fills:
                raise RuntimeError(f"Broker fill {order_id} has no durable FILLED intent")
            if intent["status"] in TERMINAL_ORDER_STATUSES:
                continue
            if intent.get("side") == "ENTRY":
                if (
                    attempt is None or attempt.intent_id != intent["id"] or attempt.owner_done
                    or attempt.owner_cancelled or attempt.is_expired() or row
                ):
                    raise RuntimeError("Unresolved ENTRY intent has no current entry owner")
                pending_entry = True
            elif intent.get("side") != "EXIT" or intent.get("trade_id") != open_id or not managed:
                raise RuntimeError("Unresolved EXIT intent has no current monitor")
            elif not positions and not (
                intent["status"] == "REPLACED" and orders.get(order_id, {}).get("status")
                == "REPLACED"
            ):
                raise _RuntimeSnapshotConflictError(
                    "Broker is flat while its monitor's exit order outcome is unresolved"
                )
            continue
        observed = orders.get(order_id)
        if observed is not None and observed.get("status") != "FILLED":
            raise _RuntimeSnapshotConflictError(
                f"Filled {intent['side'].lower()} intent {intent['id']} conflicts with "
                f"broker status {observed.get('status')} for order {order_id}"
            )
        if intent.get("side") == "ENTRY":
            fill = _runtime_entry_fill(intent, underlying)
            if order_id in observed_fills and not _same_execution(fill, parse_broker_fill(
                observed_fills[order_id], intent["quantity"], order_id=order_id,
            )):
                raise RuntimeError(f"Durable ENTRY executions disagree for order {order_id}")
            entries.append(intent)
            exits.pop(order_id, None)
        elif payload:
            if order_id in exits and not _same_execution(
                parse_broker_fill(payload, intent["quantity"], order_id=order_id),
                parse_broker_fill(exits[order_id], intent["quantity"], order_id=order_id),
            ):
                raise RuntimeError(f"Durable EXIT executions disagree for order {order_id}")
            exits[order_id] = payload
        elif order_id not in exits:
            raise RuntimeError("FILLED EXIT intent has no execution evidence")

    if handoff is not None and not any(
        (int(entry["id"]), _normalize_order_id(entry.get("broker_order_id"))) == handoff
        for entry in entries
    ):
        raise RuntimeError("Completed entry has no matching durable FILLED intent")

    linked = [entry.get("trade_id") for entry in entries]
    if None in linked or len(set(linked)) != len(linked):
        raise _RuntimeSnapshotConflictError(
            "Filled entry with no OPEN trade link or duplicate links"
        )

    # An earlier rapid close still needs its exact durable record and independent exit.
    closed = []
    if trade_queries is not None and (exits or any(trade_id != open_id for trade_id in linked)):
        dates = {today, *filter(None, (_parse_iso_date(i.get("trade_date")) for i in intents))}
        closed = [
            trade for day in sorted(dates)
            for trade in await trade_queries.get_trades_for_date(day, underlying)
            if trade.get("status") == "CLOSED"
        ]
        # Never certify recovery using the snapshot from before a slow close lookup.
        fresh_positions = _broker_option_positions(await schwab.get_account_snapshot(), underlying)
        fresh_orders = _runtime_orders(
            await schwab.get_todays_orders(), underlying, set(by_order), observed_fills,
            unresolved_working,
        )
        if fresh_positions != positions or fresh_orders != orders:
            raise _RuntimeSnapshotConflictError("Broker evidence changed during close verification")
    closed_by_id = {trade["id"]: trade for trade in closed}
    consumed_exits: set[str] = set()
    verified_closed_ids: set[int] = set()
    for entry in entries:
        trade_id = entry["trade_id"]
        trade = row if trade_id == open_id else closed_by_id.get(trade_id)
        if trade is None:
            raise _RuntimeSnapshotConflictError(
                f"Filled entry intent {entry['id']} with no OPEN trade or proven close"
            )
        _assert_entry_matches_open_trade(
            entry, {**trade, "status": "OPEN"}, _open_trade_positions([trade]), underlying,
        )
        if trade_id != open_id:
            meta_exit_id = _normalize_order_id(
                _json_dict(trade.get("metadata")).get("exit_order_id")
            )
            if meta_exit_id and meta_exit_id in consumed_exits:
                raise RuntimeError("Multiple CLOSED trades share the same exit execution")
            exit_id = _runtime_closed_by_fill(trade, exits, by_order)
            if exit_id is None:
                if settled.get(trade_id) == trade:
                    verified_closed_ids.add(trade_id)
                    continue
                if trade_id not in settled and await _expired_trade_has_broker_settlement(
                    schwab, trade, today, include_today=True,
                ):
                    settled[trade_id] = trade
                    return None
                raise _RuntimeSnapshotConflictError(
                    f"Filled entry intent {entry['id']} has no proven exit"
                )
            exits.pop(exit_id)
            consumed_exits.add(exit_id)
            verified_closed_ids.add(trade_id)

    for trade in closed:
        if trade["id"] in verified_closed_ids:
            continue
        meta_exit_id = _normalize_order_id(_json_dict(trade.get("metadata")).get("exit_order_id"))
        if meta_exit_id and meta_exit_id in consumed_exits:
            raise RuntimeError("Multiple CLOSED trades share the same exit execution")
        exit_id = _runtime_closed_by_fill(trade, exits, by_order)
        if exit_id is not None:
            exits.pop(exit_id)
            consumed_exits.add(exit_id)

    if row and not positions:
        if len(exits) == 1:
            order_id, order = next(iter(exits.items()))
            intent = by_order.get(order_id)
            if intent is not None and (
                intent.get("side") != "EXIT" or intent.get("trade_id") != open_id
            ):
                raise RuntimeError("Filled exit intent belongs to a different trade")
            _runtime_exit_fill(order_id, order, row)
            if any(order_statuses(order) & WORKING_ORDER_STATUSES for order in orders.values()):
                raise RuntimeError("A working order remains after the closing execution")
            return RuntimeAcceptance(owner)
        if not exits:
            if settled.get(open_id) == row:
                return RuntimeAcceptance(owner)
            if open_id not in settled and await _expired_trade_has_broker_settlement(
                schwab, row, today, include_today=True,
            ):
                settled[open_id] = row
                return None
        raise _RuntimeSnapshotConflictError(
            "DB has an OPEN trade but broker is flat without a proven close"
        )
    if exits:
        raise _RuntimeSnapshotConflictError(
            "Broker execution has no matching close or durable trade"
        )
    return RuntimeAcceptance(owner if row else None, pending_entry)

async def _check_startup_executions(
    schwab: SchwabClientWrapper,
    underlying: str,
    today: dt.date,
    rows: list[dict],
    positions: dict[str, float],
    intents: list[dict],
    fills: dict[str, dict],
    trades: TradeQueries | None,
) -> None:
    """Account for every execution before allowing any startup-only trade repair."""
    by_order = _runtime_intents_by_order(intents)
    open_id = rows[0]["id"] if rows and rows[0].get("id") is not None else None
    historical = []
    for intent in intents:
        payload = _json_dict(intent.get("raw_broker_payload"))
        order_id = _normalize_order_id(intent.get("broker_order_id"))
        if intent.get("status") != "FILLED":
            if order_has_execution(payload) or order_id in fills:
                raise RuntimeError("Unresolved execution on non-FILLED startup intent")
            continue
        if not order_id:
            raise RuntimeError("FILLED startup intent missing broker order id")
        if intent.get("side") == "ENTRY":
            if intent.get("trade_id") is None:
                if not positions:
                    raise RuntimeError("Unlinked FILLED entry while broker is flat")
            elif intent["trade_id"] != open_id:
                historical.append(intent)
            elif not positions:
                # Even when flat, validate the original entry before exit repair.
                _assert_entry_matches_open_trade(
                    intent, rows[0], _open_trade_positions(rows), underlying,
                )
            fills.pop(order_id, None)
        elif intent.get("side") == "EXIT":
            _assert_fill_tree(payload, order_id)
            if open_id is not None and intent.get("trade_id") == open_id:
                if positions:
                    raise RuntimeError("Exit execution conflicts with held broker positions")
                _runtime_exit_fill(order_id, payload, rows[0])
                fills.pop(order_id, None)
            else:
                fills[order_id] = payload

    if not historical and not fills:
        return
    if trades is None:
        raise RuntimeError("Unaccounted broker execution: DB has no OPEN trade or proven close")
    closed = {
        row["id"]: row for row in await trades.get_trades_for_date(today, underlying)
        if row.get("status") == "CLOSED"
    }
    verified_closed_ids: set[int] = set()
    consumed_exits: set[str] = set()
    for intent in historical:
        row = closed.get(intent["trade_id"])
        if row is None:
            raise RuntimeError("FILLED entry has no durable matching trade")
        _assert_entry_matches_open_trade(
            intent, {**row, "status": "OPEN"}, _open_trade_positions([row]), underlying,
        )
        meta_exit_id = _normalize_order_id(_json_dict(row.get("metadata")).get("exit_order_id"))
        if meta_exit_id and meta_exit_id in consumed_exits:
            raise RuntimeError("Multiple CLOSED trades share the same exit execution")
        exit_id = _runtime_closed_by_fill(row, fills, by_order)
        if exit_id is not None:
            fills.pop(exit_id)
            consumed_exits.add(exit_id)
            verified_closed_ids.add(row["id"])
        elif await _expired_trade_has_broker_settlement(schwab, row, today, include_today=True):
            verified_closed_ids.add(row["id"])
        else:
            raise RuntimeError("Historical FILLED entry has no proven close")
    for row in closed.values():
        if row["id"] in verified_closed_ids:
            continue
        meta_exit_id = _normalize_order_id(_json_dict(row.get("metadata")).get("exit_order_id"))
        if meta_exit_id and meta_exit_id in consumed_exits:
            raise RuntimeError("Multiple CLOSED trades share the same exit execution")
        exit_id = _runtime_closed_by_fill(row, fills, by_order)
        if exit_id:
            fills.pop(exit_id)
            consumed_exits.add(exit_id)
    if fills:
        raise RuntimeError("Unaccounted broker execution at startup")


async def _assert_broker_state_matches_db(
    schwab: SchwabClientWrapper,
    underlying: str,
    open_rows: list[dict] | None,
    intent_queries: OrderIntentQueries | None = None,
    trade_queries: TradeQueries | None = None,
    trade_date: dt.date | None = None,
    allow_repair: bool = True,
    active_entry: ActiveEntry | None = None,
    active_monitor: ActiveMonitor | None = None,
    *,
    monitored_trade_id: int | None = None,
    unverified_executions: dict[str, dict] | None = None,
    unresolved_working: set[str] | None = None,
    on_conflict: Callable[[str], None] | None = None,
) -> RuntimeAcceptance | None:
    """Check live state. Only startup may repair a fill the DB missed.

    The legacy monitored_trade_id hint cannot establish ownership.
    """
    today = trade_date or session_date()
    if not allow_repair:
        return await _assert_runtime_broker_state(
            schwab, underlying, today, open_rows, intent_queries, trade_queries,
            active_entry, active_monitor,
            unverified_executions if unverified_executions is not None else {}, unresolved_working,
            on_conflict=on_conflict,
        )
    assert open_rows is not None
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
    todays_orders = await schwab.get_todays_orders()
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
        # Record known working nodes for the operator even though this process
        # cannot adopt them. Never overwrite execution evidence on this path.
        by_order = _runtime_intents_by_order(intents)
        for tree in unsafe_known:
            for node in walk_orders(tree):
                ids = _node_order_ids(node)
                intent = by_order.get(next(iter(ids))) if len(ids) == 1 else None
                if (
                    intent and node.get("status") in WORKING_ORDER_STATUSES
                    and intent["status"] not in TERMINAL_ORDER_STATUSES
                    and not order_has_execution(_json_dict(intent.get("raw_broker_payload")))
                ):
                    await intent_queries.update_broker_status(intent["id"], node["status"], node)
        raise RuntimeError(
            f"Broker has {len(unsafe_known)} partial/cancel-pending"
            f"{'/working' if allow_repair else ''} bot-owned "
            f"{underlying} order(s); manual reconciliation required"
        )

    if len(open_rows) > 1:
        raise RuntimeError("Multiple OPEN trades require manual reconciliation")
    fills: dict[str, dict] = {}
    _runtime_orders(todays_orders, underlying, known_order_ids, fills)
    if intent_queries is not None:
        _assert_unique_entry_intent_identity(intents)
        intent_by_order_id = _runtime_intents_by_order(intents)
        for top_order in todays_orders:
            for order in walk_orders(top_order):
                node_ids = _node_order_ids(order)
                if len(node_ids) > 1:
                    raise RuntimeError(
                        f"Broker order has contradictory order ids: "
                        f"{', '.join(sorted(node_ids))}"
                    )
                order_id = next(iter(node_ids), "")
                intent = intent_by_order_id.get(order_id)
                if intent is None or not order.get("status"):
                    continue
                broker_status = str(order["status"])
                # A final intent never reopens: Schwab lists an order edited in ToS as
                # REPLACED all session, and the runbook closes that intent by hand. A
                # still-live order is refused below from Schwab's own status.
                if (
                    intent.get("status") in TERMINAL_ORDER_STATUSES - {"FILLED"}
                    and broker_status not in TERMINAL_ORDER_STATUSES
                ):
                    continue
                if (
                    allow_repair
                    and intent.get("status") == "FILLED"
                    and broker_status != "FILLED"
                ):
                    raise RuntimeError(
                        f"Broker status {broker_status} for order {order_id} conflicts with "
                        f"FILLED intent {intent['id']}; manual reconciliation required"
                    )
                if allow_repair and intent.get("raw_broker_payload"):
                    existing_payload = _json_dict(intent.get("raw_broker_payload"))
                    existing_ids = _node_order_ids(existing_payload)
                    contradictory = sorted(eid for eid in existing_ids if eid != order_id)
                    if contradictory:
                        raise RuntimeError(
                            f"Intent {intent['id']} stored payload order id(s) "
                            f"{', '.join(contradictory)} contradict broker order id {order_id}; "
                            "manual reconciliation required"
                        )
                    _check_execution_update(existing_payload, order, order_id)
                update_result = await intent_queries.update_broker_status(
                    int(intent["id"]), broker_status, order
                )
                if isinstance(update_result, IntentStatusUpdate) and (
                    not update_result.applied or update_result.status != broker_status
                ):
                    raise RuntimeError("Startup intent status write refused")
                intent["status"] = broker_status
                intent["raw_broker_payload"] = order

    _assert_unique_entry_intent_identity(intents)
    await _check_startup_executions(
        schwab, underlying, today, open_rows, broker_positions, intents, fills, trade_queries,
    )
    entries = [
        row for row in intents
        if row.get("side") == "ENTRY" and row.get("status") == "FILLED"
    ]
    if broker_positions and not open_rows:
        unlinked = [row for row in entries if row.get("trade_id") is None]
        if allow_repair and trade_queries is not None and len(unlinked) == 1:
            _assert_unique_entry_intent_identity(intents)
            _assert_no_competing_startup_intents(intents, [], todays_orders, underlying)
            if _parse_iso_date(unlinked[0].get("trade_date")) != today:
                raise RuntimeError("Entry intent date differs from startup session")
            repaired = await _repair_filled_entry_intent(
                unlinked[0],
                broker_positions,
                trade_queries,
                underlying=underlying,
            )
            intent_id = int(repaired["id"])
            trade_id = int(repaired["trade_id"])
            order_id = str(repaired["broker_order_id"])
            if intent_queries is not None:
                await intent_queries.link_trade(intent_id, trade_id)
                await _verify_durable_entry_recovery(
                    trade_queries,
                    intent_queries,
                    underlying,
                    today,
                    intent_id,
                    trade_id,
                    order_id,
                    broker_positions,
                    todays_orders,
                )
            log.warning(
                "broker_filled_entry_repaired",
                intent_id=intent_id,
                trade_id=trade_id,
                order_id=order_id,
            )
            return
        raise RuntimeError(
            f"Broker has {len(broker_positions)} {underlying} option position(s) "
            "but DB has no OPEN trade"
        )
    if open_rows and not broker_positions:
        filled_exits = [
            intent for intent in intents
            if intent.get("side") == "EXIT"
            and intent.get("status") == "FILLED"
            and intent.get("trade_id") in {row.get("id") for row in open_rows}
        ]
        if trade_queries is not None and len(open_rows) == 1 and len(filled_exits) == 1:
            _assert_no_competing_startup_intents(intents, open_rows, todays_orders, underlying)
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
            _assert_no_competing_startup_intents(intents, open_rows, todays_orders, underlying)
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
        if broker_positions and open_rows and entries:
            _assert_unique_entry_intent_identity(intents)
            open_id = open_rows[0].get("id")
            linked_to_open = [row for row in entries if row.get("trade_id") == open_id]
            unlinked = [row for row in entries if row.get("trade_id") is None]
            if len(linked_to_open) > 1 or len(unlinked) > 1 or (linked_to_open and unlinked):
                raise RuntimeError(
                    f"Ambiguous FILLED entry intents for OPEN {underlying} trade {open_id}; "
                    "manual reconciliation required"
                )
            if linked_to_open:
                _assert_entry_matches_open_trade(
                    linked_to_open[0],
                    open_rows[0],
                    broker_positions,
                    underlying,
                )
            elif unlinked:
                if (
                    len(open_rows) != 1
                    or open_id is None
                    or trade_queries is None
                    or intent_queries is None
                ):
                    raise RuntimeError(
                        f"Cannot safely link filled entry intent {unlinked[0].get('id')} "
                        f"to OPEN {underlying} trade; manual reconciliation required"
                    )
                _assert_no_competing_startup_intents(
                    intents, open_rows, todays_orders, underlying
                )
                order_id = _assert_entry_matches_open_trade(
                    unlinked[0],
                    open_rows[0],
                    broker_positions,
                    underlying,
                )
                intent_id = int(unlinked[0]["id"])
                trade_id = int(open_id)
                await intent_queries.link_trade(intent_id, trade_id)
                await _verify_durable_entry_recovery(
                    trade_queries,
                    intent_queries,
                    underlying,
                    today,
                    intent_id,
                    trade_id,
                    order_id,
                    broker_positions,
                    todays_orders,
                )
                log.warning(
                    "broker_filled_entry_link_repaired",
                    intent_id=intent_id,
                    trade_id=trade_id,
                    order_id=order_id,
                )
        _assert_no_competing_startup_intents(intents, open_rows, todays_orders, underlying)


async def _reconcile_broker_state(
    schwab: SchwabClientWrapper,
    underlying: str,
    open_rows: list[dict] | None,
    intent_queries: OrderIntentQueries | None,
    trade_queries: TradeQueries | None,
    critical_notifier: AlertmanagerNotifier | None,
    trade_date: dt.date | None = None,
    allow_repair: bool = True,
    active_entry: ActiveEntry | None = None,
    active_monitor: ActiveMonitor | None = None,
    *,
    monitored_trade_id: int | None = None,
    unverified_executions: dict[str, dict] | None = None,
    unresolved_working: set[str] | None = None,
    on_conflict: Callable[[str], None] | None = None,
) -> RuntimeAcceptance | None:
    try:
        if allow_repair and open_rows is None:
            if trade_queries is None:
                raise RuntimeError("trade queries are required for runtime reconciliation")
            open_rows = await trade_queries.get_open_trades(underlying)
        return await _assert_broker_state_matches_db(
            schwab,
            underlying,
            open_rows,
            intent_queries,
            trade_queries,
            trade_date,
            allow_repair,
            active_entry,
            active_monitor,
            monitored_trade_id=monitored_trade_id,
            unverified_executions=unverified_executions,
            unresolved_working=unresolved_working,
            on_conflict=on_conflict,
        )
    except Exception:
        if critical_notifier:
            await critical_notifier.notify_critical("reconciliation_failure")
        raise


async def _can_manage_unlinked_entry(
    schwab: SchwabClientWrapper,
    underlying: str,
    today: dt.date,
    rows: list[dict],
    intents: OrderIntentQueries,
    trades: TradeQueries,
) -> bool:
    """Authorize monitoring only. No link, entry, readiness or resolution authority."""
    if len(rows) != 1 or await trades.get_open_trades(underlying) != rows:
        return False
    row = rows[0]
    entered = _parse_aware_datetime(row.get("entry_time"))
    if (
        row.get("status") != "OPEN" or row.get("underlying") != underlying
        or _parse_iso_date(row.get("trade_date")) != today
        or entered is None or entered.astimezone(EASTERN).date() != today
        or (_finite_float(row.get("entry_price")) or 0) <= 0
        or _positive_int(row.get("quantity")) is None
        or await intents.active_exit_intents_for_trades(underlying, [row["id"]])
    ):
        return False
    current = await intents.intents_for_day(underlying, today)
    entries = [i for i in current if i["status"] == "FILLED"]
    if len(entries) != 1 or any(
        i["status"] not in TERMINAL_ORDER_STATUSES
        or (
            i["status"] != "FILLED" and order_has_execution(_json_dict(i.get("raw_broker_payload")))
        )
        for i in current
    ):
        return False
    entry = entries[0]
    expected = _open_trade_positions(rows)
    candidate = _json_dict(entry.get("candidate_snapshot"))
    if (
        entry["side"] != "ENTRY" or entry.get("trade_id") is not None
        or _entry_positions(entry) != expected or row.get("direction") not in {"PUT", "CALL"}
        or candidate.get("direction") != row["direction"]
        or any(
            _finite_float(row.get(key)) is None
            or _finite_float(row[key]) != _finite_float(candidate.get(key))
            for key in ("wing_width", "lower_strike", "center_strike", "upper_strike")
        )
    ):
        return False
    positions = _broker_option_positions(await schwab.get_account_snapshot(), underlying)
    fills: dict[str, dict] = {}
    orders = _runtime_orders(
        await schwab.get_todays_orders(), underlying, _intent_order_ids(current), fills,
    )
    if positions != expected or any(
        order["status"] not in TERMINAL_ORDER_STATUSES for order in orders.values()
    ):
        return False
    order_id = _normalize_order_id(entry.get("broker_order_id"))
    return not fills or (
        set(fills) == {order_id}
        and _entry_payload_signed_positions(fills[order_id], require_symbols=True) == expected
    )


async def _startup_live_rows(
    schwab: SchwabClientWrapper,
    underlying: str,
    today: dt.date,
    rows: list[dict],
    intents: OrderIntentQueries,
    trades: TradeQueries,
    gate: BrokerStateGate,
    notifier: AlertmanagerNotifier | None,
) -> list[dict]:
    try:
        await _reconcile_broker_state(schwab, underlying, rows, intents, trades, None, today)
    except Exception as exc:
        gate.set_unsafe(str(exc))
        set_readiness("broker_reconciliation_unsafe")
        try:
            if isinstance(exc, RuntimeError) and await _can_manage_unlinked_entry(
                schwab, underlying, today, rows, intents, trades,
            ):
                log.error("managing_unlinked_trade", trade_id=rows[0]["id"], error=str(exc))
                gate.requires_review = True
                # The supervised reconciler alerts once the monitor has been scheduled.
                return rows
        finally:
            if notifier and not gate.requires_review:
                await notifier.notify_critical("reconciliation_failure")
        raise
    rows = await trades.get_open_trades(underlying)
    if rows:
        # Resolve startup alerts only after runtime has verified the adopted monitor.
        gate.startup_pending = True
        gate.set_unsafe("Awaiting recovered monitor verification")
    elif notifier:
        for condition in ("reconciliation_failure", "broker_ambiguity", "settlement_failure"):
            await notifier.resolve_critical(condition)
    return rows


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
    active_entry: ActiveEntry | None = None,
) -> None:
    # An omitted history record cannot account for a previously observed execution.
    unverified_executions: dict[str, dict] = {}
    unresolved_working: set[str] = set()

    def latch_runtime_conflict(reason: str) -> None:
        gate.set_unsafe(reason)
        set_readiness("broker_reconciliation_unsafe")
        if active_entry is not None:
            active_entry.invalidate_admission(reason)

    async def recheck_broker_state() -> RuntimeAcceptance:
        fresh = await _reconcile_broker_state(
            schwab,
            underlying,
            None,
            intent_queries,
            trade_queries,
            None,
            allow_repair=False,
            active_entry=active_entry,
            active_monitor=active_monitor,
            unverified_executions=unverified_executions,
            unresolved_working=unresolved_working,
            on_conflict=latch_runtime_conflict,
        )
        if gate.requires_review:
            raise RuntimeError("Recovered trade requires manual entry reconciliation")
        assert fresh is not None
        fresh.validate(active_monitor)
        return fresh

    while True:
        gate_revision = gate.revision
        try:
            acceptance = await recheck_broker_state()
            proven = acceptance.unproven_reason(active_monitor) is None
            if not acceptance.pending_entry and gate.revision == gate_revision:
                if critical_notifier and proven:
                    try:
                        await critical_notifier.retry_pending_resolutions()
                    except Exception as exc:
                        log.error("broker_resolution_retry_failed", error=str(exc))
                    acceptance.validate(active_monitor)
                    if gate.revision == gate_revision:
                        acceptance = await recheck_broker_state()
                        proven = acceptance.unproven_reason(active_monitor) is None
                if (
                    gate.unsafe
                    and not acceptance.pending_entry
                    and proven
                    and gate.revision == gate_revision
                ):
                    if critical_notifier:
                        conditions = ["reconciliation_failure"]
                        if gate.startup_pending:
                            conditions.extend(("broker_ambiguity", "settlement_failure"))
                        for condition in conditions:
                            acceptance.validate(active_monitor, require_proven=True)
                            if acceptance.pending_entry or gate.revision != gate_revision:
                                break
                            try:
                                await critical_notifier.resolve_critical(condition)
                            except Exception as exc:
                                log.error("broker_resolution_failed", error=str(exc))
                            acceptance.validate(active_monitor)
                            if gate.revision != gate_revision:
                                break
                            acceptance = await recheck_broker_state()
                            proven = acceptance.unproven_reason(active_monitor) is None
                            if acceptance.pending_entry or not proven:
                                break
                    if (
                        proven
                        and not acceptance.pending_entry
                        and gate.revision == gate_revision
                    ):
                        acceptance.validate(active_monitor, require_proven=True)
                        gate.clear()
                        clear_readiness("broker_reconciliation_unsafe")
                        log.info("broker_state_gate_cleared")
                if (
                    not gate.unsafe
                    and not acceptance.pending_entry
                    and proven
                    and gate.revision == gate_revision
                ):
                    unverified_executions.clear()
                    unresolved_working.clear()
        except Exception as e:
            latch_runtime_conflict(str(e))
            log.error("broker_state_unsafe", error=str(e))
            if critical_notifier:
                try:
                    await critical_notifier.notify_critical("reconciliation_failure")
                except Exception as exc:
                    log.error("broker_reconciliation_notification_failed", error=str(exc))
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


ENTRY_LOOP_CLOSED_SLEEP_SECONDS = 30.0
ENTRY_LOOP_IDLE_SLEEP_SECONDS = 15.0
ENTRY_WAKEUP_BUFFER_SECONDS = 0.05


def _as_utc_aware(value: dt.datetime) -> dt.datetime:
    return (
        value.replace(tzinfo=dt.timezone.utc)
        if value.tzinfo is None
        else value.astimezone(dt.timezone.utc)
    )


def _check_market_open(at: dt.datetime) -> bool:
    """Evaluate ``is_market_open`` at ``at`` while supporting zero-arg test mocks."""
    try:
        params = inspect.signature(is_market_open).parameters.values()
    except (TypeError, ValueError):
        return is_market_open()
    accepts_positional = any(
        param.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for param in params
    )
    if accepts_positional:
        return is_market_open(at)
    return is_market_open()


def _market_closed_sleep_seconds(
    now_utc_dt: dt.datetime,
    entry_settings: Any = None,
    *,
    default_seconds: float = ENTRY_LOOP_CLOSED_SLEEP_SECONDS,
) -> float:
    """Closed-market sleep for ``entry_loop``, clamped to wake cleanly at market open.

    On trading days within ``default_seconds`` before the 09:30 ET cash open, clamp the
    sleep to ``until_open + 0.05s`` (capped at ``default_seconds``) so the loop transitions
    promptly into ``is_market_open() == True`` and an ``entry.start_time`` of ``09:30``
    never overshoots by up to 30 seconds. Non-trading days and post-close times (including
    early-close sessions) always return ``default_seconds``.
    """
    _ = entry_settings
    now_aware = _as_utc_aware(now_utc_dt)
    now_et = now_aware.astimezone(EASTERN)
    if not is_trading_day(now_et.date()):
        return default_seconds

    market_open_et = dt.datetime.combine(now_et.date(), MARKET_OPEN, tzinfo=EASTERN)
    until_open = (market_open_et.astimezone(dt.timezone.utc) - now_aware).total_seconds()
    if 0.0 < until_open < default_seconds:
        return min(default_seconds, until_open + ENTRY_WAKEUP_BUFFER_SECONDS)
    return default_seconds


def _entry_loop_sleep_seconds(
    now_utc_dt: dt.datetime,
    entry_settings: Any,
    *,
    default_seconds: float = ENTRY_LOOP_IDLE_SLEEP_SECONDS,
    active_trade_open: bool = False,
    attempt_started_at: dt.datetime | None = None,
) -> float:
    """Idle sleep for ``entry_loop``, clamped so wakeup aligns to ``entry.start_time``.

    When no trade is open and ``now_utc_dt`` is within ``default_seconds`` before today's
    configured ``entry.start_time``, clamp the sleep to ``until_start + 0.05s`` (capped
    at ``default_seconds``) so the first entry attempt lands cleanly inside the entry
    window instead of sleeping randomly past ``start_time``.

    If ``attempt_started_at`` was captured before ``entry.start_time`` and ``now_utc_dt``
    crossed ``entry.start_time`` before returning, sleep only the short wakeup buffer so
    the loop retries immediately inside the window without spinning on subsequent cycles.
    """
    if active_trade_open or entry_settings is None:
        return default_seconds

    start_time_str = getattr(entry_settings, "start_time", None)
    tz_name = getattr(entry_settings, "timezone", None)
    if not isinstance(start_time_str, str) or not isinstance(tz_name, str):
        return default_seconds

    try:
        zone = ZoneInfo(tz_name)
        start_time = dt.time.fromisoformat(start_time_str)
    except (ValueError, KeyError, TypeError):
        return default_seconds

    now_aware = _as_utc_aware(now_utc_dt)
    now_local = now_aware.astimezone(zone)
    entry_start_local = dt.datetime.combine(now_local.date(), start_time, tzinfo=zone)
    entry_start_utc = entry_start_local.astimezone(dt.timezone.utc)
    until_start = (entry_start_utc - now_aware).total_seconds()

    if 0.0 < until_start < default_seconds:
        return min(default_seconds, until_start + ENTRY_WAKEUP_BUFFER_SECONDS)

    if attempt_started_at is not None:
        started_aware = _as_utc_aware(attempt_started_at)
        if started_aware < entry_start_utc <= now_aware:
            return min(default_seconds, ENTRY_WAKEUP_BUFFER_SECONDS)

    return default_seconds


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
    active_entry: ActiveEntry | None = None,
) -> None:
    """Periodically attempt entries during the entry window."""
    def latch_expired_entry(intent_id: int) -> None:
        log.error("entry_persistence_late", intent_id=intent_id)
        if broker_gate is not None:
            broker_gate.set_unsafe("Entry persistence deadline expired")
        set_readiness("broker_reconciliation_unsafe")

    def latch_unsafe_entry(reason: str) -> None:
        if broker_gate is not None:
            broker_gate.set_unsafe(reason)
        set_readiness("broker_order_state_unsafe")

    if active_entry is not None:
        active_entry.on_expiry = latch_expired_entry
        active_entry.on_unsafe = latch_unsafe_entry
    active_trade: TradeRecord | None = recovered_trade
    monitor_task: asyncio.Task | None = None
    consecutive_errors = 0

    try:
        if recovered_trade is not None and recovered_candidate is not None:
            log.info("resuming_monitor_for_recovered_trade", trade_id=recovered_trade.trade_id)
            monitor_kwargs: dict[str, Any] = {"recovered_peak": recovered_peak}
            if active_monitor is not None and active_monitor.tracks_progress:
                monitor_kwargs["monitor_progress"] = active_monitor
            monitor_task = asyncio.create_task(
                position_service.monitor_loop(
                    recovered_trade,
                    recovered_candidate,
                    **monitor_kwargs,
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
                live = position_service.config.execution.paper_trading is False
                exc = (
                    RuntimeError("monitor task was cancelled")
                    if live and monitor_task.cancelled() else monitor_task.exception()
                )
                if exc:
                    log.error("monitor_task_error", error=str(exc))
                    # A live monitor that died for any reason may leave its fly open at the
                    # broker; re-arming would only drop it silently (one trade a day).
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
                        if broker_gate is not None:
                            broker_gate.set_unsafe(str(exc))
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

            market_check_now = now_utc()
            if not _check_market_open(market_check_now):
                entry_settings = getattr(getattr(trade_service, "config", None), "entry", None)
                await asyncio.sleep(_market_closed_sleep_seconds(market_check_now, entry_settings))
                continue

            attempt_started_at: dt.datetime | None = None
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
                    if active_entry is not None and broker_gate is not None:
                        revision = broker_gate.revision
                        admission_epoch = active_entry.admission_epoch
                        active_entry.can_submit = lambda: (
                            not broker_gate.unsafe
                            and broker_gate.revision == revision
                            and active_entry.admission_epoch == admission_epoch
                        )
                    outcome = EntryOutcome.FAILED
                    try:
                        attempt_started_at = now_utc()
                        result = await trade_service.attempt_entry()
                        if consecutive_errors >= ENTRY_LOOP_ERROR_THRESHOLD:
                            clear_readiness("entry_loop_repeated_failures")
                            log.info("entry_loop_recovered")
                        consecutive_errors = 0
                        if result:
                            active_trade, candidate = result
                            log.info("entry_loop_got_trade", trade_id=active_trade.trade_id)
                            monitor_kwargs = (
                                {"monitor_progress": active_monitor}
                                if active_monitor is not None and active_monitor.tracks_progress
                                else {}
                            )
                            monitor_task = asyncio.create_task(
                                position_service.monitor_loop(
                                    active_trade, candidate, **monitor_kwargs
                                ),
                                name=f"monitor_{active_trade.trade_id}",
                            )
                            if active_monitor is not None:
                                active_monitor.track(active_trade.trade_id, monitor_task)
                            outcome = EntryOutcome.SUCCEEDED
                    except asyncio.CancelledError:
                        outcome = EntryOutcome.CANCELLED
                        raise
                    finally:
                        if active_entry is not None and active_entry.attempt_id is not None:
                            completed = active_entry.clear(
                                outcome=outcome, attempt_id=active_entry.attempt_id,
                            )
                            if completed and completed.outcome == EntryOutcome.TIMED_OUT:
                                latch_expired_entry(completed.intent_id)
                except Exception as e:
                    attempt_started_at = None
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
                        if broker_gate is not None:
                            broker_gate.set_unsafe(str(e))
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

            entry_settings = getattr(getattr(trade_service, "config", None), "entry", None)
            await asyncio.sleep(
                _entry_loop_sleep_seconds(
                    now_utc(),
                    entry_settings,
                    active_trade_open=active_trade is not None,
                    attempt_started_at=attempt_started_at if consecutive_errors == 0 else None,
                )
            )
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
    if config.position_data.primary_held_quotes and (
        gateway_settings.access_mode != "gateway"
        or not (position_key and gateway_settings.gateway_url)
    ):
        raise ValueError(
            "primary held quote monitoring requires authoritative gateway mode "
            "and SCHWAB_POSITION_GATEWAY_API_KEY"
        )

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
        position_quote_source=(
            "quotes_v1" if config.position_data.primary_held_quotes else "option_chain_v1"
        ),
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
        active_entry = None if config.execution.paper_trading else ActiveEntry()
        order_manager = OrderManager(
            config.execution,
            schwab,
            order_builder,
            config.strategy.underlying,
            intent_queries=intent_q,
            market_data=market_data,
            active_entry=active_entry,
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
        broker_gate = BrokerStateGate()
        open_rows = await trade_q.get_open_trades(underlying)
        if not config.execution.paper_trading:
            open_rows = await _startup_live_rows(
                schwab, underlying, today, open_rows, intent_q, trade_q, broker_gate,
                critical_notifier,
            )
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
        token_reload_gate = BrokerStateGate()
        poll_interval = float(config.position_data.poll_interval_seconds)
        active_monitor = ActiveMonitor(
            initial_mark_grace_seconds=max(30.0, 3.0 * poll_interval),
            max_mark_age_seconds=max(30.0, 3.0 * poll_interval),
            exit_progress_timeout_seconds=max(
                90.0,
                float(config.execution.retry_interval_seconds) + 60.0,
                4.0 * poll_interval,
            ),
        )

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

        set_readiness("broker_reconciliation_unsafe" if broker_gate.unsafe else None)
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
                                allow_entries=(
                                    not config.collector.collector_only
                                    and not broker_gate.requires_review
                                ),
                                active_entry=active_entry,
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
                                active_entry=active_entry,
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
