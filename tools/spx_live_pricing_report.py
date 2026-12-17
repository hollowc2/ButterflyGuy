"""SPX live order-pricing report: every mid-walk entry and exit against its stop rules.

Run inside the paper SPX container after close-out; it only reads the live DB:

    docker exec -i butterfly_spx_app python - < tools/spx_live_pricing_report.py

Prints one line per live entry and exit, the running stop-rule verdicts, then one JSON line.
It never changes anything: a REVERT verdict is for the owner, who sets ENTRY_PRICING=ask or
EXIT_PRICING=bid_ladder in the next session.env. Rules: docs/research/entry-mid-walk-plan.md.
"""
import asyncio
import datetime as dt
import json
import math
import statistics
from collections import defaultdict
from decimal import Decimal

from butterfly_guy.core.config import ExecutionSettings, load_config
from butterfly_guy.core.entry_pricing import capped_entry_limit
from butterfly_guy.core.time_utils import EASTERN, market_close_time
from butterfly_guy.scripts.spx_live_db import connect_read_only

# Both sessions ran EXECUTION__EXIT_PRICING=mid_walk before exit steps recorded their rule.
MID_WALK_EXITS_FROM = dt.date(2026, 12, 2)
EXIT_LATE_SECONDS = 60      # still unfilled when the bid ladder's natural step is due
ENTRY_MEAN_AFTER = 5        # mean saving below zero after this many walk entries: revert
REVIEW_AFTER = 10           # walk entries or exits before the owner re-decides / refits
WIDE_SPREAD = 0.60         # wide-spread bucket from the exit ladder research plan
# OrderManager never sends a live-test entry above this, whatever the width cap says.
LIVE_MAX_DEBIT = ExecutionSettings.model_fields["live_test_max_debit"].default


def _record(value) -> dict | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _timestamp(value) -> dt.datetime | None:
    try:
        parsed = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.utcoffset() is not None else None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        converted = float(value)
    except (OverflowError, ValueError):
        return None
    return converted if math.isfinite(converted) else None


def _walk_attempt0(attempts) -> dict | None:
    if not isinstance(attempts, list) or any(not isinstance(a, dict) for a in attempts):
        raise ValueError("malformed entry attempts")
    rules = [a.get("entry_pricing") for a in attempts]
    if any(rule not in (None, "ask", "mid_walk") for rule in rules):
        raise ValueError("invalid entry pricing rule")
    for index, attempt in enumerate(attempts):
        ask = _number(attempt.get("ask"))
        if type(attempt.get("step")) is not int or attempt["step"] != index or (
            ask is None or ask < 0
        ):
            raise ValueError("incomplete or invalid entry attempt")
    if "mid_walk" not in rules:
        return None
    if any(rule != "mid_walk" for rule in rules):
        raise ValueError("inconsistent entry pricing rules")
    for attempt in attempts:
        cap = _number(attempt.get("max_entry_price"))
        if cap is None or cap <= 0:
            raise ValueError("incomplete or invalid entry attempt cap")
    return attempts[0]


def _live_cap(attempt0: dict) -> float:
    """The highest debit the live bot could send: the width cap or the live-test ceiling."""
    return min(float(attempt0["max_entry_price"]), LIVE_MAX_DEBIT)


def ask_rule_limit(attempt0: dict) -> float:
    """The original rule's first limit for the same quote: the ask, under the live cap."""
    return capped_entry_limit(float(attempt0["ask"]), _live_cap(attempt0), "SPX")


