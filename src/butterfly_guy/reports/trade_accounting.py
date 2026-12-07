"""Reporting-only cash reconciliation. Never changes the trade or risk ledgers.

Intraday live rows store gross option points; live cash settlements already store
net cash in points. Paper fills already include modeled commissions. Keep those
three conventions separate. Confirm intraday fees only from complete, balanced
posted transactions, never from the configured paper commission or an order quote.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal, InvalidOperation
from typing import Any

from butterfly_guy.core.time_utils import EASTERN


def _decimal(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("nonfinite cash evidence")
    return result


def _metadata(row: Any) -> dict[str, Any]:
    raw = row.get("metadata") or {}
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


def paper_execution_mark(metadata: dict[str, Any], side: str) -> float | None:
    observation = metadata.get(f"{side}_execution_diagnostics") or {}
    # Without a quote, observed_mark can be the price supplied by the fill model.
    if observation.get("observed_bid") is None and observation.get("observed_ask") is None:
        return None
    mark = observation.get("observed_mark")
    return None if mark is None else float(mark)


def fill_costs_usd(
    row: dict[str, Any], *, entry_mark: float | None, exit_mark: float | None,
) -> tuple[float | None, float | None]:
    """Signed costs against order-time quotes, using booked fills and trade quantity."""
    scale = 100 * int(row.get("quantity") or 1)
    entry_cost = None if entry_mark is None else round(
        (float(row["entry_price"]) - entry_mark) * scale, 2
    )
    exit_price = row.get("exit_price")
    if row.get("exit_reason") == "cash_settled":
        exit_cost = 0.0
    elif exit_mark is None or exit_price is None:
        exit_cost = None
    else:
        exit_cost = round((exit_mark - float(exit_price)) * scale, 2)
    return entry_cost, exit_cost


def trade_accounting(row: Any) -> dict[str, Any]:
    """Dollar reporting fields; missing actual fees/net remain None."""
    meta = _metadata(row)
    scale = 100 * int(row.get("quantity") or 1)
    ledger = None if row.get("pnl") is None else round(float(row["pnl"]) * scale, 2)
    result = dict(gross_pnl_usd=None, actual_fees_usd=None, net_pnl_usd=None,
                  fee_status="pending")
    if meta.get("paper_fill_model"):
        result.update(net_pnl_usd=ledger, fee_status="modeled_in_fills")
    elif row.get("exit_price") is not None and ledger is not None:
        gross = round((float(row["exit_price"]) - float(row["entry_price"])) * scale, 2)
        result["gross_pnl_usd"] = gross
        if row.get("exit_reason") == "cash_settled":
            provisional = meta.get("settlement_provisional", False)
            result.update(actual_fees_usd=None if provisional else round(gross - ledger, 2),
                          net_pnl_usd=ledger,
                          fee_status="provisional" if provisional else "confirmed")
        else:
            cash = meta.get("broker_cash_pnl") or {}
            result["fee_status"] = cash.get("fee_status", "pending")
            if cash.get("fee_status") == "confirmed" and cash.get("gross_pnl_usd") == gross:
                result.update(cash)
            elif cash.get("fee_status") == "confirmed":
                result["fee_status"] = "stale"
    return result


def posted_trade_accounting(transactions: list[dict[str, Any]], row: Any) -> dict[str, Any]:
    """Require exact signed leg quantities, explicit fees and matching fill cash.

    The day export can include manual trades. Mixed instruments, repeated/shared
    legs, missing cash/fees, or conflicting evidence are not allocated heuristically.
    This deliberately leaves ambiguous attribution unavailable for operator review.
    """
    result = trade_accounting(row)
    if _metadata(row).get("paper_fill_model") or row.get("exit_reason") == "cash_settled":
        return result
    result.update(actual_fees_usd=None, net_pnl_usd=None, fee_status="pending")
    symbols = [row.get(f"{leg}_symbol") for leg in ("lower", "center", "upper")]
    if not all(symbols) or len(set(symbols)) != 3 or result["gross_pnl_usd"] is None:
        return {**result, "fee_status": "unavailable"}
    quantity = _decimal(row.get("quantity") or 1)
    expected = dict(zip(symbols, (quantity, -2 * quantity, quantity), strict=True))
    totals = {side: dict.fromkeys(symbols, Decimal(0)) for side in ("OPENING", "CLOSING")}
    gross = dict.fromkeys(totals, Decimal(0))
    net = fees = Decimal(0)
    missing_fees = False
    day = str(row["trade_date"])[:10]
    try:
        for txn in transactions:
            if txn.get("type") != "TRADE":
                continue
            items = txn.get("transferItems") or []
            legs = [i for i in items if (i.get("instrument") or {}).get("assetType")
                    != "CURRENCY"]
            if not any((i.get("instrument") or {}).get("symbol") in expected for i in legs):
                continue
            timestamp = dt.datetime.fromisoformat(txn["time"])
            if timestamp.tzinfo is None:
                raise ValueError("missing transaction timezone")
            if timestamp.astimezone(EASTERN).date().isoformat() != day:
                continue
            if txn.get("status") != "VALID":
                continue  # not yet posted
            if any(i["instrument"]["symbol"] not in expected for i in legs):
                raise ValueError("mixed transaction")
            fee_items = [i for i in items if i.get("feeType")]
            if fee_items:
                cash = sum((_decimal(i["cost"]) for i in legs), Decimal(0))
                charge = -sum((_decimal(i["cost"]) for i in fee_items), Decimal(0))
                posted = _decimal(txn["netAmount"])
                if charge < 0 or abs(cash - charge - posted) > Decimal("0.01"):
                    raise ValueError("unbalanced transaction")
                net += posted
                fees += charge
            else:
                # Absence of fee evidence is not confirmation of zero, but its legs
                # still count: shared or excess activity must not be hidden.
                missing_fees = True
            for item in legs:
                side = item["positionEffect"]
                symbol = item["instrument"]["symbol"]
                amount = _decimal(item["amount"])
                sign = {"OPENING": 1, "CLOSING": -1}[side]
                if amount * sign * expected[symbol] <= 0:
                    raise ValueError("contradictory leg direction")
                totals[side][symbol] += amount
                gross[side] += _decimal(item["cost"])
        for side, sign in (("OPENING", 1), ("CLOSING", -1)):
            if any(totals[side][s] * sign * expected[s] < 0
                   or abs(totals[side][s]) > abs(expected[s]) for s in symbols):
                raise ValueError("excess or contradictory leg quantities")
            if any(totals[side][s] != sign * expected[s] for s in symbols):
                return result
        scale = 100 * quantity
        if (abs(gross["OPENING"] + _decimal(row["entry_price"]) * scale) > Decimal("0.01")
                or abs(gross["CLOSING"] - _decimal(row["exit_price"]) * scale)
                > Decimal("0.01")):
            raise ValueError("transactions do not match fills")
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return {**result, "fee_status": "unavailable"}
    if missing_fees:
        return result
    return {**result, "actual_fees_usd": float(fees.quantize(Decimal("0.01"))),
            "net_pnl_usd": float(net.quantize(Decimal("0.01"))), "fee_status": "confirmed"}
