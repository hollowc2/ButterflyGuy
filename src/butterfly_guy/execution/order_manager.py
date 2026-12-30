"""Order execution with price ladder logic."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import statistics
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from time import monotonic
from typing import Any, NamedTuple

from asyncpg.exceptions import PostgresError, UniqueViolationError

from butterfly_guy.core.config import ExecutionSettings
from butterfly_guy.core.entry_pricing import entry_fill_within_limit
from butterfly_guy.core.exit_pricing import exit_limit, static_quote_estimate
from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.metrics import (
    order_fill_duration,
    orders_filled,
    orders_placed,
)
from butterfly_guy.core.time_utils import EASTERN, get_0dte_expiration, now_utc, session_date
from butterfly_guy.data.chain_utils import (
    find_chain_contracts_by_symbol,
    iter_chain_options,
    valid_pilot_leg,
    valid_quote_prices,
)
from butterfly_guy.data.providers import OptionChainProvider
from butterfly_guy.data.schemas import ButterflyCandidate
from butterfly_guy.data.schwab_client import (
    SCHWAB_CHAIN_SYMBOLS,
    BrokerStateUnknownError,
    OrderRejectedError,
    SchwabClientWrapper,
    broker_error_summary,
)
from butterfly_guy.db.queries import IntentStatusUpdate, OrderIntentQueries
from butterfly_guy.execution.order_builder import ButterflyOrderBuilder

log = get_logger(__name__)

#: Exit ladder anchors on the median of this many most recent spread bids.
EXIT_BID_ANCHOR_WINDOW = 3
# Bound the handoff to the monitor from the first observed fill, excluding time working.
ENTRY_PERSIST_TIMEOUT_SECONDS = 10.0
MAX_RETAINED_ENTRY_ATTEMPTS = 64

WORKING_ORDER_STATUSES = {"WORKING", "QUEUED", "PENDING_ACTIVATION", "ACCEPTED"}
PARTIAL_FILL_STATUSES = {"PARTIAL", "PARTIAL_FILL", "PARTIALLY_FILLED"}
CANCEL_PENDING_STATUSES = {"CANCEL_PENDING", "PENDING_CANCEL", "CANCEL_REQUESTED"}
TERMINAL_ORDER_STATUSES = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
TERMINAL_FAILURE_STATUSES = {"REJECTED", "EXPIRED"}
# Schwab acknowledges a cancel before it closes the order, so the first read after it can
# still say PENDING_CANCEL or WORKING (live 2026-11-19: PENDING_CANCEL 0.3 s after the
# DELETE, CANCELED by the next second). Wait this long for the order to settle.
POST_CANCEL_SETTLE_SECONDS = 15.0
POST_CANCEL_POLL_SECONDS = 1.0
# An exit step waits this long for broker state to settle (a cancel Schwab confirmed but
# order history still lists as working) before it gives up for now; the same exit then
# resumes its walk on the next signal. Never longer than the post-cancel settle budget.
EXIT_STATE_SETTLE_SECONDS = POST_CANCEL_SETTLE_SECONDS
# Live test exits never submit on a stale quote; re-fetch this long before halting.
EXIT_QUOTE_WAIT_SECONDS = 20.0
EXIT_QUOTE_RETRY_SECONDS = 1.0
# An order edited in Schwab ends as REPLACED; its replacement is a new (operator) order.
POST_CANCEL_SETTLED_STATUSES = TERMINAL_ORDER_STATUSES | {"REPLACED"}
ACTIVE_ORDER_STATUSES = WORKING_ORDER_STATUSES | PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES
# The statuses startup reconciliation maps; any other, or none, may still be working.
KNOWN_ORDER_STATUSES = ACTIVE_ORDER_STATUSES | POST_CANCEL_SETTLED_STATUSES


def walk_orders(order: dict) -> Iterator[dict]:
    yield order
    for child in order.get("childOrderStrategies") or []:
        yield from walk_orders(child)


def order_ids(order: dict) -> set[str]:
    """Every node's broker order id; a missing or blank id is no id at all."""
    return {
        order_id
        for node in walk_orders(order)
        if (order_id := str(node.get("orderId") or node.get("order_id") or "").strip())
    }


def order_statuses(order: dict) -> set[str]:
    return {str(node["status"]) for node in walk_orders(order) if node.get("status")}


def _has_missing_status(order: dict) -> bool:
    """True if any node has no broker status: that is no evidence the order is final."""
    return any(
        not isinstance(node.get("status"), str) or not node["status"].strip()
        for node in walk_orders(order)
    )


def _is_cancellation_activity(activity: dict[str, Any]) -> bool:
    """True only for non-contradictory, well-formed cancellation activities."""
    has_activity_type = "activityType" in activity
    has_exec_type = "executionType" in activity
    activity_type = activity.get("activityType")
    exec_type = activity.get("executionType")
    if has_activity_type and not isinstance(activity_type, str):
        return False
    if has_exec_type and not isinstance(exec_type, str):
        return False
    if activity_type == "CANCEL" and (
        not has_exec_type or exec_type in {"", "CANCEL", "CANCELED"}
    ):
        return True
    if exec_type in {"CANCELED", "CANCEL"} and (
        not has_activity_type or activity_type in {"", "EXECUTION", "CANCEL"}
    ):
        return True
    return False