def entry_row(trade) -> dict | None:
    """A walk entry: what it paid against the ask the original rule would have bid."""
    identity = {"trade_id": trade["id"], "date": str(trade["trade_date"])}
    try:
        meta = _record(trade["metadata"])
        if meta is None and trade["metadata"] is not None:
            raise ValueError("malformed entry metadata")
        attempts = (meta or {}).get("entry_attempts", [])
        a0 = _walk_attempt0(attempts)
        if a0 is None:
            return None
        fill = _number(trade["entry_price"])
        if fill is None or fill < 0:
            raise ValueError("invalid entry fill price")
        first = ask_rule_limit(a0)
        saving = _number((first - fill) * 100)
        if saving is None:
            raise ValueError("invalid entry saving")
    except ValueError as exc:
        return {**identity, "evidence_issues": [str(exc)]}
    return {
        **identity,
        "mark": a0.get("mark"), "ask": a0.get("ask"), "ask_rule_limit": first,
        "fill": fill, "filled_step": len(attempts) - 1,
        "saving_usd": round(saving, 2),
    }


def missed_entry(event_data) -> dict | None:
    """Apply the stop rule's proxy for a miss using the recorded step-0 ask and cap."""
    try:
        data = _record(event_data)
        if data is None or (
            "entry_attempts" not in data and data.get("direction") not in ("CALL", "PUT")
        ):
            raise ValueError("malformed entry_exhausted data")
        attempts = data.get("entry_attempts", [])
        a0 = _walk_attempt0(attempts)
        if a0 is None or float(a0["ask"]) > _live_cap(a0):
            return None
    except ValueError as exc:
        return {"evidence_issues": [str(exc)]}
    return {
        "ask": a0["ask"], "cap": _live_cap(a0),
        "mark": a0.get("mark"), "steps": len(attempts),
    }


def _cash_resolution(trade, meta, resolution, issues):
    """Expiration time is the resolution; transaction posting can occur overnight."""
    close = dt.datetime.combine(
        trade["trade_date"], market_close_time(trade["trade_date"]), tzinfo=EASTERN,
    )
    if resolution != close or (
        "settlement_spot_time" in meta and _timestamp(meta["settlement_spot_time"]) != close
    ):
        issues.append("cash settlement time disagrees with the session close")
        return None
    source = meta.get("settlement_source")
    if source is not None and source not in (
        "schwab_expiration_transactions", "provisional_final_1m_close",
        "operator_spx_close_all_legs_otm",
    ):
        issues.append("unrecognized cash settlement source")
        return None
    evidence = meta.get("broker_cash_settlement_evidence")
    if evidence is not None:
        status = evidence.get("status") if isinstance(evidence, dict) else None
        if status == "PROVISIONAL":
            bar_time = _timestamp(evidence.get("spot_time"))
            if bar_time is None or not close - dt.timedelta(minutes=1) <= bar_time <= close:
                issues.append("provisional settlement lacks the final session bar")
                return None
        elif status != "SETTLED":
            issues.append("invalid broker settlement evidence")
            return None
    return resolution


