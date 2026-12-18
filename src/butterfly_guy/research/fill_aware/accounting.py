"""Posted broker cash reconciliation and simulated cash booking for fill-aware replay."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.reports.trade_accounting import posted_trade_accounting
from butterfly_guy.research.fill_aware.models import (
    CASH_TOLERANCE_USD,
    CONTRACTS_PER_SIDE,
    MULTIPLIER,
    CashLedger,
    FlySpec,
    OutcomeStatus,
)

_UNRESOLVED_OR_NO_FILL_STATUSES: frozenset[str] = frozenset(
    {
        "open",
        "unknown",
        "confirmed_no_entry",
        "blocked",
        "rejected",
        "canceled",
        "unfilled",
    }
)
_NO_TRADE_STATUSES: frozenset[str] = frozenset(
    {"confirmed_no_entry", "blocked", "rejected", "canceled", "unfilled"}
)
_TOLERANCE_DEC = Decimal(str(CASH_TOLERANCE_USD))


def _decimal(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError(f"non-finite numeric value: {value!r}")
    return result


def _round2(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def _parse_metadata(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    return dict(raw)


def _txn_unique_id(txn: dict[str, Any]) -> str | None:
    for key in ("activityId", "transactionId", "id"):
        val = txn.get(key)
        if val is not None and str(val).strip():
            return f"{key}:{val}"
    return None


def _dedupe_transactions(
    transactions: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    deduped: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    duplicate_id_count = 0
    for txn in transactions:
        uid = _txn_unique_id(txn)
        if uid is not None:
            if uid in seen_ids:
                duplicate_id_count += 1
                continue
            seen_ids.add(uid)
        deduped.append(txn)
    return deduped, duplicate_id_count


def _extract_symbols(
    fly: FlySpec | None,
    trade_row: dict[str, Any] | None,
) -> tuple[str, str, str] | None:
    fly_syms = fly.symbols if fly is not None and all(fly.symbols) else None
    row_syms: tuple[str, str, str] | None = None
    if trade_row is not None:
        raw_row = (
            str(trade_row.get("lower_symbol") or ""),
            str(trade_row.get("center_symbol") or ""),
            str(trade_row.get("upper_symbol") or ""),
        )
        if all(raw_row):
            row_syms = raw_row
    if fly_syms is not None and row_syms is not None and fly_syms != row_syms:
        return None
    syms = fly_syms or row_syms
    if syms is None or len(set(syms)) != 3:
        return None
    return syms


def _count_matching_trade_txns(
    transactions: Sequence[dict[str, Any]],
    symbols: tuple[str, str, str],
) -> int:
    sym_set = set(symbols)
    matched = 0
    for txn in transactions:
        if txn.get("type") != "TRADE":
            continue
        items = txn.get("transferItems") or []
        for item in items:
            inst = item.get("instrument") or {}
            if inst.get("assetType") != "CURRENCY" and inst.get("symbol") in sym_set:
                matched += 1
                break
    return matched


def _verify_raw_transactions(
    *,
    transactions: Sequence[dict[str, Any]],
    symbols: tuple[str, str, str],
    trade_date: str,
    quantity: Decimal,
    entry_price: Decimal,
    exit_price: Decimal | None,
    is_cash_settled: bool,
) -> dict[str, Any]:
    expected = dict(zip(symbols, (quantity, -2 * quantity, quantity), strict=True))
    totals = {side: dict.fromkeys(symbols, Decimal(0)) for side in ("OPENING", "CLOSING")}
    side_cash = {"OPENING": Decimal(0), "CLOSING": Decimal(0)}
    commission_usd = Decimal(0)
    index_option_fee_usd = Decimal(0)
    opt_reg_fee_usd = Decimal(0)
    other_fee_usd = Decimal(0)
    total_fees = Decimal(0)
    net_cash = Decimal(0)
    missing_fees = False
    matched_txn_count = 0
    ignored_other_symbol_txn_count = 0
    booked_events_set: dict[str, None] = {}

    for idx, txn in enumerate(transactions):
        if txn.get("type") != "TRADE":
            continue
        items = txn.get("transferItems") or []
        legs = [i for i in items if (i.get("instrument") or {}).get("assetType") != "CURRENCY"]
        if not any((i.get("instrument") or {}).get("symbol") in expected for i in legs):
            if legs:
                ignored_other_symbol_txn_count += 1
            continue

        timestamp = dt.datetime.fromisoformat(txn["time"])
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("missing transaction timezone")
        if timestamp.astimezone(EASTERN).date().isoformat() != trade_date:
            continue
        if txn.get("status") != "VALID":
            continue
        if any((i.get("instrument") or {}).get("symbol") not in expected for i in legs):
            raise ValueError("mixed transaction")

        matched_txn_count += 1
        uid = _txn_unique_id(txn) or f"idx:{idx}"

        fee_items = [i for i in items if i.get("feeType")]
        if fee_items:
            txn_leg_cash = sum((_decimal(i["cost"]) for i in legs), Decimal(0))
            txn_fees = Decimal(0)
            for fee_item in fee_items:
                fee_amt = -_decimal(fee_item["cost"])
                if fee_amt < 0:
                    raise ValueError("negative fee amount")
                fee_type = str(fee_item.get("feeType") or "").upper()
                if fee_type == "COMMISSION":
                    commission_usd += fee_amt
                elif fee_type == "INDEX_OPTION_FEE":
                    index_option_fee_usd += fee_amt
                elif fee_type == "OPT_REG_FEE":
                    opt_reg_fee_usd += fee_amt
                else:
                    other_fee_usd += fee_amt
                txn_fees += fee_amt
            posted_net = _decimal(txn["netAmount"])
            if abs(txn_leg_cash - txn_fees - posted_net) > _TOLERANCE_DEC:
                raise ValueError("unbalanced transaction")
            total_fees += txn_fees
            net_cash += posted_net
        else:
            missing_fees = True

        for item in legs:
            side = item["positionEffect"]
            symbol = item["instrument"]["symbol"]
            amount = _decimal(item["amount"])
            sign = {"OPENING": 1, "CLOSING": -1}[side]
            if amount * sign * expected[symbol] <= 0:
                raise ValueError("contradictory leg direction")
            totals[side][symbol] += amount
            side_cash[side] += _decimal(item["cost"])
            event_key = f"posted:{side}:{symbol}:{uid}"
            if event_key in booked_events_set:
                raise ValueError(f"duplicate booked event: {event_key}")
            booked_events_set[event_key] = None

    for side, sign in (("OPENING", 1), ("CLOSING", -1)):
        if any(
            totals[side][s] * sign * expected[s] < 0
            or abs(totals[side][s]) > abs(expected[s])
            for s in symbols
        ):
            raise ValueError("excess or contradictory leg quantities")

    opening_complete = all(totals["OPENING"][s] == expected[s] for s in symbols)
    closing_complete = all(totals["CLOSING"][s] == -expected[s] for s in symbols)
    closing_empty = all(totals["CLOSING"][s] == Decimal(0) for s in symbols)

    if is_cash_settled and not closing_empty:
        raise ValueError("unexpected closing transactions on cash_settled trade")

    scale = Decimal("100") * quantity
    if opening_complete and abs(side_cash["OPENING"] + entry_price * scale) > _TOLERANCE_DEC:
        raise ValueError("opening cash does not match entry_price")

    if not is_cash_settled and closing_complete:
        if exit_price is None:
            raise ValueError("closing transactions present without exit_price")
        if abs(side_cash["CLOSING"] - exit_price * scale) > _TOLERANCE_DEC:
            raise ValueError("closing cash does not match exit_price")

    return {
        "matched_txn_count": matched_txn_count,
        "ignored_other_symbol_txn_count": ignored_other_symbol_txn_count,
        "opening_complete": opening_complete,
        "closing_complete": closing_complete,
        "closing_empty": closing_empty,
        "missing_fees": missing_fees,
        "opening_cash": side_cash["OPENING"],
        "closing_cash": side_cash["CLOSING"],
        "commission_usd": commission_usd,
        "index_option_fee_usd": index_option_fee_usd,
        "opt_reg_fee_usd": opt_reg_fee_usd,
        "other_fee_usd": other_fee_usd,
        "total_fees": total_fees,
        "net_cash": net_cash,
        "booked_events": tuple(booked_events_set.keys()),
    }


def reconcile_posted_cash(
    *,
    fly: FlySpec | None,
    trade_row: dict[str, Any] | None,
    transactions: Sequence[dict[str, Any]],
    daily_risk_state: dict[str, Any] | None = None,
    outcome_override: str | None = None,
) -> tuple[CashLedger, dict[str, Any]]:
    """Reconcile live/recorded broker transactions strictly on ``fly.symbols``."""
    daily_risk_state_pnl_usd = (
        None
        if not daily_risk_state or daily_risk_state.get("realized_pnl") is None
        else round(float(daily_risk_state["realized_pnl"]), 2)
    )

    if trade_row is None or outcome_override == "confirmed_no_entry":
        if fly is not None and all(fly.symbols):
            matched = _count_matching_trade_txns(transactions, fly.symbols)
            if matched > 0:
                ledger = CashLedger(
                    gross_pnl_usd=None,
                    fees_usd=None,
                    net_pnl_usd=None,
                    fee_status="unavailable",
                    notes=("unexpected transactions matched fly symbols when no trade occurred",),
                )
                return ledger, {
                    "db_pnl_usd": None,
                    "daily_risk_state_pnl_usd": daily_risk_state_pnl_usd,
                    "unbooked_fee_gap_usd": None,
                    "matched_txn_count": matched,
                }
        ledger = CashLedger(
            gross_pnl_usd=0.0,
            fees_usd=0.0,
            net_pnl_usd=0.0,
            fee_status="none",
        )
        return ledger, {
            "db_pnl_usd": None,
            "daily_risk_state_pnl_usd": daily_risk_state_pnl_usd,
            "unbooked_fee_gap_usd": None,
            "matched_txn_count": 0,
        }

    quantity_int = int(trade_row.get("quantity") or (fly.quantity if fly is not None else 1))
    quantity_dec = _decimal(quantity_int)
    db_pnl_usd = (
        None
        if trade_row.get("pnl") is None
        else round(float(trade_row["pnl"]) * MULTIPLIER * quantity_int, 2)
    )
    meta = _parse_metadata(trade_row.get("metadata"))
    exit_reason = outcome_override or trade_row.get("exit_reason")
    is_cash_settled = exit_reason == "cash_settled"

    deduped_txns, duplicate_id_count = _dedupe_transactions(transactions)
    posted = posted_trade_accounting(list(deduped_txns), trade_row)
    symbols = _extract_symbols(fly, trade_row)

    diagnostics: dict[str, Any] = {
        "db_pnl_usd": db_pnl_usd,
        "daily_risk_state_pnl_usd": daily_risk_state_pnl_usd,
        "unbooked_fee_gap_usd": None,
        "risk_state_fee_gap_usd": None,
        "posted_trade_accounting": posted,
        "duplicate_txn_id_count": duplicate_id_count,
    }

    if symbols is None:
        return (
            CashLedger(
                gross_pnl_usd=posted.get("gross_pnl_usd"),
                fees_usd=None,
                net_pnl_usd=None,
                fee_status="unavailable",
                notes=("missing or inconsistent butterfly symbols",),
            ),
            diagnostics,
        )

    if meta.get("paper_fill_model"):
        net_val = posted.get("net_pnl_usd")
        gap = (
            round(db_pnl_usd - net_val, 2)
            if db_pnl_usd is not None and net_val is not None
            else None
        )
        diagnostics["unbooked_fee_gap_usd"] = gap
        return (
            CashLedger(
                gross_pnl_usd=posted.get("gross_pnl_usd"),
                fees_usd=None,
                net_pnl_usd=net_val,
                fee_status="estimated",
                hypothetical=False,
                notes=("paper_fill_model embeds modeled fees in fills",),
            ),
            diagnostics,
        )

    if outcome_override in ("open", "unknown") or (
        trade_row.get("exit_price") is None and not is_cash_settled
    ):
        return (
            CashLedger(
                gross_pnl_usd=None,
                fees_usd=None,
                net_pnl_usd=None,
                fee_status="unavailable",
                notes=("trade unresolved or missing exit_price",),
            ),
            diagnostics,
        )

    trade_date = str(trade_row["trade_date"])[:10]
    entry_price_dec = _decimal(trade_row["entry_price"])
    exit_price_dec = (
        _decimal(trade_row["exit_price"]) if trade_row.get("exit_price") is not None else None
    )

    try:
        raw_check = _verify_raw_transactions(
            transactions=deduped_txns,
            symbols=symbols,
            trade_date=trade_date,
            quantity=quantity_dec,
            entry_price=entry_price_dec,
            exit_price=exit_price_dec,
            is_cash_settled=is_cash_settled,
        )
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        return (
            CashLedger(
                gross_pnl_usd=posted.get("gross_pnl_usd"),
                fees_usd=None,
                net_pnl_usd=None,
                fee_status="unavailable",
                notes=(f"raw transaction reconciliation failed: {exc}",),
            ),
            diagnostics,
        )

    diagnostics["matched_txn_count"] = raw_check["matched_txn_count"]
    diagnostics["ignored_other_symbol_txn_count"] = raw_check["ignored_other_symbol_txn_count"]

    if is_cash_settled:
        if exit_price_dec is None:
            return (
                CashLedger(
                    gross_pnl_usd=None,
                    fees_usd=None,
                    net_pnl_usd=None,
                    fee_status="unavailable",
                    notes=("cash_settled trade missing exit_price",),
                ),
                diagnostics,
            )

        provisional = bool(meta.get("settlement_provisional", False))
        if raw_check["matched_txn_count"] == 0:
            net_val = posted.get("net_pnl_usd")
            fees_val = posted.get("actual_fees_usd")
            gross_val = posted.get("gross_pnl_usd")
            if db_pnl_usd is not None and net_val is not None:
                diagnostics["unbooked_fee_gap_usd"] = round(db_pnl_usd - net_val, 2)
            if daily_risk_state_pnl_usd is not None and net_val is not None:
                diagnostics["risk_state_fee_gap_usd"] = round(
                    daily_risk_state_pnl_usd - net_val, 2
                )
            fee_status = (
                "provisional"
                if posted.get("fee_status") == "provisional"
                else ("confirmed" if posted.get("fee_status") == "confirmed" else "unavailable")
            )
            return (
                CashLedger(
                    gross_pnl_usd=gross_val,
                    fees_usd=fees_val,
                    net_pnl_usd=net_val,
                    fee_status=fee_status,
                    notes=("reconciled from trade_accounting without raw opening transactions",),
                ),
                diagnostics,
            )

        if not raw_check["opening_complete"] or raw_check["missing_fees"]:
            return (
                CashLedger(
                    gross_pnl_usd=posted.get("gross_pnl_usd"),
                    fees_usd=None,
                    net_pnl_usd=None,
                    fee_status="unavailable",
                    notes=("incomplete opening transactions or fees for cash_settled trade",),
                ),
                diagnostics,
            )

        opening_cash_dec = raw_check["opening_cash"]
        closing_cash_dec = exit_price_dec * Decimal("100") * quantity_dec
        gross_dec = opening_cash_dec + closing_cash_dec
        fees_dec = raw_check["total_fees"]
        net_dec = gross_dec - fees_dec
        residual_dec = (opening_cash_dec + closing_cash_dec - fees_dec) - net_dec
        if abs(residual_dec) > _TOLERANCE_DEC:
            return (
                CashLedger(
                    gross_pnl_usd=_round2(gross_dec),
                    fees_usd=None,
                    net_pnl_usd=None,
                    fee_status="unavailable",
                    notes=("cash_settled ledger imbalance",),
                ),
                diagnostics,
            )

        settled_events = (*raw_check["booked_events"], f"posted:CASH_SETTLED:{trade_date}")
        net_usd = _round2(net_dec)
        if db_pnl_usd is not None:
            diagnostics["unbooked_fee_gap_usd"] = round(db_pnl_usd - net_usd, 2)
        if daily_risk_state_pnl_usd is not None:
            diagnostics["risk_state_fee_gap_usd"] = round(daily_risk_state_pnl_usd - net_usd, 2)
        return (
            CashLedger(
                gross_pnl_usd=_round2(gross_dec),
                fees_usd=None if provisional else _round2(fees_dec),
                net_pnl_usd=net_usd,
                fee_status="provisional" if provisional else "confirmed",
                opening_cash_usd=_round2(opening_cash_dec),
                closing_cash_usd=_round2(closing_cash_dec),
                residual_usd=_round2(residual_dec),
                commission_usd=_round2(raw_check["commission_usd"]),
                index_option_fee_usd=_round2(raw_check["index_option_fee_usd"]),
                opt_reg_fee_usd=_round2(raw_check["opt_reg_fee_usd"]),
                booked_events=settled_events,
                hypothetical=False,
            ),
            diagnostics,
        )

    # Intraday / manual close verification
    if (
        posted.get("fee_status") != "confirmed"
        or not raw_check["opening_complete"]
        or not raw_check["closing_complete"]
        or raw_check["missing_fees"]
    ):
        return (
            CashLedger(
                gross_pnl_usd=posted.get("gross_pnl_usd"),
                fees_usd=None,
                net_pnl_usd=None,
                fee_status="unavailable",
                notes=(f"posted_trade_accounting status={posted.get('fee_status')}",),
            ),
            diagnostics,
        )

    opening_cash_dec = raw_check["opening_cash"]
    closing_cash_dec = raw_check["closing_cash"]
    gross_dec = opening_cash_dec + closing_cash_dec
    fees_dec = raw_check["total_fees"]
    net_dec = raw_check["net_cash"]
    residual_dec = (opening_cash_dec + closing_cash_dec - fees_dec) - net_dec

    if (
        abs(residual_dec) > _TOLERANCE_DEC
        or abs(gross_dec - _decimal(posted["gross_pnl_usd"])) > _TOLERANCE_DEC
        or abs(fees_dec - _decimal(posted["actual_fees_usd"])) > _TOLERANCE_DEC
        or abs(net_dec - _decimal(posted["net_pnl_usd"])) > _TOLERANCE_DEC
    ):
        return (
            CashLedger(
                gross_pnl_usd=posted.get("gross_pnl_usd"),
                fees_usd=None,
                net_pnl_usd=None,
                fee_status="unavailable",
                notes=("raw transaction reconciliation disagreed with posted_trade_accounting",),
            ),
            diagnostics,
        )

    net_usd = _round2(net_dec)
    if db_pnl_usd is not None:
        diagnostics["unbooked_fee_gap_usd"] = round(db_pnl_usd - net_usd, 2)
    if daily_risk_state_pnl_usd is not None:
        diagnostics["risk_state_fee_gap_usd"] = round(daily_risk_state_pnl_usd - net_usd, 2)

    return (
        CashLedger(
            gross_pnl_usd=_round2(gross_dec),
            fees_usd=_round2(fees_dec),
            net_pnl_usd=net_usd,
            fee_status="confirmed",
            opening_cash_usd=_round2(opening_cash_dec),
            closing_cash_usd=_round2(closing_cash_dec),
            residual_usd=_round2(residual_dec),
            commission_usd=_round2(raw_check["commission_usd"]),
            index_option_fee_usd=_round2(raw_check["index_option_fee_usd"]),
            opt_reg_fee_usd=_round2(raw_check["opt_reg_fee_usd"]),
            booked_events=raw_check["booked_events"],
            hypothetical=False,
        ),
        diagnostics,
    )


def book_simulated_cash(
    *,
    fly: FlySpec,
    entry_fill_price: float | None,
    exit_fill_price: float | None,
    exit_reason: str | None,
    outcome_status: OutcomeStatus,
    filled_qty: int,
    commission_per_contract: float | None,
    hypothetical: bool = True,
    prior_booked_keys: set[str] | None = None,
    exit_tranches: Sequence[dict[str, Any]] | None = None,
) -> CashLedger:
    """Book simulated trade cash with strict unresolved and single-booking guards."""
    if outcome_status == "confirmed_no_entry":
        return CashLedger(
            gross_pnl_usd=0.0,
            fees_usd=0.0,
            net_pnl_usd=0.0,
            fee_status="none",
            hypothetical=hypothetical,
        )

    has_complete_tranches = bool(exit_tranches) and (
        sum(int(t["qty"]) for t in exit_tranches or ()) == filled_qty
    )
    if (
        outcome_status in _UNRESOLVED_OR_NO_FILL_STATUSES
        or entry_fill_price is None
        or (exit_fill_price is None and not has_complete_tranches)
    ):
        fee_status = "none" if outcome_status in _NO_TRADE_STATUSES else "unavailable"
        return CashLedger(
            gross_pnl_usd=None,
            fees_usd=None,
            net_pnl_usd=None,
            fee_status=fee_status,
            hypothetical=hypothetical,
            notes=(f"cash not booked for outcome_status={outcome_status}",),
        )

    if filled_qty <= 0:
        raise ValueError(f"filled_qty must be positive when booking cash, got {filled_qty}")

    entry_key = f"sim:entry:{fly.expiration.isoformat()}:{fly.direction}:{fly.strikes_label}"
    if has_complete_tranches and exit_tranches is not None and len(exit_tranches) > 1:
        exit_keys = [
            (
                f"sim:{'cash_settled' if t.get('reason') == 'cash_settled' else f'exit_{idx}'}:"
                f"{fly.expiration.isoformat()}:{fly.direction}:{fly.strikes_label}"
            )
            for idx, t in enumerate(exit_tranches, start=1)
        ]
    else:
        exit_kind = "cash_settled" if exit_reason == "cash_settled" else "exit"
        exit_keys = [
            f"sim:{exit_kind}:{fly.expiration.isoformat()}:{fly.direction}:{fly.strikes_label}"
        ]

    all_keys = (entry_key, *exit_keys)
    if prior_booked_keys is not None:
        if any(k in prior_booked_keys for k in all_keys):
            raise ValueError(f"double booking detected for {all_keys}")
        prior_booked_keys.update(all_keys)

    opening_cash_usd = round(-entry_fill_price * MULTIPLIER * filled_qty, 2)
    if has_complete_tranches and exit_tranches is not None:
        closing_cash_usd = round(
            sum(float(t["price"]) * MULTIPLIER * int(t["qty"]) for t in exit_tranches),
            2,
        )
        gross = round(closing_cash_usd + opening_cash_usd, 2)
        intraday_qty = sum(
            int(t["qty"]) for t in exit_tranches if t.get("reason") != "cash_settled"
        )
        total_sides_qty = filled_qty + intraday_qty
    else:
        assert exit_fill_price is not None
        closing_cash_usd = round(exit_fill_price * MULTIPLIER * filled_qty, 2)
        gross = round((exit_fill_price - entry_fill_price) * MULTIPLIER * filled_qty, 2)
        sides = 1 if exit_reason == "cash_settled" else 2
        total_sides_qty = sides * filled_qty

    if commission_per_contract is None:
        return CashLedger(
            gross_pnl_usd=gross,
            fees_usd=None,
            net_pnl_usd=None,
            fee_status="unknown",
            opening_cash_usd=opening_cash_usd,
            closing_cash_usd=closing_cash_usd,
            booked_events=all_keys,
            hypothetical=hypothetical,
        )

    fees = round(CONTRACTS_PER_SIDE * commission_per_contract * total_sides_qty, 2)
    net = round(gross - fees, 2)
    return CashLedger(
        gross_pnl_usd=gross,
        fees_usd=fees,
        net_pnl_usd=net,
        fee_status="estimated",
        opening_cash_usd=opening_cash_usd,
        closing_cash_usd=closing_cash_usd,
        residual_usd=0.0,
        booked_events=all_keys,
        hypothetical=hypothetical,
    )