def _activity_has_execution(activity: Any) -> bool:
    """True for positive or malformed non-cancellation execution activity evidence."""
    if not isinstance(activity, dict):
        return True
    has_activity_type = "activityType" in activity
    has_exec_type = "executionType" in activity
    activity_type = activity.get("activityType")
    exec_type = activity.get("executionType")
    if (has_activity_type and not isinstance(activity_type, str)) or (
        has_exec_type and not isinstance(exec_type, str)
    ):
        return True
    if _is_cancellation_activity(activity):
        return False
    legs = activity.get("executionLegs")
    if legs is not None and (not isinstance(legs, list) or len(legs) > 0):
        return True
    if activity_type == "EXECUTION":
        return True
    if exec_type:
        return True
    if "quantity" in activity:
        value = activity["quantity"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return True
        if not math.isfinite(float(value)) or float(value) != 0:
            return True
    return False


def _has_filled_quantity(order: dict) -> bool:
    """True if any node reports executed quantity (a CANCELED-type execution is not one)."""
    for node in walk_orders(order):
        if "filledQuantity" in node and node["filledQuantity"] is not None:
            raw_qty = node["filledQuantity"]
            if isinstance(raw_qty, bool):
                return True
            try:
                if float(raw_qty) > 0:
                    return True
            except (TypeError, ValueError):
                return True  # unreadable quantity: assume the worst
        if node is not order and node.get("status") == "FILLED":
            return True
        activities = node.get("orderActivityCollection")
        if activities is not None:
            if not isinstance(activities, list):
                return True
            if any(_activity_has_execution(activity) for activity in activities):
                return True
    return False


def order_has_execution(order: dict) -> bool:
    """Treat malformed quantities/activities conservatively. Cancellation is not a fill."""
    for node in walk_orders(order):
        if "filledQuantity" in node:
            raw_qty = node["filledQuantity"]
            if isinstance(raw_qty, bool) or not isinstance(raw_qty, (int, float)):
                return True
            if not math.isfinite(float(raw_qty)) or float(raw_qty) != 0:
                return True
        if node.get("status") == "FILLED":
            return True
        activities = node.get("orderActivityCollection")
        if activities is not None:
            if not isinstance(activities, list):
                return True
            if any(_activity_has_execution(activity) for activity in activities):
                return True
    return False


def order_status_unknown(order: dict) -> bool:
    """True if any node lacks a status or has one reconciliation does not map."""
    return _has_missing_status(order) or bool(order_statuses(order) - KNOWN_ORDER_STATUSES)


def _latest_execution(order: dict) -> dt.datetime:
    times = [
        execution.get("time")
        for node in walk_orders(order)
        for activity in node.get("orderActivityCollection") or []
        for execution in activity.get("executionLegs") or []
    ]
    try:
        return max(_broker_time(time) for time in times)
    except (BrokerFillError, ValueError) as exc:  # ValueError: no executions at all
        raise BrokerStateUnknownError("a fill on the fly's legs has no time") from exc


def _order_legs(order: dict) -> tuple[set[str], list[str], bool]:
    """Leg symbols, leg instructions, and whether every leg (at least one) is readable."""
    symbols: set[str] = set()
    instructions: list[str] = []
    readable = True
    for node in walk_orders(order):
        for leg in node.get("orderLegCollection") or []:
            instrument = leg.get("instrument") if isinstance(leg, dict) else None
            symbol = instrument.get("symbol") if isinstance(instrument, dict) else None
            instruction = leg.get("instruction") if isinstance(leg, dict) else None
            if isinstance(symbol, str) and symbol:
                symbols.add(symbol)
            else:
                readable = False
            instructions.append(instruction if isinstance(instruction, str) else "")
    return symbols, instructions, readable and bool(instructions)


def operator_exit_evidence(
    orders: list[dict],
    legs: set[str],
    entry_time: dt.datetime | None,
    bot_order_ids: set[str],
) -> tuple[str | None, list[dict]]:
    """Why the operator owns the fly's exit (or None), and its FILLED closing fly orders.

    Ownership moves only on an operator order (one that is not the bot's) on the legs
    that is still working, or that executed a readable, all-closing order on them after
    this trade's entry. Positions are never evidence, and neither is a bot order.
    Raises BrokerStateUnknownError, which blocks a bot order without a handoff, for:
    an order on the legs (or whose legs cannot be read) with a missing or unmapped
    status; any such order that is still working, unless it is a readable operator
    order on the legs; a bot order on the legs that is not final, or that closed
    something the ladder never adopted; and an operator order that executed on the legs
    after the entry without being a readable close (a roll, an opening leg, an
    unreadable instruction); and an order on the legs that has no broker order id (it may be
    the bot's) or mixes bot and other ids. The evidence that blocks a bot order is weaker
    than the evidence that adopts a fill: see closes_exactly.
    """
    reason: str | None = None
    closes: list[dict] = []
    for order in orders:
        symbols, instructions, readable = _order_legs(order)
        if readable and not symbols & legs:
            continue  # provably not on the fly's legs
        ids = order_ids(order)
        bot = bool(ids & bot_order_ids)
        if bot and ids - bot_order_ids:
            raise BrokerStateUnknownError(
                "an order on the fly's legs mixes bot and other order ids"
            )
        what = (
            "a bot order" if bot
            else "an order on the fly's legs" if readable
            else "an order with unreadable legs"
        )
        if order_status_unknown(order):
            raise BrokerStateUnknownError(f"{what} has no known status")
        statuses = order_statuses(order)
        executed = "FILLED" in statuses or _has_filled_quantity(order)
        if not ids and (executed or statuses & ACTIVE_ORDER_STATUSES):
            # Without an id it may be the bot's own order: ownership is unknown.
            raise BrokerStateUnknownError(f"{what} has no broker order id")
        if statuses & ACTIVE_ORDER_STATUSES:
            if bot or not readable:
                raise BrokerStateUnknownError(f"{what} on the fly's legs is not final")
            reason = reason or "an operator order is working on the fly's legs"
            continue
        if not executed:
            continue  # final and never executed: it changed nothing
        if bot and readable and all(i.endswith("_TO_OPEN") for i in instructions):
            continue  # the bot's own entry
        executed = _latest_execution(order)
        if entry_time is None:
            raise BrokerStateUnknownError("no entry time to tell this fly's fills from older")
        if executed < entry_time:
            continue  # it changed an earlier fly on the same legs
        if bot:
            raise BrokerStateUnknownError(
                f"{what} executed on the fly's legs after the entry and was never adopted"
            )
        if not readable or not all(i.endswith("_TO_CLOSE") for i in instructions):
            raise BrokerStateUnknownError(
                f"{what} executed after the entry but is not a readable close of it"
            )
        reason = reason or "an operator closing order filled on the fly's legs"
        if order.get("status") == "FILLED" and symbols == legs:
            closes.append(order)
    return reason, closes


def closes_exactly(order: dict, held: dict[str, float]) -> bool:
    """True if *order* closes exactly *held* (symbol -> signed quantity) and nothing else.

    Each contract must be closed on its own side for its own quantity (sell a long leg,
    buy back a short one), and a long butterfly closes for a credit. Operator evidence
    can block a bot order without this; adopting the fill and its P&L needs it.
    """
    closing: dict[str, float] = {}
    seen: dict[int, tuple[str, str, float]] = {}
    for node in walk_orders(order):
        for leg in node.get("orderLegCollection") or []:
            try:
                leg_id = int(leg["legId"])
                symbol = str(leg["instrument"]["symbol"])
                instruction = str(leg["instruction"])
                quantity = float(leg["quantity"])
            except (KeyError, TypeError, ValueError):
                return False
            if seen.setdefault(leg_id, (symbol, instruction, quantity)) != (
                symbol, instruction, quantity
            ):
                return False
    for symbol, instruction, quantity in seen.values():
        if instruction == "SELL_TO_CLOSE":
            closing[symbol] = closing.get(symbol, 0) - quantity
        elif instruction == "BUY_TO_CLOSE":
            closing[symbol] = closing.get(symbol, 0) + quantity
        else:
            return False
    if closing != {symbol: -quantity for symbol, quantity in held.items()}:
        return False
    long_fly = sorted(held.values())[0] < 0 < sorted(held.values())[-1] and sum(
        held.values()
    ) == 0
    return not long_fly or order.get("orderType") == "NET_CREDIT"


def matches_underlying(symbol: str, underlying: str) -> bool:
    normalized = symbol.upper().lstrip("$")
    return normalized.startswith(underlying.upper())


def _position_quantity(pos: dict, key: str) -> float:
    value = pos.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BrokerStateUnknownError(f"unreadable {key} in a Schwab position")
    return float(value)


def broker_option_positions(
    account_snapshot: dict[str, Any], underlying: str
) -> dict[str, float]:
    """Net option quantity by symbol; raise BrokerStateUnknownError for an incomplete read.

    Schwab is assumed (not verified in this repository) to leave ``positions`` out of an
    account that holds none, so a missing list means flat only on an account record that
    carries what live reads of this endpoint are known to carry: its ``type`` and a
    numeric ``currentBalances`` value (AccountMonitor alerts without ``equity``).
    An entry that could be one of our legs but cannot be read is unknown, never zero.
    """
    acct = (
        account_snapshot.get("securitiesAccount", account_snapshot)
        if isinstance(account_snapshot, dict)
        else None
    )
    if not isinstance(acct, dict):
        raise BrokerStateUnknownError("Schwab account snapshot has no account")
    raw_positions = acct.get("positions")
    if raw_positions is None:
        balances = acct.get("currentBalances")
        if (
            "positions" in acct
            or not isinstance(acct.get("type"), str) or not acct["type"]
            or not isinstance(balances, dict)
            or not any(
                isinstance(balances.get(key), (int, float))
                and not isinstance(balances.get(key), bool)
                and math.isfinite(balances[key])
                for key in ("equity", "liquidationValue")
            )
        ):
            raise BrokerStateUnknownError("Schwab account snapshot has no positions")
        raw_positions = []
    if not isinstance(raw_positions, list):
        raise BrokerStateUnknownError("Schwab account positions are not a list")
    positions: dict[str, float] = {}
    for pos in raw_positions:
        instrument = pos.get("instrument") if isinstance(pos, dict) else None
        if not isinstance(instrument, dict) or not instrument.get("assetType"):
            raise BrokerStateUnknownError("Schwab position has no instrument type")
        if instrument["assetType"] != "OPTION":
            continue
        symbol = str(instrument.get("symbol") or "")
        if not symbol:
            raise BrokerStateUnknownError("Schwab option position has no symbol")
        underlier = str(instrument.get("underlyingSymbol") or "")
        if matches_underlying(symbol, underlying) or matches_underlying(underlier, underlying):
            if "longQuantity" not in pos and "shortQuantity" not in pos:
                raise BrokerStateUnknownError("Schwab option position has no quantity")
            quantity = _position_quantity(pos, "longQuantity") - _position_quantity(
                pos, "shortQuantity"
            )
            positions[symbol] = positions.get(symbol, 0) + quantity
    return {symbol: quantity for symbol, quantity in positions.items() if quantity}


async def read_exit_broker_state(
    schwab: SchwabClientWrapper, underlying: str,
) -> tuple[dict[str, float], list[dict]]:
    """Read-only exit checks shared by the monitor and ladder, before any submission."""
    try:
        snapshot = await schwab.get_account_snapshot()
    except Exception as exc:
        raise BrokerStateUnknownError(
            f"broker read failed for account positions ({broker_error_summary(exc)})"
        ) from exc
    positions = broker_option_positions(snapshot, underlying)
    try:
        orders = await schwab.get_todays_orders()
    except Exception as exc:
        raise BrokerStateUnknownError(
            f"broker read failed for order history ({broker_error_summary(exc)})"
        ) from exc
    return positions, orders


class PartialFillError(RuntimeError):
    """Broker reported a partial fill; operator reconciliation is required."""


class TerminalOrderError(RuntimeError):
    """Broker rejected or expired an order; the ladder must stop."""

    def __init__(self, status: str, order_id: str) -> None:
        self.status = status
        self.order_id = order_id
        super().__init__(f"Order {order_id} reached terminal status {status}")


class BrokerFillError(RuntimeError):
    """Broker reported FILLED without complete, consistent execution evidence."""


class AmbiguousOrderError(RuntimeError):
    """A broker write may have succeeded; reconciliation is required."""


class OperatorExitTakeoverError(RuntimeError):
    """The operator acted on this fly in Schwab; the bot must not send exit orders."""


class EntryWalkStoppedError(Exception):
    """The admitted entry walk ended before a broker submission."""


class EntryOrderReplacedError(RuntimeError):
    """The operator replaced the bot's entry order in Schwab; automated entries stop."""


class IntentPersistenceError(RuntimeError):
    """Intent persistence is unsafe; automated submission must stop for reconciliation."""


class BrokerFill(NamedTuple):
    order_id: str
    net_fill_price: float
    execution_time: dt.datetime
    requested_quantity: float
    filled_quantity: float
    remaining_quantity: float
    evidence: dict[str, object]


def _broker_time(value: object) -> dt.datetime:
    if not isinstance(value, str) or not value:
        raise BrokerFillError("filled order is missing broker execution time")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BrokerFillError("filled order has invalid broker execution time") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _check_response_order_id(response: dict, order_id: str | None) -> None:
    """Raise BrokerFillError if a response for *order_id* names a different order.

    An omitted or blank response id keeps the requested one (a known compatibility case);
    an explicit different id means the response is not this order's evidence.
    """
    requested = str(order_id or "").strip()
    for key in ("orderId", "order_id"):
        returned = str(response.get(key) or "").strip()
        if requested and returned and returned != requested:
            raise BrokerFillError(
                f"broker response order id {returned} does not match requested order {requested}"
            )


def _polled_order(response: dict, order_id: str) -> dict:
    _check_response_order_id(response, order_id)
    if response.get("status") == "FILLED":
        # Only a direct read of this exact order can supply an omitted root id.
        if not _normalize_order_id(response.get("orderId")):
            response = {**response, "orderId": _normalize_order_id(order_id)}
        for child in walk_orders(response):
            if child is response or not child.get("status"):
                continue
            if child.get("status") in TERMINAL_FAILURE_STATUSES:
                continue
            if (
                child.get("status") != "FILLED"
                or _normalize_order_id(child.get("orderId")) != _normalize_order_id(order_id)
            ):
                raise BrokerFillError("Filled parent has ambiguous child order")
            _check_response_order_id(child, order_id)
    return response


def parse_broker_fill(
    order: dict,
    requested_quantity: int | float,
    order_id: str | None = None,
) -> BrokerFill:
    """Return a validated net butterfly fill derived only from broker executions."""
    _check_response_order_id(order, order_id)
    if order.get("status") != "FILLED":
        raise BrokerFillError("order is not FILLED")

    try:
        requested = float(requested_quantity)
        broker_requested = float(order["quantity"])
        filled = float(order["filledQuantity"])
        remaining = float(order["remainingQuantity"])
    except (KeyError, TypeError, ValueError) as exc:
        raise BrokerFillError("filled order is missing broker quantities") from exc
    if requested <= 0 or broker_requested != requested or filled != requested or remaining != 0:
        raise BrokerFillError("filled order quantity does not match the request")

    legs: dict[int, tuple[str, float]] = {}
    for node in walk_orders(order):
        for leg in node.get("orderLegCollection") or []:
            try:
                leg_id = int(leg["legId"])
                instruction = str(leg["instruction"])
                quantity = float(leg["quantity"])
            except (KeyError, TypeError, ValueError) as exc:
                raise BrokerFillError("filled order has incomplete leg evidence") from exc
            current = legs.setdefault(leg_id, (instruction, quantity))
            if current != (instruction, quantity):
                raise BrokerFillError("filled order has inconsistent leg evidence")

    quantities = sorted(quantity for _, quantity in legs.values())
    if len(quantities) != 3 or quantities != sorted([requested, requested, 2 * requested]):
        raise BrokerFillError("filled order has an incorrect butterfly leg ratio")

    execution_totals = {leg_id: 0.0 for leg_id in legs}
    cash_flow = 0.0
    execution_times: list[dt.datetime] = []
    evidence_executions: list[dict[str, object]] = []
    for node in walk_orders(order):
        raw_activities = node.get("orderActivityCollection")
        if raw_activities is not None and not isinstance(raw_activities, list):
            raise BrokerFillError("filled order has invalid activity evidence")
        for activity in raw_activities or []:
            if not isinstance(activity, dict):
                raise BrokerFillError("filled order has invalid activity evidence")
            if activity.get("activityType") == "CANCEL" and not _is_cancellation_activity(
                activity
            ):
                raise BrokerFillError("filled order has contradictory cancellation activity")
            if _is_cancellation_activity(activity):
                continue
            exec_type = activity.get("executionType")
            if exec_type is not None and not isinstance(exec_type, str):
                raise BrokerFillError("filled order has invalid execution type")
            if isinstance(exec_type, str) and exec_type.strip() and (
                exec_type.strip().upper() not in {"FILL", "PARTIAL_FILL", "FILLED"}
            ):
                if activity.get("executionLegs"):
                    raise BrokerFillError(
                        f"filled order has non-fill execution type {exec_type}"
                    )
                continue
            for execution in activity.get("executionLegs") or []:
                try:
                    leg_id = int(execution["legId"])
                    price = float(execution["price"])
                    quantity = float(execution["quantity"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise BrokerFillError("filled order has incomplete execution evidence") from exc
                if (
                    leg_id not in legs
                    or not math.isfinite(price)
                    or not math.isfinite(quantity)
                    or price < 0
                    or quantity <= 0
                ):
                    raise BrokerFillError("filled order has invalid execution evidence")
                instruction = legs[leg_id][0]
                if instruction.startswith("SELL"):
                    sign = 1
                elif instruction.startswith("BUY"):
                    sign = -1
                else:
                    raise BrokerFillError("filled order has unknown leg instruction")
                execution_time = _broker_time(execution.get("time"))
                execution_totals[leg_id] += quantity
                cash_flow += sign * price * quantity
                execution_times.append(execution_time)
                evidence_executions.append(
                    {
                        "instruction": instruction,
                        "quantity": quantity,
                        "price": price,
                        "time": execution_time.isoformat(),
                    }
                )

    if not execution_times or execution_totals != {
        leg_id: quantity for leg_id, (_, quantity) in legs.items()
    }:
        raise BrokerFillError("filled order executions do not match the butterfly legs")

    order_type = order.get("orderType")
    if order_type == "NET_DEBIT":
        net_fill = -cash_flow / requested
    elif order_type == "NET_CREDIT":
        net_fill = cash_flow / requested
    else:
        raise BrokerFillError("filled order has unknown net order type")
    if not math.isfinite(net_fill) or net_fill < 0:
        raise BrokerFillError("filled order executions contradict its net order type")

    return BrokerFill(
        order_id=str(order_id or order.get("orderId") or "").strip(),
        net_fill_price=round(net_fill, 4),
        execution_time=max(execution_times),
        requested_quantity=requested,
        filled_quantity=filled,
        remaining_quantity=remaining,
        evidence={
            "status": "FILLED",
            "order_type": order_type,
            "requested_quantity": requested,
            "filled_quantity": filled,
            "remaining_quantity": remaining,
            "executions": evidence_executions,
        },
    )


def _fill_result(fill: BrokerFill, intent_id: int | None = None) -> dict[str, object]:
    return {
        "order_id": fill.order_id,
        "fill_price": fill.net_fill_price,
        "fill_time": fill.execution_time,
        "requested_quantity": fill.requested_quantity,
        "filled_quantity": fill.filled_quantity,
        "remaining_quantity": fill.remaining_quantity,
        "broker_fill_evidence": fill.evidence,
        "intent_id": intent_id,
    }


def _assert_entry_fill_within_limit(fill_price: float, limit_price: float) -> None:
    if not entry_fill_within_limit(fill_price, limit_price):
        raise BrokerFillError(
            f"Entry fill {fill_price:.4f} exceeds submitted limit {limit_price:.4f}"
        )


def entry_payload_signed_positions(
    payload: dict[str, Any],
    *,
    require_symbols: bool,
) -> dict[str, float] | None:
    """Extract signed opening leg positions from an entry order payload."""
    if payload.get("orderType") != "NET_DEBIT":
        raise RuntimeError("filled entry intent payload must be NET_DEBIT")
    seen_legs: dict[int, tuple[str, str, float]] = {}
    has_symbol = False
    missing_symbol = False
    for node in walk_orders(payload):
        for leg in node.get("orderLegCollection") or []:
            try:
                leg_id = int(leg["legId"])
                instruction = str(leg["instruction"])
                quantity = float(leg["quantity"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(
                    "filled entry intent payload has incomplete leg evidence"
                ) from exc
            if instruction not in {"BUY_TO_OPEN", "SELL_TO_OPEN"}:
                raise RuntimeError(
                    f"filled entry intent payload has non-opening leg instruction {instruction}"
                )
            if not math.isfinite(quantity) or quantity <= 0:
                raise RuntimeError("filled entry intent payload has invalid leg quantity")
            instrument = leg.get("instrument")
            if instrument is not None and not isinstance(instrument, dict):
                raise RuntimeError("filled entry intent payload has invalid leg instrument")
            symbol = str((instrument or {}).get("symbol") or "").strip()
            if symbol:
                has_symbol = True
            else:
                missing_symbol = True
            current = seen_legs.setdefault(leg_id, (symbol, instruction, quantity))
            if current != (symbol, instruction, quantity):
                raise RuntimeError("filled entry intent payload has inconsistent leg evidence")
    if require_symbols and (missing_symbol or not seen_legs):
        raise RuntimeError("filled entry intent payload is missing leg symbol(s)")
    if has_symbol and missing_symbol:
        raise RuntimeError("filled entry intent payload has incomplete leg symbols")
    if not has_symbol:
        return None
    positions: dict[str, float] = {}
    for symbol, instruction, quantity in seen_legs.values():
        sign = 1.0 if instruction == "BUY_TO_OPEN" else -1.0
        positions[symbol] = positions.get(symbol, 0.0) + sign * quantity
    return {symbol: qty for symbol, qty in positions.items() if qty}


def validate_entry_fill(
    order: dict[str, Any],
    fill: BrokerFill,
    *,
    expected_positions: dict[str, float],
    trade_date: dt.date,
    limit_price: float | None = None,
) -> None:
    """Reject entry fills whose legs, signs, symbols, execution date, or debit mismatch."""
    try:
        signed_positions = entry_payload_signed_positions(order, require_symbols=True)
    except RuntimeError as exc:
        raise BrokerFillError(str(exc)) from exc
    if signed_positions != expected_positions:
        raise BrokerFillError(
            "filled entry order legs/quantities do not match expected butterfly"
        )
    if any(
        _broker_time(item["time"]).astimezone(EASTERN).date() != trade_date
        for item in fill.evidence["executions"]
    ):
        raise BrokerFillError("Entry execution date conflicts with trade date")
    if limit_price is not None:
        _assert_entry_fill_within_limit(fill.net_fill_price, limit_price)


class LiveSpread(NamedTuple):
    bid: float   # lower_bid + upper_bid - 2 * center_ask  (market maker buys at this price)
    mark: float  # lower_mark + upper_mark - 2 * center_mark
    ask: float   # lower_ask + upper_ask - 2 * center_bid  (market maker sells at this price)


def _normalize_order_id(order_id: object) -> str:
    return str(order_id or "").strip()


class EntryOutcome(str, Enum):
    """Lifecycle outcome of a single entry submission attempt."""

    ACTIVE = "active"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REPLACED = "replaced"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True, slots=True)
class EntryAttemptSnapshot:
    """Immutable view of one entry attempt's identity and deadline evidence."""

    attempt_id: int
    intent_id: int
    order_id: str | None
    order_id_bound_at: float | None
    order_id_persisted: bool
    order_id_persisted_at: float | None
    started_at: float
    first_fill_observed_at: float | None
    deadline: float | None
    timed_out_observed_at: float | None
    completed_at: float | None
    outcome: EntryOutcome
    owner_done: bool
    owner_cancelled: bool

    @property
    def is_active(self) -> bool:
        return self.outcome is EntryOutcome.ACTIVE

    @property
    def completed_on_time(self) -> bool | None:
        """True if completed strictly before deadline, False if late, None if incomplete."""
        if self.completed_at is None:
            return None
        if self.deadline is None:
            return True
        return self.completed_at < self.deadline

    @property
    def deadline_expired(self) -> bool:
        """True if completion or a recorded timeout observation reached the deadline."""
        if self.deadline is None:
            return False
        if self.completed_at is not None:
            return self.completed_at >= self.deadline
        return self.timed_out_observed_at is not None

    def is_expired(self, now: float | None = None) -> bool:
        """True if the attempt missed its deadline as of completion or *now*."""
        if self.deadline is None:
            return False
        if self.completed_at is not None:
            return self.completed_at >= self.deadline
        observed = monotonic() if now is None else now
        return observed >= self.deadline


@dataclass(slots=True)
class _EntryAttempt:
    attempt_id: int
    intent_id: int
    owner: asyncio.Task[Any] | None
    released: asyncio.Future[EntryOutcome] | None
    started_at: float
    order_id: str | None = None
    order_id_bound_at: float | None = None
    order_id_persisted: bool = False
    order_id_persisted_at: float | None = None
    first_fill_observed_at: float | None = None
    deadline: float | None = None
    timed_out_observed_at: float | None = None
    completed_at: float | None = None
    outcome: EntryOutcome = EntryOutcome.ACTIVE
    timer: asyncio.TimerHandle | None = None

    def snapshot(self) -> EntryAttemptSnapshot:
        return EntryAttemptSnapshot(
            attempt_id=self.attempt_id,
            intent_id=self.intent_id,
            order_id=self.order_id,
            order_id_bound_at=self.order_id_bound_at,
            order_id_persisted=self.order_id_persisted,
            order_id_persisted_at=self.order_id_persisted_at,
            started_at=self.started_at,
            first_fill_observed_at=self.first_fill_observed_at,
            deadline=self.deadline,
            timed_out_observed_at=self.timed_out_observed_at,
            completed_at=self.completed_at,
            outcome=self.outcome,
            owner_done=bool(self.owner is not None and self.owner.done()),
            owner_cancelled=bool(self.owner is not None and self.owner.cancelled()),
        )


class ActiveEntry:
    """Attempt-specific lifecycle owner from entry submission until monitor handoff."""

    def __init__(self, max_retained: int = MAX_RETAINED_ENTRY_ATTEMPTS) -> None:
        self.can_submit: Callable[[], bool] = lambda: True
        self.on_expiry: Callable[[int], None] | None = None
        self.on_unsafe: Callable[[str], None] | None = None
        self._admission_epoch = 0
        self._max_retained = max(1, max_retained)
        self._next_attempt_id = 1
        self._current: _EntryAttempt | None = None
        self._latest: _EntryAttempt | None = None
        self._attempts: dict[int, _EntryAttempt] = {}

    @property
    def admission_epoch(self) -> int:
        return self._admission_epoch

    def invalidate_admission(self, reason: str = "") -> int:
        """Synchronously prevent any further submission in the current walk."""
        self._admission_epoch += 1
        if reason:
            log.warning("entry_admission_invalidated", reason=reason, epoch=self._admission_epoch)
        return self._admission_epoch

    def mark_unsafe(self, reason: str) -> None:
        """Synchronously invalidate admission and latch the unsafe gate before cleanup I/O."""
        self.invalidate_admission(reason)
        if self.on_unsafe is not None:
            self.on_unsafe(reason)

    @property
    def attempt_id(self) -> int | None:
        return self._current.attempt_id if self._current is not None else None

    @property
    def intent_id(self) -> int | None:
        return self._current.intent_id if self._current is not None else None

    @property
    def order_id(self) -> str | None:
        return self._current.order_id if self._current is not None else None

    @property
    def order_id_persisted(self) -> bool:
        return self._current.order_id_persisted if self._current is not None else False

    def _prune_retained(self) -> None:
        if len(self._attempts) <= self._max_retained:
            return
        for attempt_id in list(self._attempts):
            if len(self._attempts) <= self._max_retained:
                break
            if self._attempts[attempt_id] is not self._current:
                del self._attempts[attempt_id]

    def _resolve_default_outcome(self, attempt: _EntryAttempt) -> EntryOutcome:
        owner = attempt.owner
        if owner is not None:
            if owner.cancelled() or owner.cancelling() > 0:
                return EntryOutcome.CANCELLED
            if owner.done() and owner.exception() is not None:
                return EntryOutcome.FAILED
        return EntryOutcome.SUCCEEDED

    def _finalize_attempt(
        self,
        attempt: _EntryAttempt,
        outcome: EntryOutcome,
        *,
        now: float | None = None,
    ) -> EntryAttemptSnapshot:
        if outcome is EntryOutcome.ACTIVE:
            raise ValueError("cannot finalize an entry attempt with EntryOutcome.ACTIVE")
        if attempt.outcome is not EntryOutcome.ACTIVE:
            return attempt.snapshot()
        completed_at = monotonic() if now is None else now
        if (
            outcome is EntryOutcome.SUCCEEDED
            and attempt.deadline is not None
            and completed_at >= attempt.deadline
        ):
            outcome = EntryOutcome.TIMED_OUT
        if attempt.timer is not None:
            attempt.timer.cancel()
            attempt.timer = None
        attempt.completed_at = completed_at
        attempt.outcome = outcome
        if attempt.released is not None and not attempt.released.done():
            attempt.released.set_result(outcome)
        if self._current is attempt:
            self._current = None
        return attempt.snapshot()

    def begin(self, intent_id: int) -> int:
        """Register a new attempt before broker submission; return its attempt_id."""
        now = monotonic()
        if self._current is not None:
            self._finalize_attempt(self._current, EntryOutcome.REPLACED, now=now)
        attempt_id = self._next_attempt_id
        self._next_attempt_id += 1
        attempt = _EntryAttempt(
            attempt_id=attempt_id,
            intent_id=intent_id,
            owner=asyncio.current_task(),
            released=asyncio.get_running_loop().create_future(),
            started_at=now,
        )
        self._current = attempt
        self._latest = attempt
        self._attempts[attempt_id] = attempt
        self._prune_retained()
        return attempt_id

    def bind_order(
        self,
        order_id: str,
        *,
        intent_id: int | None = None,
        attempt_id: int | None = None,
    ) -> bool:
        """Bind the normalized broker order id in memory before DB acknowledgement."""
        normalized = _normalize_order_id(order_id)
        if not normalized:
            raise ValueError("broker order_id must not be blank")
        attempt = self._current
        if (
            attempt is None
            or (attempt_id is not None and attempt.attempt_id != attempt_id)
            or (intent_id is not None and attempt.intent_id != intent_id)
        ):
            return False
        if attempt.order_id is not None:
            if attempt.order_id != normalized:
                raise ValueError(
                    f"entry attempt {attempt.attempt_id} already bound to order {attempt.order_id}"
                )
            return True
        attempt.order_id = normalized
        attempt.order_id_bound_at = monotonic()
        attempt.order_id_persisted = False
        return True

    def mark_order_persisted(
        self,
        intent_id: int,
        order_id: str,
        *,
        attempt_id: int | None = None,
    ) -> bool:
        """Record that the broker order id DB acknowledgement completed."""
        normalized = _normalize_order_id(order_id)
        attempt = self._current
        if (
            not normalized
            or attempt is None
            or (attempt_id is not None and attempt.attempt_id != attempt_id)
            or attempt.intent_id != intent_id
            or attempt.order_id != normalized
        ):
            return False
        if not attempt.order_id_persisted:
            attempt.order_id_persisted = True
            attempt.order_id_persisted_at = monotonic()
        return True

    def observe_fill(
        self,
        intent_id: int,
        *,
        order_id: str | None = None,
        attempt_id: int | None = None,
    ) -> float | None:
        """Record first fill observation time and start the nonrenewable deadline."""
        attempt = self._current
        if (
            attempt is None
            or attempt.outcome is not EntryOutcome.ACTIVE
            or (attempt_id is not None and attempt.attempt_id != attempt_id)
            or attempt.intent_id != intent_id
        ):
            return None
        if order_id is not None:
            normalized = _normalize_order_id(order_id)
            if not normalized or attempt.order_id != normalized:
                return None
        now = monotonic()
        if attempt.deadline is None:
            attempt.first_fill_observed_at = now
            attempt.deadline = now + ENTRY_PERSIST_TIMEOUT_SECONDS
            if self.on_expiry is not None:
                # The reconciliation loop can be asleep or blocked on a broker/DB read.
                # Latch locally without interrupting persistence or monitor registration.
                attempt.timer = asyncio.get_running_loop().call_later(
                    ENTRY_PERSIST_TIMEOUT_SECONDS, self.on_expiry, intent_id,
                )
        elif now >= attempt.deadline and attempt.timed_out_observed_at is None:
            attempt.timed_out_observed_at = now
        return attempt.deadline

    def clear(
        self,
        *,
        outcome: EntryOutcome | None = None,
        attempt_id: int | None = None,
    ) -> EntryAttemptSnapshot | None:
        """Finalize the active attempt while retaining its timing and outcome evidence."""
        if attempt_id is not None:
            attempt = self._current
            if attempt is None or attempt.attempt_id != attempt_id:
                retained = self._attempts.get(attempt_id)
                return retained.snapshot() if retained is not None else None
        else:
            attempt = self._current
            if attempt is None:
                return None
        resolved = self._resolve_default_outcome(attempt) if outcome is None else outcome
        return self._finalize_attempt(attempt, resolved)

    def complete(
        self,
        intent_id: int,
        order_id: str | None = None,
        *,
        outcome: EntryOutcome = EntryOutcome.SUCCEEDED,
        attempt_id: int | None = None,
    ) -> EntryAttemptSnapshot | None:
        """Finalize only the matching active attempt with explicit identity checks."""
        attempt = self._current
        if (
            attempt is None
            or (attempt_id is not None and attempt.attempt_id != attempt_id)
            or attempt.intent_id != intent_id
        ):
            return None
        if order_id is not None:
            normalized = _normalize_order_id(order_id)
            if not normalized or attempt.order_id != normalized:
                return None
        return self._finalize_attempt(attempt, outcome)

    def snapshot(self) -> EntryAttemptSnapshot | None:
        """Immutable snapshot of the currently active attempt, or None."""
        return self._current.snapshot() if self._current is not None else None

    def latest_snapshot(self) -> EntryAttemptSnapshot | None:
        """Immutable snapshot of the most recent attempt (active or completed)."""
        return self._latest.snapshot() if self._latest is not None else None

    def get_attempt(self, attempt_id: int) -> EntryAttemptSnapshot | None:
        """Immutable snapshot for a specific retained attempt_id, or None."""
        attempt = self._attempts.get(attempt_id)
        return attempt.snapshot() if attempt is not None else None

    def find_attempt(
        self,
        intent_id: int,
        order_id: str | None = None,
    ) -> EntryAttemptSnapshot | None:
        """Most recent retained attempt matching exact intent_id (and order_id if given)."""
        normalized = None if order_id is None else _normalize_order_id(order_id)
        if order_id is not None and not normalized:
            return None
        for attempt in reversed(self._attempts.values()):
            if attempt.intent_id != intent_id:
                continue
            if normalized is not None and attempt.order_id != normalized:
                continue
            return attempt.snapshot()
        return None

    async def wait_for_persistence(
        self,
        intent_id: int,
        order_id: str,
        *,
        attempt_id: int | None = None,
    ) -> bool:
        """Wait only for this order. Release requires a fresh DB and monitor check."""
        normalized = _normalize_order_id(order_id)
        attempt = self._current
        if (
            attempt is None
            or (attempt_id is not None and attempt.attempt_id != attempt_id)
            or attempt.owner is None
            or attempt.owner.done()
            or attempt.owner.cancelling() > 0
            or attempt.released is None
            or attempt.outcome is not EntryOutcome.ACTIVE
            or attempt.intent_id != intent_id
            or not normalized
            or attempt.order_id != normalized
        ):
            return False
        self.observe_fill(intent_id, order_id=normalized, attempt_id=attempt.attempt_id)
        assert attempt.deadline is not None
        remaining = attempt.deadline - monotonic()
        # asyncio.wait never cancels the owner or release signal on timeout/cancellation.
        if remaining > 0:
            done, _ = await asyncio.wait(
                (attempt.released, attempt.owner),
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if attempt.released in done or attempt.outcome is not EntryOutcome.ACTIVE:
                if (
                    attempt.deadline is not None
                    and attempt.completed_at is not None
                    and attempt.completed_at >= attempt.deadline
                    and attempt.outcome in (EntryOutcome.SUCCEEDED, EntryOutcome.TIMED_OUT)
                ):
                    raise TimeoutError(f"entry intent {intent_id} persistence deadline expired")
                return attempt.outcome is EntryOutcome.SUCCEEDED
            if attempt.owner in done:
                self._finalize_attempt(
                    attempt,
                    EntryOutcome.CANCELLED if attempt.owner.cancelled() else EntryOutcome.FAILED,
                )
                return False
        if attempt.timed_out_observed_at is None:
            attempt.timed_out_observed_at = monotonic()
        raise TimeoutError(f"entry intent {intent_id} persistence deadline expired")


class OrderManager:
    """Manages order execution with price ladder and fill monitoring."""

    def __init__(
        self,
        settings: ExecutionSettings,
        schwab: SchwabClientWrapper,
        builder: ButterflyOrderBuilder,
        underlying: str = "SPX",
        intent_queries: OrderIntentQueries | None = None,
        market_data: OptionChainProvider | None = None,
        active_entry: ActiveEntry | None = None,
    ) -> None:
        self.settings = settings
        self.schwab = schwab
        self.market_data = market_data or schwab
        self.builder = builder
        self.underlying = underlying
        self.intent_queries = intent_queries
        self.active_entry = active_entry
        self._spread_observation: dict[str, Any] | None = None
        self._cancel_quote_tasks: set[asyncio.Task[None]] = set()
        # Every order this process sent, so a later ladder never mistakes one for the operator's.
        self._sent_order_ids: set[str] = set()
        # Each trade's unfinished exit: its walk, deadline and trace survive interruptions.
        self._exit_episodes: dict[int | None, dict[str, Any]] = {}

    def _candidate_snapshot(self, candidate: ButterflyCandidate) -> dict[str, object]:
        return {
            "direction": candidate.direction,
            "wing_width": candidate.wing_width,
            "center_strike": candidate.center_strike,
            "lower_strike": candidate.lower_strike,
            "upper_strike": candidate.upper_strike,
            "cost": candidate.cost,
            "ask": candidate.ask,
            "lower_symbol": candidate.lower_symbol,
            "center_symbol": candidate.center_symbol,
            "upper_symbol": candidate.upper_symbol,
        }

    async def _fetch_live_spread(
        self, candidate: ButterflyCandidate, *, match_symbols: bool | None = None,
    ) -> LiveSpread | None:
        """Fetch current butterfly bid/mark/ask from live chain, or None on failure."""
        self._spread_observation = None
        spread, self._spread_observation = await self._load_spread_observation(
            candidate, match_symbols=match_symbols,
        )
        return spread

    async def _load_spread_observation(
        self, candidate: ButterflyCandidate, *, match_symbols: bool | None = None,
    ) -> tuple[LiveSpread | None, dict[str, Any] | None]:
        requested_at = now_utc()
        try:
            chain_symbol = SCHWAB_CHAIN_SYMBOLS.get(self.underlying, self.underlying)
            expiration = (
                candidate.lower_quote.expiration
                if candidate.lower_quote is not None
                else get_0dte_expiration()
            )
            if self.settings.live_test_date is not None and (
                expiration != get_0dte_expiration()
                or not all((
                    candidate.lower_symbol, candidate.center_symbol, candidate.upper_symbol,
                ))
            ):
                return None, None
            chain_data = await self.market_data.get_option_chain(chain_symbol, expiration)

            target_symbols = {
                candidate.lower_strike: candidate.lower_symbol
                or (candidate.lower_quote.symbol if candidate.lower_quote is not None else ""),
                candidate.center_strike: candidate.center_symbol
                or (candidate.center_quote.symbol if candidate.center_quote is not None else ""),
                candidate.upper_strike: candidate.upper_symbol
                or (candidate.upper_quote.symbol if candidate.upper_quote is not None else ""),
            }
            enforce_symbols = (
                match_symbols
                if match_symbols is not None
                else (not self.settings.paper_trading or any(target_symbols.values()))
            )
            bids: dict[float, float] = {}
            marks: dict[float, float] = {}
            asks: dict[float, float] = {}
            ois: dict[float, int] = {}
            legs: list[dict[str, Any]] = []

            if enforce_symbols:
                matched_contracts = list(
                    find_chain_contracts_by_symbol(
                        chain_data, expiration, candidate.direction, target_symbols,
                    ).items()
                )
            else:
                matched_contracts = [
                    (strike, opt)
                    for strike, _, opt in iter_chain_options(
                        chain_data, expiration, direction=candidate.direction
                    )
                    if strike in target_symbols
                ]

            for strike, opt in matched_contracts:
                if not valid_quote_prices(
                    opt.get("bid"), opt.get("ask"), opt.get("mark")
                ):
                    log.warning("live_spread_invalid_selected_quote", strike=strike)
                    return None, None
                bid = float(opt["bid"])
                mark = float(opt["mark"])
                ask = float(opt["ask"])
                bids[strike] = bid
                marks[strike] = mark
                asks[strike] = ask
                ois[strike] = opt.get("openInterest", 0)
                quote_time = opt.get("quoteTimeInLong")
                if self.settings.live_test_date is not None and not valid_pilot_leg(
                    opt, self.underlying, expiration, candidate.direction, strike, now_utc(),
                    self.settings.live_test_quote_max_age_seconds,
                ):
                    return None, None
                legs.append({
                    "strike": strike, "symbol": opt.get("symbol"),
                    "bid": bid, "ask": ask, "mark": mark,
                    "bid_size": opt.get("bidSize"),
                    "ask_size": opt.get("askSize"),
                    "midpoint": (bid + ask) / 2,
                    "quote_time_ms": quote_time,
                })

            if len(marks) < 3:
                log.warning("live_spread_incomplete", found=len(marks), expected=3)
                return None, None

            lo, ce, up = candidate.lower_strike, candidate.center_strike, candidate.upper_strike
            if self.settings.paper_trading and self.settings.paper_min_oi_per_leg > 0:
                if any(ois.get(s, 0) < self.settings.paper_min_oi_per_leg for s in [lo, ce, up]):
                    log.warning("paper_spread_insufficient_oi", ois=ois)
                    return None, None
            spread_bid = bids[lo] + bids[up] - 2 * asks[ce]
            spread_mark = marks[lo] + marks[up] - 2 * marks[ce]
            spread_ask = asks[lo] + asks[up] - 2 * bids[ce]

            if spread_mark <= 0:
                log.warning("live_spread_nonpositive", mark=spread_mark)
                return None, None

            observation = {
                "source": type(self.market_data).__name__,
                "requested_at": requested_at.isoformat(),
                "received_at": now_utc().isoformat(),
                "legs": legs,
                "spread": {"bid": spread_bid, "mark": spread_mark, "ask": spread_ask},
            }
            return LiveSpread(bid=spread_bid, mark=spread_mark, ask=spread_ask), observation

        except Exception as e:
            log.warning("live_spread_fetch_failed", error=str(e))
            return None, None

    def _pilot_quote_expired(self, now: dt.datetime) -> bool:
        """Recheck the already validated quote after broker reads and durable writes."""
        if self.settings.live_test_date is None:
            return False
        legs = (self._spread_observation or {}).get("legs", ())
        return len(legs) != 3 or any(
            not 0 <= now.timestamp() - leg["quote_time_ms"] / 1000
            <= self.settings.live_test_quote_max_age_seconds
            for leg in legs
        )

    def _execution_observation(
        self, phase: str, limit_price: float | None = None
    ) -> dict[str, object]:
        return {
            "phase": phase, "observed_at": now_utc().isoformat(),
            "limit_price": limit_price, "quote": self._spread_observation,
            "paper_commission_per_contract": self.settings.paper_commission_per_contract,
            "paper_slippage_per_spread": self.settings.paper_slippage_per_spread,
            "quote_available": self._spread_observation is not None,
            "timing_note": "local observation; fill-detected quotes follow broker execution",
        }

    def _with_before_submit_evidence(
        self, snapshot: dict[str, object], limit_price: float
    ) -> dict[str, object]:
        """Put the mandatory before-submit evidence in the intent's own INSERT.

        One statement: if it fails, no SUBMITTING intent is left holding its index.
        """
        if self.settings.record_live_execution and not self.settings.paper_trading:
            snapshot["execution_observations"] = [
                self._execution_observation("before_submit", limit_price)
            ]
        return snapshot

    async def _record_execution_quote(
        self, candidate: ButterflyCandidate, intent_id: int | None,
        phase: str, *, refresh: bool = False, limit_price: float | None = None,
    ) -> None:
        if not self.settings.record_live_execution or self.settings.paper_trading:
            return
        event_at = now_utc().isoformat()
        if refresh:
            try:
                await asyncio.wait_for(self._fetch_live_spread(candidate), timeout=3)
            except Exception:
                self._spread_observation = None
        observation = self._execution_observation(phase, limit_price)
        observation["event_at"] = event_at
        try:
            if intent_id is None or self.intent_queries is None:
                raise RuntimeError("execution recording requires durable order intents")
            await self.intent_queries.append_execution_observation(intent_id, observation)
        except Exception:
            # Before submission audit persistence is mandatory. After a fill,
            # never turn a confirmed execution into an ambiguous order outcome.
            if phase == "before_submit":
                raise
            log.error("execution_observation_write_failed", phase=phase)

    async def _record_cancel_quote(
        self, candidate: ButterflyCandidate, intent_id: int, event_at: str,
    ) -> None:
        quote = None
        try:
            _, quote = await asyncio.wait_for(self._load_spread_observation(candidate), timeout=3)
        except TimeoutError:
            log.warning("cancel_quote_capture_timed_out", intent_id=intent_id)
        observation = self._execution_observation("cancel_requested")
        observation.update(event_at=event_at, quote=quote, quote_available=quote is not None)
        observation["timing_note"] = "local quote sampled asynchronously after cancel dispatch"
        try:
            await asyncio.wait_for(
                self.intent_queries.append_execution_observation(intent_id, observation), timeout=3
            )
        except Exception:
            log.error("execution_observation_write_failed", phase="cancel_requested")

    async def stop_background_tasks(self) -> None:
        """Join bounded cancel evidence work before closing broker and database clients."""
        if self._cancel_quote_tasks:
            await asyncio.gather(*self._cancel_quote_tasks)

    def _commission(self) -> float:
        """One side's fee in option points per spread (not aggregate dollars)."""
        legs = 4
        return legs * self.settings.paper_commission_per_contract / 100

    def _mark_paper_fill(
        self,
        side: str,
        price: float,
        spread: LiveSpread | None,
    ) -> dict[str, object]:
        """Return a paper fill at ``price`` plus fees, with execution drag as metadata.

        Entries pass the observed ask (what the live entry limit pays); exits pass
        the signal mark.
        """
        commission = self._commission()
        if side == "entry":
            fill_price = round(price + commission, 2)
            marketable = round(
                (spread.ask if spread is not None else price)
                + self.settings.paper_slippage_per_spread
                + commission,
                2,
            )
            drag = marketable - fill_price
        else:
            fill_price = round(price - commission, 2)
            marketable = round(
                (spread.bid if spread is not None else price)
                - self.settings.paper_slippage_per_spread
                - commission,
                2,
            )
            drag = fill_price - marketable

        diagnostics: dict[str, object] = {
            "observed_bid": spread.bid if spread is not None else None,
            "observed_mark": spread.mark if spread is not None else price,
            "observed_ask": spread.ask if spread is not None else None,
            f"marketable_{side}_estimate": marketable,
            "estimated_execution_drag": round(max(0.0, drag), 2),
            "configured_slippage": self.settings.paper_slippage_per_spread,
            "configured_fill_buffer": self.settings.paper_fill_buffer,
        }
        if side == "exit":
            diagnostics.update(self._live_rule_exit_diagnostics(spread, commission))
        return {
            "order_id": "PAPER",
            "fill_price": fill_price,
            "fill_price_before_fees": price,
            "fill_time": now_utc(),
            "paper_fill_model": "ask_entry_v1",
            "execution_diagnostics": diagnostics,
        }

    def _live_rule_exit_diagnostics(
        self, spread: LiveSpread | None, commission: float
    ) -> dict[str, object]:
        """What the configured live exit rule would submit and expect on this quote.

        Metadata only: paper P&L stays at the signal mark. The estimate is the exit-ladder
        study's primary fill model on a quote that does not move.
        """
        rule = self.settings.exit_pricing
        if spread is None:
            return {"live_exit_rule": rule, "live_rule_first_limit": None,
                    "live_rule_exit_estimate": None}
        mid = (spread.bid + spread.ask) / 2
        kwargs = dict(
            ladder_step=self.settings.price_ladder_step,
            ladder_steps=self.settings.price_ladder_steps,
            underlying=self.underlying,
        )
        estimate = static_quote_estimate(rule, spread.bid, mid, **kwargs)
        return {
            "live_exit_rule": rule,
            "live_rule_first_limit": exit_limit(rule, 0, spread.bid, mid, **kwargs),
            "live_rule_exit_estimate": round(estimate - commission, 2),
        }

    async def _record_broker_status(
        self, intent_id: int, status: str, payload: dict | None = None,
    ) -> None:
        assert self.intent_queries is not None
        try:
            result = (
                await self.intent_queries.update_broker_status(intent_id, status, payload)
                if payload is not None
                else await self.intent_queries.update_broker_status(intent_id, status)
            )
        except Exception as exc:
            raise AmbiguousOrderError(f"Intent {intent_id} status write failed") from exc
        if isinstance(result, IntentStatusUpdate):
            if status == "CANCEL_REQUESTED" and result.status == "CANCELED":
                # A poll already recorded cancellation. Still verify the post-cancel read.
                return
            if not result.applied or result.status != status:
                raise AmbiguousOrderError(
                    f"Intent {intent_id} refused {status}, durable status {result.status}"
                )

    async def _record_order_id(self, intent_id: int, order_id: str) -> None:
        assert self.intent_queries is not None
        result = await self.intent_queries.mark_broker_order_id(intent_id, order_id)
        if isinstance(result, IntentStatusUpdate) and (
            not result.applied or result.status != "SUBMITTED"
        ):
            raise AmbiguousOrderError(f"Intent {intent_id} acknowledgement conflicts with DB")

    async def _submit_rejected(
        self, intent_id: int | None, error: OrderRejectedError, side: str
    ) -> TerminalOrderError:
        """Record a definitive submit rejection and return the ladder-stopping error.

        Unrecorded, the intent stays active and holds its index, so that raises instead.
        """
        log.error(
            f"{side}_order_rejected_at_submit",
            http_status=error.status_code,
            body=error.body,
        )
        if intent_id is not None and self.intent_queries is not None:
            try:
                result = await self.intent_queries.update_broker_status(
                    intent_id,
                    "REJECTED",
                    {"http_status": error.status_code, "error": error.body},
                )
                if isinstance(result, IntentStatusUpdate) and (
                    not result.applied or result.status != "REJECTED"
                ):
                    raise AmbiguousOrderError("Submission rejection conflicts with durable intent")
            except Exception as db_error:
                log.error("intent_reject_record_failed", error=str(db_error))
                raise IntentPersistenceError(
                    f"{side} order was rejected at submit (HTTP {error.status_code}), but "
                    "its intent could not be recorded REJECTED; reconcile the intent"
                ) from db_error
        return TerminalOrderError("REJECTED", "not-placed")

    async def _mark_intent_unknown(self, intent_id: int | None, error: str) -> None:
        """Best-effort bookkeeping: a DB fault here must not mask the ambiguity."""
        if intent_id is None or self.intent_queries is None:
            return
        try:
            result = await self.intent_queries.mark_unknown(intent_id, error)
            if isinstance(result, IntentStatusUpdate) and not result.applied:
                log.warning("intent_unknown_refused", intent_id=intent_id, status=result.status)
        except Exception as e:
            log.error("intent_mark_unknown_failed", intent_id=intent_id, error=str(e))

    async def bot_order_ids(self) -> set[str]:
        """Every broker order id this bot sent today: this process's and each durable intent's.

        Raises BrokerStateUnknownError when the intents cannot be read: without them an
        earlier process's order would look like the operator's.
        """
        ids = set(self._sent_order_ids)
        if self.intent_queries is not None:
            try:
                intents = await self.intent_queries.intents_for_day(
                    self.underlying, session_date()
                )
            except Exception as e:
                raise BrokerStateUnknownError("bot order intents are unreadable") from e
            ids |= {str(i.get("broker_order_id") or "").strip() for i in intents}
        return ids - {""}

    async def _operator_exit_conflict(
        self,
        candidate: ButterflyCandidate,
        quantity: int,
        entry_time: dt.datetime | None,
    ) -> str | None:
        """Why the operator owns the exit, or None when a bot exit order is safe.

        Legs that differ from the fly with no operator order to explain them raise
        BrokerStateUnknownError: no order now, but the bot keeps the exit.
        """
        expected = {
            candidate.lower_symbol: quantity,
            candidate.center_symbol: -2 * quantity,
            candidate.upper_symbol: quantity,
        }
        if len(expected) != 3 or not all(expected):
            return None  # No leg symbols to compare; keep the pre-existing behavior.
        positions, orders = await read_exit_broker_state(self.schwab, self.underlying)
        reason, _ = operator_exit_evidence(
            orders, set(expected), entry_time, await self.bot_order_ids(),
        )
        if reason is not None:
            return reason
        held = {symbol: positions.get(symbol, 0) for symbol in expected}
        if held != expected:
            raise BrokerStateUnknownError(
                f"held legs {held} do not match the fly and no operator order explains it"
            )
        return None

    async def _assert_broker_flat_before_entry(self) -> bool:
        """Return False if broker positions cannot be read; raise if any exist.

        Defense in depth for live entries: with no active trade, any option
        position in this underlying means an earlier order filled without being
        recorded, so submitting another entry could double the position.
        """
        try:
            positions = broker_option_positions(
                await self.schwab.get_account_snapshot(), self.underlying
            )
        except Exception as e:
            log.warning("entry_position_check_failed", error=str(e))
            return False
        if positions:
            log.error(
                "entry_blocked_broker_positions_exist",
                symbols=sorted(positions),
            )
            raise AmbiguousOrderError(
                f"Broker already holds {len(positions)} {self.underlying} option "
                "position(s) before entry; reconcile broker state"
            )
        return True

    async def _entry_blocked_by_working_orders(
        self, exclude_intent_id: int | None = None
    ) -> bool:
        today = session_date()
        try:
            todays_orders = await self.schwab.get_todays_orders()
        except Exception as e:
            log.warning("open_orders_check_failed", error=str(e))
            return True

        known_order_ids: set[str] = set()
        all_intents: list[dict[str, Any]] = []
        if self.intent_queries is not None:
            try:
                known_order_ids = await self.intent_queries.active_broker_order_ids(
                    self.underlying,
                    today,
                    exclude_intent_id=exclude_intent_id,
                )
                all_intents = await self.intent_queries.intents_for_day(self.underlying, today)
            except Exception as e:
                log.warning("open_order_intent_check_failed", error=str(e))
                return True

        intents_by_oid: dict[str, dict[str, Any]] = {}
        for intent in all_intents:
            oid = _normalize_order_id(intent.get("broker_order_id"))
            if oid:
                intents_by_oid[oid] = intent
        all_intent_ids = set(intents_by_oid)
        has_linked_entry = any(
            i.get("side") == "ENTRY"
            and i.get("status") == "FILLED"
            and i.get("trade_id") is not None
            for i in all_intents
        )

        for order in todays_orders:
            ids = order_ids(order)
            symbols, instructions, readable = _order_legs(order)
            relevant = (
                bool(ids & (self._sent_order_ids | all_intent_ids))
                or not readable
                or any(matches_underlying(sym, self.underlying) for sym in symbols)
            )
            if not relevant or not order_has_execution(order):
                continue
            if (
                order.get("status") != "FILLED"
                or order_status_unknown(order)
                or not ids
            ):
                reason = "Unresolved broker execution exists before entry"
                if self.active_entry is not None:
                    self.active_entry.mark_unsafe(reason)
                raise AmbiguousOrderError(reason)
            matched_intents = [intents_by_oid[oid] for oid in ids if oid in intents_by_oid]
            if matched_intents:
                for intent in matched_intents:
                    if intent.get("status") != "FILLED" or intent.get("trade_id") is None:
                        reason = (
                            f"Prior order {_normalize_order_id(intent.get('broker_order_id'))} "
                            "executed without a linked trade"
                        )
                        if self.active_entry is not None:
                            self.active_entry.mark_unsafe(reason)
                        raise AmbiguousOrderError(reason)
                continue
            if ids & self._sent_order_ids:
                reason = "Earlier order executed before entry retry"
                if self.active_entry is not None:
                    self.active_entry.mark_unsafe(reason)
                raise AmbiguousOrderError(reason)
            if (
                readable
                and all(i.endswith("_TO_CLOSE") for i in instructions)
                and has_linked_entry
            ):
                continue
            reason = "Unaccounted broker execution exists before entry"
            if self.active_entry is not None:
                self.active_entry.mark_unsafe(reason)
            raise AmbiguousOrderError(reason)

        # A partial fill, or a status that is missing or unmapped, may still be working.
        working = [
            o for o in todays_orders
            if (order_status_unknown(o) or order_statuses(o) & ACTIVE_ORDER_STATUSES)
            and order_ids(o).isdisjoint(known_order_ids)
        ]
        if not working:
            return False

        log.error(
            "entry_blocked_open_orders_exist",
            count=len(working),
            order_ids=[o.get("orderId") for o in working],
        )
        return True

    async def _create_intent(self, *, side: str, **kwargs: Any) -> int:
        """A missing INSERT reply is unsafe persistent state, before any broker write."""
        assert self.intent_queries is not None
        try:
            return await self.intent_queries.create_intent(side=side, **kwargs)
        except asyncio.CancelledError:
            # Shutdown (SIGTERM cancels the loops), not a safety halt. A row this INSERT
            # may have committed is refused by the next startup's reconciliation.
            log.warning("intent_create_cancelled", side=side)
            raise
        except Exception as exc:
            # A single autocommit statement rolls back on a definitive server error.
            # Connection errors can be synthesized by asyncpg (with a SQLSTATE), and
            # completion-unknown / shutdown errors do not prove that rollback.
            if (
                isinstance(exc, PostgresError)
                and exc.sqlstate
                and not exc.sqlstate.startswith("08")
                and exc.sqlstate not in {"40003", "57P01", "57P02", "57P03"}
            ):
                raise
            # Do not retry, adopt or terminalize a possibly committed row. Even an
            # empty read-back can race a still-finishing INSERT; a down DB proves
            # nothing.
            raise IntentPersistenceError(
                f"{side.lower()} intent creation outcome is unknown; "
                "no broker order submitted; manual reconciliation required"
            ) from exc

    async def execute_single_attempt(
        self,
        candidate: ButterflyCandidate,
        limit_price: float,
        quantity: int = 1,
        intent_id: int | None = None,
        wait_seconds: float | None = None,
        entry_can_submit: Callable[[], bool] | None = None,
    ) -> dict | None:
        """
        Place one butterfly order at limit_price. Wait for fill; cancel if unfilled.
        Returns fill dict on success, None otherwise.
        The retry loop and re-scanning live in TradeService — this is a single shot.

        Paper trading: fills immediately at the observed ask plus commission when that
        ask is within limit_price, as a marketable live limit would; otherwise unfilled.
        Live trading: places order, waits `wait_seconds` (default retry_interval_seconds),
        cancels if unfilled.
        """
        limit_price = self.settings.cap_paper_entry_debit(limit_price)
        log.info("entry_attempt", price=limit_price, center=candidate.center_strike,
                 width=candidate.wing_width, paper=self.settings.paper_trading)

        if self.settings.paper_trading:
            spread = await self._fetch_live_spread(candidate)
            if spread is None:
                log.warning("paper_entry_no_spread", center=candidate.center_strike)
                return None
            ask = round(spread.ask, 2)
            if not entry_fill_within_limit(ask, limit_price):
                log.warning(
                    "paper_entry_above_limit_blocked",
                    ask=ask,
                    limit_price=limit_price,
                    mark=spread.mark,
                )
                return None
            result = self._mark_paper_fill("entry", ask, spread)
            log.info(
                "paper_entry_filled_at_ask",
                fill_price=result["fill_price"],
                ask=ask,
                mark=spread.mark,
            )
            return result

        if (
            (self.active_entry is not None and not self.active_entry.can_submit())
            or (entry_can_submit is not None and not entry_can_submit())
        ):
            raise EntryWalkStoppedError("entry deadline or admission lock expired")
        admitted_walk = entry_can_submit is not None and self.settings.entry_pricing == "mid_walk"
        if self.settings.live_test_date is not None:
            from butterfly_guy.core.time_utils import session_date as live_session_date
            if (
                live_session_date() != self.settings.live_test_date or quantity != 1
                or limit_price > self.settings.live_test_max_debit
            ):
                return None
        if await self._entry_blocked_by_working_orders(exclude_intent_id=intent_id):
            if admitted_walk:
                raise EntryWalkStoppedError("entry broker orders cannot be cleared")
            return None

        # A live order may only be submitted after a fresh authoritative chain
        # proves that the butterfly is currently priceable. The caller's
        # candidate cost is selection evidence, not a safe availability fallback.
        if not await self._assert_broker_flat_before_entry():
            if admitted_walk:
                raise EntryWalkStoppedError("entry broker positions cannot be verified")
            return None
        spread = await self._fetch_live_spread(candidate, match_symbols=True)
        if spread is None:
            log.error(
                "live_entry_blocked_market_data_unavailable",
                center=candidate.center_strike,
            )
            if admitted_walk:
                raise EntryWalkStoppedError("locked entry fly is unpriceable")
            return None
        if (
            (self.active_entry is not None and not self.active_entry.can_submit())
            or (entry_can_submit is not None and not entry_can_submit())
        ):
            raise EntryWalkStoppedError("entry deadline or admission lock expired")

        order_spec = self.builder.build_butterfly_open(candidate, limit_price, quantity)
        entry_trade_date = (
            candidate.lower_quote.expiration
            if candidate.lower_quote is not None
            else get_0dte_expiration()
        )
        expected_entry_positions: dict[str, float] | None = None
        entry_symbols = (
            candidate.lower_symbol
            or (candidate.lower_quote.symbol if candidate.lower_quote is not None else ""),
            candidate.center_symbol
            or (candidate.center_quote.symbol if candidate.center_quote is not None else ""),
            candidate.upper_symbol
            or (candidate.upper_quote.symbol if candidate.upper_quote is not None else ""),
        )
        if all(entry_symbols) and len(set(entry_symbols)) == 3:
            expected_entry_positions = {
                entry_symbols[0]: float(quantity),
                entry_symbols[1]: float(-2 * quantity),
                entry_symbols[2]: float(quantity),
            }
        local_intent = intent_id is None and self.intent_queries is not None
        if local_intent:
            try:
                intent_id = await self._create_intent(
                    underlying=self.underlying,
                    trade_date=entry_trade_date,
                    side="ENTRY",
                    limit_price=limit_price,
                    quantity=quantity,
                    order_spec=order_spec,
                    candidate_snapshot=self._with_before_submit_evidence(
                        self._candidate_snapshot(candidate), limit_price
                    ),
                )
            except UniqueViolationError as exc:
                log.error("entry_blocked_active_intent", underlying=self.underlying)
                if admitted_walk:
                    if self.active_entry is not None:
                        self.active_entry.mark_unsafe("an active entry intent already exists")
                    raise AmbiguousOrderError("an active entry intent already exists") from exc
                raise
            # The INSERT passed the active-entry index: any earlier block has cleared.
            log.info("entry_intent_created", underlying=self.underlying)
        else:
            await self._record_execution_quote(
                candidate, intent_id, "before_submit", limit_price=limit_price
            )
        # Recheck after the intent INSERT and quote awaits. A prior terminal
        # cancellation can gain execution evidence after releasing its unique slot.
        if self.active_entry is not None and self.intent_queries is not None:
            try:
                priors = await self.intent_queries.intents_for_day(self.underlying, session_date())
                for prior in priors:
                    if prior.get("side") != "ENTRY" or prior.get("trade_id") is not None:
                        continue
                    payload = prior.get("raw_broker_payload")
                    if isinstance(payload, str):
                        payload = json.loads(payload)
                    if prior["status"] == "FILLED" or order_has_execution(payload or {}):
                        raise AmbiguousOrderError("Unlinked entry execution before submission")
            except Exception as exc:
                self.active_entry.mark_unsafe(str(exc))
                if local_intent:
                    try:
                        await self.intent_queries.cancel_unsent_entry(intent_id)
                    except Exception as db_error:
                        raise IntentPersistenceError("Cannot retire unsent intent") from db_error
                raise AmbiguousOrderError("Cannot clear earlier entry evidence") from exc
        expired = self._pilot_quote_expired(now_utc())
        gated = self.active_entry is not None and not self.active_entry.can_submit()
        if expired or gated or (entry_can_submit is not None and not entry_can_submit()):
            if local_intent:
                try:
                    await self.intent_queries.cancel_unsent_entry(intent_id)
                except Exception as exc:
                    raise IntentPersistenceError(
                        f"entry not submitted; reconcile unsent intent {intent_id}"
                    ) from exc
            if gated:
                raise EntryWalkStoppedError("broker safety gate changed during entry walk")
            if expired:
                raise EntryWalkStoppedError("entry quote expired before submission")
            raise EntryWalkStoppedError("entry deadline or admission lock expired")
        orders_placed.labels(underlying=self.underlying, order_type="entry").inc()
        start_time = now_utc()

        tracking = self.active_entry if intent_id is not None else None
        attempt_id: int | None = None
        handing_off = False
        outcome = EntryOutcome.FAILED
        if tracking is not None:
            attempt_id = tracking.begin(intent_id)
        try:
            order_id = await self.schwab.place_order(order_spec)
            normalized_order_id = _normalize_order_id(order_id)
            if tracking is not None:
                if not tracking.bind_order(normalized_order_id, attempt_id=attempt_id):
                    raise AmbiguousOrderError("Entry owner changed before acknowledgement")
            self._sent_order_ids.add(normalized_order_id)
            if intent_id is not None and self.intent_queries is not None:
                await self._record_order_id(intent_id, normalized_order_id)
                if tracking is not None and not tracking.mark_order_persisted(
                    intent_id, normalized_order_id, attempt_id=attempt_id
                ):
                    raise AmbiguousOrderError("Entry owner changed during acknowledgement")
            await self._record_execution_quote(candidate, intent_id, "broker_acknowledged")
            fill = await self._wait_for_fill(
                order_id,
                (
                    self.settings.retry_interval_seconds
                    if wait_seconds is None else wait_seconds
                ),
                intent_id=intent_id,
                requested_quantity=quantity,
                attempt_id=attempt_id,
                expected_entry_positions=expected_entry_positions,
                expected_trade_date=entry_trade_date,
                limit_price=limit_price,
            )

            if fill:
                _assert_entry_fill_within_limit(fill.net_fill_price, limit_price)
                elapsed = (now_utc() - start_time).total_seconds()
                order_fill_duration.labels(underlying=self.underlying).observe(elapsed)
                orders_filled.labels(underlying=self.underlying, order_type="entry").inc()
                log.info("entry_filled", order_id=order_id, price=fill.net_fill_price)
                await self._record_execution_quote(
                    candidate, intent_id, "fill_detected", refresh=True
                )
                result = _fill_result(fill, intent_id)
                handing_off = True
                return result

            if intent_id is not None and self.intent_queries is not None:
                await self._record_broker_status(
                    intent_id, "CANCEL_REQUESTED"
                )
            await self._cancel_then_settle(order_id, candidate, intent_id)
            log.info("entry_unfilled_cancelled", price=limit_price)
            post_fill = await self._check_post_cancel_fill(
                order_id,
                quantity,
                intent_id=intent_id,
                limit_price=limit_price,
                attempt_id=attempt_id,
                expected_entry_positions=expected_entry_positions,
                expected_trade_date=entry_trade_date,
            )
            if post_fill:
                await self._record_execution_quote(
                    candidate, intent_id, "post_cancel_fill_detected", refresh=True
                )
                handing_off = True
                return post_fill
            if tracking is not None:
                attempt = tracking.get_attempt(attempt_id)
                if attempt is None or not attempt.is_active or attempt.deadline is not None:
                    raise AmbiguousOrderError("Cancellation conflicts with observed entry fill")
            outcome = EntryOutcome.CANCELLED

        except EntryOrderReplacedError as e:
            outcome = EntryOutcome.REPLACED
            if tracking is not None:
                tracking.mark_unsafe(str(e))
            raise
        except asyncio.CancelledError:
            outcome = EntryOutcome.CANCELLED
            raise
        except (
            AmbiguousOrderError, BrokerFillError, PartialFillError,
            TerminalOrderError,
        ) as e:
            outcome = EntryOutcome.FAILED
            if tracking is not None:
                tracking.mark_unsafe(str(e))
            raise
        except OrderRejectedError as e:
            outcome = EntryOutcome.FAILED
            if tracking is not None:
                tracking.mark_unsafe(str(e))
            raise await self._submit_rejected(intent_id, e, "entry") from e
        except Exception as e:
            outcome = EntryOutcome.FAILED
            log.error("entry_attempt_failed", error=str(e))
            if tracking is not None:
                tracking.mark_unsafe(str(e))
            await self._mark_intent_unknown(intent_id, str(e))
            raise AmbiguousOrderError("entry order outcome is unknown") from e
        finally:
            # A confirmed fill stays owned across TradeService's DB writes.
            if tracking is not None and not handing_off:
                tracking.clear(outcome=outcome, attempt_id=attempt_id)

        return None

    async def execute_exit(
        self,
        candidate: ButterflyCandidate,
        current_value: float,
        quantity: int = 1,
        exit_reason: str | None = None,
        trade_id: int | None = None,
        entry_time: dt.datetime | None = None,
        on_progress: Callable[[], None] | None = None,
        paper_spread: LiveSpread | None = None,
    ) -> dict | None:
        """
        Execute exit at the signal mark in paper mode, or use the live price ladder.

        *entry_time* (the trade's entry fill) tells the operator's closes of this fly
        from closes of an earlier fly on the same legs.

        One exit is one episode: if broker state stays unknown past the step's settle
        budget, BrokerStateUnknownError ends this call but keeps the episode, and the
        next call for the trade resumes its price walk, trace and original deadline.
        Any other outcome (a fill, the deadline, a takeover, a halt) ends the episode.
        """
        episode = self._exit_episodes.get(trade_id)
        if episode is None:
            now = monotonic()
            episode = self._exit_episodes[trade_id] = {
                "deadline": now_utc()
                + dt.timedelta(seconds=self.settings.order_timeout_seconds),
                # counts across ladder cycles; the pricing rule decides restarts
                "submissions": 0,
                "recent_bids": deque(maxlen=EXIT_BID_ANCHOR_WINDOW),
                "recent_mids": deque(maxlen=EXIT_BID_ANCHOR_WINDOW),
                "step_trace": [],
                "progress_at": now,
            }
        else:
            log.warning(
                "exit_ladder_resumed", trade_id=trade_id, submissions=episode["submissions"]
            )
        try:
            result = await self._exit_ladder(
                candidate, current_value, quantity, exit_reason, trade_id, entry_time, episode,
                on_progress=on_progress, paper_spread=paper_spread,
            )
        except BrokerStateUnknownError:
            raise  # the same exit resumes from here on the next signal
        except BaseException:
            self._exit_episodes.pop(trade_id, None)
            raise
        self._exit_episodes.pop(trade_id, None)
        return result

    def exit_stalled_seconds(self, trade_id: int | None) -> float:
        """How long an unfinished exit has gone without a step; 0 when none is open."""
        episode = self._exit_episodes.get(trade_id)
        return 0.0 if episode is None else monotonic() - episode["progress_at"]

    async def _exit_ladder(
        self,
        candidate: ButterflyCandidate,
        current_value: float,
        quantity: int,
        exit_reason: str | None,
        trade_id: int | None,
        entry_time: dt.datetime | None,
        episode: dict[str, Any],
        on_progress: Callable[[], None] | None = None,
        paper_spread: LiveSpread | None = None,
    ) -> dict | None:
        step = self.settings.price_ladder_step
        max_steps = self.settings.price_ladder_steps
        retry_interval = self.settings.retry_interval_seconds

        if self.settings.paper_trading:
            spread = (
                paper_spread
                if paper_spread is not None
                else await self._fetch_live_spread(candidate)
            )
            result = self._mark_paper_fill("exit", current_value, spread)
            log.info(
                "paper_exit_filled_at_mark",
                fill_price=result["fill_price"],
                mark=current_value,
            )
            return {
                **result,
                "spread_bid": spread.bid if spread is not None else None,
                "spread_mark": spread.mark if spread is not None else current_value,
                "spread_ask": spread.ask if spread is not None else None,
                "forced": False,
                "ladder_steps": [],
            }

        deadline = episode["deadline"]
        # Anchor on the median of the last few bids (and mids): a single bad low tick must
        # not pin every later ladder step lower, while a sustained decline still does.
        recent_bids: deque[float] = episode["recent_bids"]
        recent_mids: deque[float] = episode["recent_mids"]
        step_trace: list[dict[str, float | int | bool | str | None]] = episode["step_trace"]

        while True:
            if now_utc() >= deadline:
                log.warning("exit_timeout")
                return None

            i = 0
            while i < max_steps:
                if now_utc() >= deadline:
                    log.warning("exit_timeout")
                    return None

                # Read the broker before pricing the step. A cancel Schwab confirmed can
                # still be listed working: wait (bounded) for the history to agree,
                # re-quoting each time, rather than send beside it or lose the walk.
                settle_until = monotonic() + EXIT_STATE_SETTLE_SECONDS
                while True:
                    spread = await self._fetch_live_spread(candidate)
                    if self.settings.live_test_date is not None and spread is None:
                        # No closing order based on a stale signal or earlier ladder quote,
                        # but one stale leg or a 429 burst is not a reason to stop
                        # managing the fly.
                        spread = await self._refetch_live_spread(candidate)
                        if spread is None:
                            raise BrokerFillError(
                                "live test exit requires fresh leg quotes; supervise broker"
                            )
                    try:
                        # Never race a close the operator started in Schwab, or resubmit
                        # after the operator closed the fly.
                        conflict = await self._operator_exit_conflict(
                            candidate, quantity, entry_time
                        )
                        break
                    except BrokerStateUnknownError as unknown:
                        if monotonic() >= settle_until or now_utc() >= deadline:
                            raise
                        log.warning("exit_waiting_for_broker_state", step=i, error=str(unknown))
                        await asyncio.sleep(POST_CANCEL_POLL_SECONDS)
                if conflict is not None:
                    log.warning("exit_handed_to_operator", step=i, reason=conflict)
                    raise OperatorExitTakeoverError(conflict)
                if on_progress is not None:
                    on_progress()
                # The reads can be slow: no new order once the exit's deadline has passed.
                if now_utc() >= deadline:
                    log.warning("exit_timeout", step=i)
                    return None

                # A quote that expires during persistence must not move the walk anchors.
                prior_bids, prior_mids = recent_bids.copy(), recent_mids.copy()
                if spread is not None:
                    recent_bids.append(spread.bid)
                    recent_mids.append((spread.bid + spread.ask) / 2)
                bid_anchor = statistics.median(recent_bids) if recent_bids else current_value
                mid_anchor = statistics.median(recent_mids) if recent_mids else current_value

                limit_price = exit_limit(
                    self.settings.exit_pricing, episode["submissions"], bid_anchor, mid_anchor,
                    ladder_step=step, ladder_steps=max_steps, underlying=self.underlying,
                )
                log.debug(
                    "exit_ladder_step", step=i, price=limit_price, rule=self.settings.exit_pricing,
                    bid_anchor=bid_anchor, mid_anchor=mid_anchor,
                )

                order_spec = self.builder.build_butterfly_close(candidate, limit_price, quantity)
                intent_id: int | None = None
                if self.intent_queries is not None:
                    snapshot = self._candidate_snapshot(candidate)
                    snapshot["exit_reason"] = exit_reason
                    try:
                        intent_id = await self._create_intent(
                            underlying=self.underlying,
                            trade_date=(
                                candidate.lower_quote.expiration
                                if candidate.lower_quote is not None
                                else get_0dte_expiration()
                            ),
                            trade_id=trade_id,
                            side="EXIT",
                            limit_price=limit_price,
                            quantity=quantity,
                            order_spec=order_spec,
                            candidate_snapshot=self._with_before_submit_evidence(
                                snapshot, limit_price
                            ),
                        )
                    except UniqueViolationError as e:
                        raise AmbiguousOrderError(
                            "an active exit intent already exists for this trade"
                        ) from e
                else:
                    await self._record_execution_quote(
                        candidate, intent_id, "before_submit", limit_price=limit_price
                    )
                # Intent creation or quote recording may have consumed the remaining
                # budget. No broker write has started, so this intent is safe to retire.
                start_time = now_utc()
                if start_time >= deadline or self._pilot_quote_expired(start_time):
                    log.warning(
                        "exit_timeout_before_submit" if start_time >= deadline
                        else "exit_quote_expired_before_submit", step=i, intent_id=intent_id,
                    )
                    if intent_id is not None and self.intent_queries is not None:
                        try:
                            await self.intent_queries.cancel_unsent_exit(intent_id)
                        except Exception as exc:
                            raise IntentPersistenceError(
                                f"exit not submitted, reconcile intent {intent_id}"
                            ) from exc
                    if start_time >= deadline:
                        return None
                    recent_bids = episode["recent_bids"] = prior_bids
                    recent_mids = episode["recent_mids"] = prior_mids
                    await asyncio.sleep(EXIT_QUOTE_RETRY_SECONDS)
                    continue  # recheck broker and quote, same step and original deadline

                episode["submissions"] += 1
                step_trace.append({
                    "step": i,
                    "rule": self.settings.exit_pricing,
                    "limit": limit_price,
                    "bid": spread.bid if spread is not None else None,
                    "mark": spread.mark if spread is not None else None,
                    "ask": spread.ask if spread is not None else None,
                    "filled": False,
                })
                orders_placed.labels(underlying=self.underlying, order_type="exit").inc()

                try:
                    order_id = await self.schwab.place_order(order_spec)
                    self._sent_order_ids.add(str(order_id).strip())
                    if intent_id is not None and self.intent_queries is not None:
                        await self._record_order_id(intent_id, order_id)
                    if on_progress is not None:
                        on_progress()
                    await self._record_execution_quote(candidate, intent_id, "broker_acknowledged")
                    fill = await self._wait_for_fill(
                        order_id,
                        retry_interval,
                        intent_id=intent_id,
                        requested_quantity=quantity,
                        operator_cancel_is_takeover=True,
                    )

                    if fill:
                        elapsed = (now_utc() - start_time).total_seconds()
                        order_fill_duration.labels(underlying=self.underlying).observe(elapsed)
                        orders_filled.labels(underlying=self.underlying, order_type="exit").inc()
                        log.info(
                            "exit_filled", order_id=order_id,
                            price=fill.net_fill_price, step=i,
                        )
                        await self._record_execution_quote(
                            candidate, intent_id, "fill_detected", refresh=True
                        )
                        return {
                            **_fill_result(fill, intent_id),
                            "spread_bid": spread.bid if spread is not None else None,
                            "spread_mark": spread.mark if spread is not None else None,
                            "spread_ask": spread.ask if spread is not None else None,
                            "ladder_steps": [
                                *step_trace[:-1],
                                {**step_trace[-1], "filled": True},
                            ] if step_trace else [{
                                "step": i,
                                "limit": limit_price,
                                "bid": None,
                                "mark": None,
                                "ask": None,
                                "filled": True,
                            }],
                        }

                    if intent_id is not None and self.intent_queries is not None:
                        await self._record_broker_status(
                            intent_id, "CANCEL_REQUESTED"
                        )
                    if on_progress is not None:
                        on_progress()
                    await self._cancel_then_settle(order_id, candidate, intent_id)
                    post_fill = await self._check_post_cancel_fill(
                        order_id, quantity, order_type="exit", intent_id=intent_id
                    )
                    if post_fill:
                        await self._record_execution_quote(
                            candidate, intent_id, "post_cancel_fill_detected", refresh=True
                        )
                        return {
                            **post_fill,
                            "spread_bid": spread.bid if spread is not None else None,
                            "spread_mark": spread.mark if spread is not None else None,
                            "spread_ask": spread.ask if spread is not None else None,
                            "ladder_steps": [
                                *step_trace[:-1],
                                {**step_trace[-1], "filled": True},
                            ],
                        }
                    episode["progress_at"] = monotonic()  # this step is settled
                    if on_progress is not None:
                        on_progress()
                    i += 1

                except (
                    AmbiguousOrderError, BrokerFillError, PartialFillError,
                    TerminalOrderError, OperatorExitTakeoverError,
                ):
                    raise
                except OrderRejectedError as e:
                    raise await self._submit_rejected(intent_id, e, "exit") from e
                except Exception as e:
                    log.error("exit_step_failed", step=i, error=str(e))
                    await self._mark_intent_unknown(intent_id, str(e))
                    raise AmbiguousOrderError("exit order outcome is unknown") from e

            log.warning("exit_ladder_exhausted")

    async def _refetch_live_spread(self, candidate: ButterflyCandidate) -> LiveSpread | None:
        """Re-fetch a fresh exit quote for up to EXIT_QUOTE_WAIT_SECONDS; no order meanwhile."""
        deadline = monotonic() + EXIT_QUOTE_WAIT_SECONDS
        while monotonic() < deadline:
            log.warning("exit_waiting_for_fresh_quote", center=candidate.center_strike)
            await asyncio.sleep(EXIT_QUOTE_RETRY_SECONDS)
            spread = await self._fetch_live_spread(candidate)
            if spread is not None:
                return spread
        return None

    async def _cancel_then_settle(
        self, order_id: str, candidate: ButterflyCandidate, intent_id: int | None,
    ) -> None:
        """Send the cancel; a failed DELETE is left to the post-cancel status check.

        Schwab refuses to cancel an order that already filled, so a cancel error is not
        evidence the order is unknown: the status check that always follows decides
        (FILLED is booked, CANCELED moves on, still working past the budget halts).
        """
        if (
            self.settings.record_live_execution and not self.settings.paper_trading
            and intent_id is not None and self.intent_queries is not None
            and not self._cancel_quote_tasks
        ):
            task = asyncio.create_task(
                self._record_cancel_quote(candidate, intent_id, now_utc().isoformat()),
                name=f"cancel_quote_{intent_id}",
            )
            self._cancel_quote_tasks.add(task)
            task.add_done_callback(self._cancel_quote_tasks.discard)
        try:
            await self.schwab.cancel_order(order_id)
        except Exception as e:
            log.warning("cancel_failed_checking_status", order_id=order_id, error=str(e))

    async def _check_post_cancel_fill(
        self,
        order_id: str,
        requested_quantity: int,
        order_type: str = "entry",
        intent_id: int | None = None,
        limit_price: float | None = None,
        attempt_id: int | None = None,
        expected_entry_positions: dict[str, float] | None = None,
        expected_trade_date: dt.date | None = None,
    ) -> dict | None:
        """After a cancel, confirm the order didn't sneak through as filled."""
        try:
            deadline = monotonic() + POST_CANCEL_SETTLE_SECONDS
            while True:
                try:
                    status = await self.schwab.get_order_status(order_id)
                except Exception as e:
                    # One failed read (429, 5xx, timeout, a 401 mid token reload) says
                    # nothing about the order; only a budget of failures is ambiguous.
                    if monotonic() >= deadline:
                        raise
                    log.warning("post_cancel_status_read_failed", order_id=order_id, error=str(e))
                    await asyncio.sleep(POST_CANCEL_POLL_SECONDS)
                    continue
                if self.active_entry is not None and order_has_execution(status) and (
                    _has_missing_status(status)
                ):
                    raise PartialFillError("Execution with missing broker order status")
                status = _polled_order(status, order_id)
                order_status = status.get("status")
                statuses = order_statuses(status)
                missing_status = _has_missing_status(status)
                terminal_failure = next(
                    (value for value in ("REJECTED", "EXPIRED") if value in statuses),
                    None,
                )
                if (
                    intent_id is not None
                    and not missing_status
                    and order_status == "FILLED"
                    and not terminal_failure
                    and not (statuses & (PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES))
                    and self.active_entry is not None
                ):
                    self.active_entry.observe_fill(
                        intent_id, order_id=order_id, attempt_id=attempt_id
                    )
                if (
                    intent_id is not None
                    and self.intent_queries is not None
                    and not missing_status
                ):
                    await self._record_broker_status(
                        intent_id, terminal_failure or order_status, status
                    )
                if order_status != "FILLED" and order_has_execution(status):
                    raise PartialFillError(
                        f"Order {order_id} has a filled quantity after cancel"
                    )
                if statuses & PARTIAL_FILL_STATUSES:
                    raise PartialFillError(
                        f"Order {order_id} is partially filled after cancel; "
                        "reconcile broker state"
                    )
                # Only a final status ends the wait: anything else (PENDING_REPLACE,
                # AWAITING_*, a new status, or none on any node) may still fill, and
                # the next ladder step must not be sent beside it.
                unsettled = statuses - POST_CANCEL_SETTLED_STATUSES
                if not unsettled and not missing_status:
                    break
                if monotonic() >= deadline:
                    pending = ", ".join(sorted(unsettled)) or "missing its status"
                    raise PartialFillError(
                        f"Order {order_id} is still {pending} "
                        f"{POST_CANCEL_SETTLE_SECONDS:g}s after cancel; reconcile broker state"
                    )
                log.info(
                    "post_cancel_awaiting_settle",
                    order_id=order_id,
                    statuses=sorted(unsettled),
                    missing_status=missing_status,
                )
                await asyncio.sleep(POST_CANCEL_POLL_SECONDS)
            if terminal_failure:
                raise TerminalOrderError(terminal_failure, order_id)
            if order_type == "exit" and order_status == "REPLACED":
                raise OperatorExitTakeoverError("operator replaced bot exit order")
            if order_status == "REPLACED":
                raise EntryOrderReplacedError("operator replaced bot entry order")
            if order_status == "FILLED":
                fill = parse_broker_fill(status, requested_quantity, order_id)
                if order_type == "entry":
                    if expected_entry_positions is not None and expected_trade_date is not None:
                        validate_entry_fill(
                            status,
                            fill,
                            expected_positions=expected_entry_positions,
                            trade_date=expected_trade_date,
                            limit_price=limit_price,
                        )
                    elif limit_price is not None:
                        _assert_entry_fill_within_limit(
                            fill.net_fill_price, limit_price
                        )
                log.warning(
                    "post_cancel_fill_detected",
                    order_id=order_id,
                    price=fill.net_fill_price,
                    order_type=order_type,
                )
                orders_filled.labels(underlying=self.underlying, order_type=order_type).inc()
                return {
                    **_fill_result(fill, intent_id),
                    "post_cancel": True,
                }
        except Exception as e:
            if isinstance(
                e,
                (
                    AmbiguousOrderError, BrokerFillError, PartialFillError,
                    TerminalOrderError, OperatorExitTakeoverError, EntryOrderReplacedError,
                ),
            ):
                raise
            log.warning("post_cancel_check_failed", error=str(e))
            await self._mark_intent_unknown(intent_id, str(e))
            raise AmbiguousOrderError("post-cancel broker state is unknown") from e
        return None

    async def _wait_for_fill(
        self,
        order_id: str,
        timeout: int,
        intent_id: int | None = None,
        requested_quantity: int = 1,
        operator_cancel_is_takeover: bool = False,
        attempt_id: int | None = None,
        expected_entry_positions: dict[str, float] | None = None,
        expected_trade_date: dt.date | None = None,
        limit_price: float | None = None,
    ) -> BrokerFill | None:
        """Poll order status until filled or timeout."""
        # Monotonic deadline so broker request latency counts against the timeout.
        deadline = monotonic() + timeout
        poll_interval = 2

        while monotonic() < deadline:
            try:
                status = await self.schwab.get_order_status(order_id)
                if self.active_entry is not None and order_has_execution(status) and (
                    _has_missing_status(status)
                ):
                    raise PartialFillError("Execution with missing broker order status")
                status = _polled_order(status, order_id)
                if _has_missing_status(status):
                    # No authoritative status for the whole tree, even with a FILLED
                    # parent. Preserve the last real intent status and the same deadline.
                    log.warning("order_poll_missing_status", order_id=order_id)
                    await asyncio.sleep(poll_interval)
                    continue
                order_status = status.get("status", "")
                statuses = order_statuses(status)
                terminal_failure = next(
                    (value for value in ("REJECTED", "EXPIRED") if value in statuses),
                    None,
                )
                if (
                    intent_id is not None
                    and order_status == "FILLED"
                    and not terminal_failure
                    and not (statuses & (PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES))
                    and self.active_entry is not None
                ):
                    self.active_entry.observe_fill(
                        intent_id, order_id=order_id, attempt_id=attempt_id
                    )
                if intent_id is not None and self.intent_queries is not None:
                    await self._record_broker_status(
                        intent_id, terminal_failure or order_status, status
                    )

                if order_status != "FILLED" and order_has_execution(status):
                    raise PartialFillError(
                        f"Order {order_id} has execution evidence on {order_status}"
                    )
                if statuses & (PARTIAL_FILL_STATUSES | CANCEL_PENDING_STATUSES):
                    raise PartialFillError(
                        f"Order {order_id} is partially filled; reconcile broker state"
                    )
                if terminal_failure:
                    log.warning(
                        "order_terminal_status",
                        status=terminal_failure,
                        order_id=order_id,
                    )
                    raise TerminalOrderError(terminal_failure, order_id)
                if order_status == "FILLED":
                    fill = parse_broker_fill(status, requested_quantity, order_id)
                    if expected_entry_positions is not None and expected_trade_date is not None:
                        validate_entry_fill(
                            status,
                            fill,
                            expected_positions=expected_entry_positions,
                            trade_date=expected_trade_date,
                            limit_price=limit_price,
                        )
                    elif limit_price is not None:
                        _assert_entry_fill_within_limit(fill.net_fill_price, limit_price)
                    return fill
                if operator_cancel_is_takeover and order_status in {"CANCELED", "REPLACED"}:
                    # The bot cancels only after this wait returns: someone else did.
                    raise OperatorExitTakeoverError(
                        f"operator {order_status.lower()} bot exit order"
                    )
                if order_status == "REPLACED":
                    # An entry edited in Schwab: the replacement is the operator's order.
                    # Stop now; never cancel it or send another entry beside it.
                    raise EntryOrderReplacedError("operator replaced bot entry order")
                if order_status == "CANCELED":
                    log.warning("order_terminal_status", status=order_status, order_id=order_id)
                    return False

            except Exception as e:
                if isinstance(
                    e,
                    (
                        AmbiguousOrderError, BrokerFillError, PartialFillError, TerminalOrderError,
                        OperatorExitTakeoverError, EntryOrderReplacedError,
                    ),
                ):
                    raise
                log.warning("order_poll_error", error=str(e))

            await asyncio.sleep(poll_interval)

        return False