def exit_row(trade, events=(), intents=()) -> dict | None:
    """Assess a pilot exit using the initial decision and its final broker outcome."""
    meta = _record(trade["metadata"])
    issues = []
    if meta is None and trade["metadata"] is not None:
        issues.append("malformed trade metadata")
    meta = meta or {}
    raw_steps = meta.get("exit_ladder_steps")
    if isinstance(raw_steps, list):
        steps = [step for step in raw_steps if isinstance(step, dict)]
        malformed_ladder = len(steps) != len(raw_steps)
    else:
        steps = []
        malformed_ladder = raw_steps is not None
    if malformed_ladder:
        issues.append("malformed exit ladder")
    invalid_step = any(
        type(step.get("filled")) is not bool
        or type(step.get("step")) is not int or step["step"] < 0
        for step in steps
    )
    if invalid_step:
        issues.append("malformed exit ladder step or fill flag")
    pending_record = meta.get("pending_exit")
    suppressed_record = meta.get("suppressed_exit_signal")
    pending = pending_record if isinstance(pending_record, dict) else {}
    suppressed = suppressed_record if isinstance(suppressed_record, dict) else {}
    reason = trade["exit_reason"]
    rule_values = [step.get("rule") for step in steps] + [pending.get("pricing_rule")]
    rules = {rule for rule in rule_values if isinstance(rule, str) and rule}
    invalid_rule = any(rule is not None and not isinstance(rule, str) for rule in rule_values)
    if invalid_rule:
        issues.append("malformed exit pricing rule")
    if not invalid_rule and not malformed_ladder and (
        rules in ({"bid_ladder"}, {"mid_capped_ladder"}) or (
            not rules and trade["trade_date"] < MID_WALK_EXITS_FROM
        )
    ):
        return None
    if len(rules) > 1 or (rules and rules != {"mid_walk"}):
        issues.append("inconsistent exit pricing rule")
    event_data = []
    for event in events:
        data = _record(event["data"])
        if data is None:
            issues.append("malformed exit decision event")
        event_data.append((event, data or {}))
    bot_events = [(event, data) for event, data in event_data
                  if event["event_type"] != "manual_exit_signal_suppressed"]
    bot_signal = bool(pending_record is not None or raw_steps or intents or bot_events)
    suppressed_signal = suppressed_record is not None or bool(events and not bot_events)
    if not (bot_signal or suppressed_signal or issues) and reason in {"cash_settled", "manual_close"}:
        return None

    # A legacy decision event or intent creation happened after the decision. It
    # can bound the latency from below, but cannot supply an exact signal time.
    signals = []
    if not pending.get("original_signal_time_unknown"):
        signals.append(_timestamp(pending.get("signal_time")))
    bounds = [_timestamp(intent.get("created_at")) for intent in intents]
    for event, data in bot_events:
        if not data.get("original_signal_time_unknown"):
            signals.append(_timestamp(data.get("signal_time")))
        bounds.append(_timestamp(event["ts"]))
    known_signals = {t for t in signals if t is not None}
    signal = min(known_signals, default=None)
    if len(known_signals) > 1:
        issues.append("multiple recorded signal times")
    earlier_bound = min((t for t in bounds if t is not None), default=None)
    if signal is None and bot_signal:
        issues.append("missing or invalid original signal timestamp")
    elif earlier_bound is not None and earlier_bound < signal:
        issues.append("execution evidence predates recorded signal")
    if not bot_signal and suppressed_signal:
        issues.append("no bot execution after operator handoff")
        suppressed_times = [
            _timestamp(record.get("signal_time"))
            for record in (suppressed, *(data for _, data in event_data))
        ]
        signal = min((t for t in suppressed_times if t is not None), default=None)
        if signal is None:
            issues.append("missing or invalid suppressed signal timestamp")
    elif not bot_signal:
        issues.append("no recorded exit signal or execution evidence")

    fill_price = _number(trade["exit_price"])
    if trade["exit_price"] is not None and (fill_price is None or fill_price < 0):
        issues.append("invalid exit price")
        fill_price = None
    resolution = _timestamp(trade["exit_time"])
    failed = any(event["event_type"] == "exit_order_failed" for event, _ in bot_events)
    if not reason and fill_price is None and resolution is None:
        outcome = "failed" if failed else "outstanding"
        issues.append("no confirmed broker resolution")
    elif reason == "cash_settled":
        outcome = "cash_settled"
        issues.append("exit resolved by expiration")
    elif reason == "manual_close":
        outcome = "operator_completed"
        issues.append("exit completed by operator")
    elif reason == "broker_reconciled_exit" or meta.get("broker_reconciled_exit_intent_id"):
        outcome = "recovered"
    else:
        outcome = "filled"
    fill_record = meta.get("broker_fill_evidence")
    fill_evidence = fill_record if isinstance(fill_record, dict) else {}
    if fill_record is not None and not isinstance(fill_record, dict):
        issues.append("malformed broker fill evidence")
        if outcome != "cash_settled":
            resolution = None
    if outcome == "cash_settled":
        resolution = _cash_resolution(trade, meta, resolution, issues)
        # The entry's NET_DEBIT evidence remains in the merged settlement row.
        if fill_evidence.get("order_type") == "NET_CREDIT":
            issues.append("cash settlement contradicts closing-order evidence")
            resolution = None
    else:
        executions = fill_evidence.get("executions")
        if fill_record is not None and (
            not isinstance(executions, list) or not executions
            or any(not isinstance(leg, dict) for leg in executions)
        ):
            issues.append("malformed broker execution evidence")
            resolution = None
        elif executions:
            execution_times = [_timestamp(leg.get("time")) for leg in executions]
            if None in execution_times or max(execution_times) != resolution:
                issues.append("recorded fill time disagrees with broker executions")
                resolution = None
            requested = _number(fill_evidence.get("requested_quantity"))
            filled = _number(fill_evidence.get("filled_quantity"))
            remaining = _number(fill_evidence.get("remaining_quantity"))
            quantities = [_number(leg.get("quantity")) for leg in executions]
            if (
                requested is None or requested <= 0 or filled != requested or remaining != 0
                or any(q is None or q <= 0 for q in quantities)
                or sum(quantities) != 4 * requested
            ):
                issues.append("inconsistent broker execution quantities")
                resolution = None
        if fill_record is not None and fill_evidence.get("status") != "FILLED":
            issues.append("broker execution status does not confirm a fill")
            resolution = None
        if fill_evidence.get("order_type") == "NET_DEBIT":
            issues.append("recorded exit has opening-order evidence")
            resolution = None
    if outcome not in {"failed", "outstanding"} and (resolution is None or fill_price is None):
        issues.append("missing or invalid fill time or price")
    statuses = [intent.get("status") for intent in intents]
    if any(status not in ("CANCELED", "EXPIRED", "REJECTED", "FILLED") for status in statuses):
        issues.append("unresolved broker intent")
    inconsistent_intents = (
        bool(intents) and outcome in {"filled", "recovered"} and statuses.count("FILLED") != 1
    )
    if inconsistent_intents:
        issues.append("recorded exit contradicts broker intent outcomes")

    filled_steps = [index for index, step in enumerate(steps) if step.get("filled") is True]
    completed = (
        outcome in {"filled", "recovered"}
        and bool(steps) and filled_steps == [len(steps) - 1]
        and not (malformed_ladder or invalid_step or inconsistent_intents)
        and fill_price is not None and resolution is not None
    )
    if not completed and outcome in {"filled", "recovered"}:
        issues.append("missing or inconsistent completed ladder evidence")

    seconds = (resolution - signal).total_seconds() if resolution and signal else None
    if seconds is not None and seconds < 0:
        issues.append("resolution precedes signal")
        seconds = None
    # A legacy earlier attempt can establish a late exit even when exact latency
    # is unavailable. The display rounds; the stop rule uses full precision.
    lower_bound = (resolution - earlier_bound).total_seconds() if resolution and earlier_bound else None
    late = (
        bot_signal and (rules == {"mid_walk"} or (not rules and not invalid_rule))
        and fill_price is not None and "resolution precedes signal" not in issues
        and any(t is not None and t > EXIT_LATE_SECONDS for t in (seconds, lower_bound))
    )
    if signal is not None and earlier_bound is not None and earlier_bound < signal:
        seconds = None  # The newer timestamp would understate the true latency.
    exit_price = fill_price
    first = steps[0] if steps else {}
    quote_prices = [_number(first.get(k)) for k in ("bid", "mark", "ask")]
    if any(first.get(k) is not None and price is None
           for k, price in zip(("bid", "mark", "ask"), quote_prices)):
        issues.append("malformed exit ladder quote")
    bid, mark, ask = (round(price, 2) if price is not None else None for price in quote_prices)
    spread_width = None if ask is None or bid is None else round(ask - bid, 2)
    return {
        "trade_id": trade["id"], "date": str(trade["trade_date"]),
        "reason": reason or pending.get("reason"), "outcome": outcome,
        "evidence_issues": issues, "completed_ladder": completed,
        "filled_step": steps[-1]["step"] if completed else None,
        "signal_to_fill_s": round(seconds, 1) if seconds is not None and outcome != "cash_settled"
        else None,
        "signal_to_resolution_s": seconds,
        "signal_to_resolution_lower_bound_s": lower_bound if lower_bound is not None
        and lower_bound >= 0 else None,
        "first_attempt_filled": completed and len(steps) == 1 and not failed and len(intents) <= 1,
        "fill": exit_price, "bid": bid, "mark": mark, "first_spread_width": spread_width,
        "urgency": pending.get("urgency") or (bot_events[0][1].get("urgency")
                                              if bot_events else trade.get("exit_urgency")),
        "vs_bid_usd": None if bid is None or exit_price is None else round((exit_price - bid) * 100, 2),
        "late": late,
    }


def exit_spread_summary(exits: list[dict]) -> dict:
    buckets = {}
    for row in exits:
        if not row["completed_ladder"]:
            continue
        width = row["first_spread_width"]
        spread = "unknown" if width is None else "wide" if width > WIDE_SPREAD else "narrow"
        urgency = row["urgency"] or "unknown"
        buckets.setdefault(f"{urgency}/{spread}", []).append(row)
    return {
        bucket: {
            "completed_exits": len(rows),
            "first_attempt_fills": sum(row["first_attempt_filled"] for row in rows),
            "worst_signal_to_fill_s": max(
                (row["signal_to_fill_s"] for row in rows if row["signal_to_fill_s"] is not None),
                default=None,
            ),
            "worst_fill_vs_first_bid_usd": min(
                (row["vs_bid_usd"] for row in rows if row["vs_bid_usd"] is not None),
                default=None,
            ),
        }
        for bucket, rows in buckets.items()
    }


def verdicts(entries: list[dict], missed: list[dict], exits: list[dict]) -> dict:
    incomplete = any(row.get("evidence_issues") for row in (*entries, *missed))
    entries = [row for row in entries if not row.get("evidence_issues")]
    entry = "CONTINUE"
    if any(not row.get("evidence_issues") for row in missed):
        entry = "REVERT: a walk missed with its initial ask within the recorded cap"
    elif len(entries) >= ENTRY_MEAN_AFTER and statistics.fmean(
        e["saving_usd"] for e in entries
    ) < 0:
        entry = f"REVERT: mean saving below $0 after {len(entries)} walk entries"
    elif incomplete:
        entry = "REVIEW: incomplete or inconclusive entry execution evidence"
    elif len(entries) >= REVIEW_AFTER:
        entry = f"REVIEW: {len(entries)} walk entries, owner re-decides the default"
    completed = sum(x.get("completed_ladder", True) for x in exits)
    exit_ = "CONTINUE" if exits else "NO_APPLICABLE_EXITS"
    if any(x["late"] for x in exits):
        exit_ = f"REVERT: an exit was still unfilled at +{EXIT_LATE_SECONDS} s"
    elif any(x.get("evidence_issues") for x in exits):
        exit_ = "REVIEW: incomplete or inconclusive exit execution evidence"
    elif completed >= REVIEW_AFTER:
        exit_ = f"REFIT: {completed} mid-walk exits, refit p and re-run Step 1"
    return {
        "entry": entry,
        "exit": exit_,
        # Plan §5's second exit rule (2 of the first 5 later than the bid ladder under
        # FM-touch) needs the post-exit quote path; it is checked by hand from the evidence.
        "exit_fm_touch_check": "by hand" if completed <= 5 else "n/a",
    }


async def main() -> None:
    conn = await connect_read_only(
        load_config("configs/config.yaml").database, "butterfly_guy_spx_live"
    )
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            trades = await conn.fetch(
                "SELECT id, trade_date, entry_price, exit_price, exit_time, exit_reason,"
                " metadata FROM butterfly_trades WHERE underlying = 'SPX' ORDER BY id"
            )
            events = await conn.fetch(
                "SELECT ts, data FROM decision_log WHERE underlying = 'SPX'"
                " AND event_type = 'entry_exhausted' ORDER BY ts"
            )
            exit_events = await conn.fetch("""
                SELECT data->>'trade_id' AS trade_id, ts, event_type, data
                FROM decision_log
                WHERE underlying = 'SPX' AND event_type IN
                    ('exit_signal_fired', 'exit_order_failed', 'manual_exit_signal_suppressed')
                ORDER BY ts, id
            """)
            exit_intents = await conn.fetch("""
                SELECT trade_id, created_at, status FROM broker_order_intents
                WHERE underlying = 'SPX' AND side = 'EXIT'
            """)
    finally:
        await conn.close()
    entries = [r for r in map(entry_row, trades) if r]
    events_by_trade = defaultdict(list)
    intents_by_trade = defaultdict(list)
    for event in exit_events:
        events_by_trade[str(event["trade_id"])].append(event)
    for intent in exit_intents:
        intents_by_trade[str(intent["trade_id"])].append(intent)
    exits = []
    dates_with_exits = set()
    for trade in trades:
        trade_id = str(trade["id"])
        row = exit_row(trade, events_by_trade[trade_id], intents_by_trade[trade_id])
        if row:
            exits.append(row)
            dates_with_exits.add(trade["trade_date"])
    no_applicable_exit_dates = sorted(
        str(day) for day in {trade["trade_date"] for trade in trades} - dates_with_exits
    )
    missed = []
    for ev in events:
        row = missed_entry(ev["data"])
        if row:
            missed.append({"ts": ev["ts"].isoformat(), **row})
    v = verdicts(entries, missed, exits)
    entry_issues = [row for row in (*entries, *missed) if row.get("evidence_issues")]
    entries = [row for row in entries if not row.get("evidence_issues")]
    missed = [row for row in missed if not row.get("evidence_issues")]
    for row in entry_issues:
        print(f"entry evidence {row.get('trade_id', row.get('ts'))}: "
              + ", ".join(row["evidence_issues"]))
    for e in entries:
        print(f"entry {e['trade_id']} {e['date']}: mark {e['mark']} ask {e['ask']} -> paid "
              f"{e['fill']:.2f} at step {e['filled_step']}, saved ${e['saving_usd']:.2f} "
              f"vs bidding {e['ask_rule_limit']:.2f}")
    for m in missed:
        print(f"MISSED entry {m['ts']}: ask {m['ask']} within cap {m['cap']}, walk of {m['steps']} "
              "steps never filled")
    for x in exits:
        details = ", ".join(x["evidence_issues"])
        credit = "" if x["fill"] is None else f", credit {x['fill']:.2f}"
        elapsed = x["signal_to_resolution_s"]
        if elapsed is None and x["signal_to_resolution_lower_bound_s"] is not None:
            timing = f"at least {x['signal_to_resolution_lower_bound_s']:.1f} s after signal"
        else:
            timing = "elapsed time unavailable" if elapsed is None else f"{elapsed:.1f} s after signal"
        print(f"exit {x['trade_id']} {x['date']} ({x['reason']}): {x['outcome']}{credit}, "
              f"{timing}, step {x['filled_step']}, bid {x['bid']} mark {x['mark']}, "
              f"{x['vs_bid_usd']} USD vs the bid"
              + ("  LATE" if x["late"] else "") + (f"  [{details}]" if details else ""))
    if no_applicable_exit_dates:
        print(f"No applicable exit signals on {', '.join(no_applicable_exit_dates)}")
    n = len(entries)
    mean = round(statistics.fmean(e["saving_usd"] for e in entries), 2) if entries else None
    print(f"entries: {n} walk, mean saving {mean} USD -> {v['entry']}")
    print(f"exits: {len(exits)} mid walk -> {v['exit']} (FM-touch check: "
          f"{v['exit_fm_touch_check']})")
    spreads = exit_spread_summary(exits)
    print(f"completed exits by urgency and spread (wide > {WIDE_SPREAD:.2f}): {spreads}")
    print(json.dumps({"entries": entries, "missed": missed, "exits": exits,
                      "entry_evidence_issues": entry_issues, "exit_spread_summary": spreads,
                      "no_applicable_exit_dates": no_applicable_exit_dates,
                      "mean_entry_saving_usd": mean, "verdicts": v}, default=str))


if __name__ == "__main__":
    asyncio.run(main())
