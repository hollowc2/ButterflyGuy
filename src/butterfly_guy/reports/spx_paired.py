"""Same-day paired comparison of the paper and live SPX bots (read-only).

Each bot has its own database (docs/operations/concurrent-paper-live-spx-design.md §12).
Entry marks come from the filled attempt's chain, falling back to the matching per_width_bests
entry on older trades. Exit marks come from exit_mark_at_signal. P&L is before fees on both
sides. Live's is its fill (or settlement)
prices: a live cash settlement stores Schwab's net P&L, fees included, so the fees in its DB
P&L are shown separately and never counted as fill cost. A paper fill books the fee model
(4 legs x paper_commission_per_contract per side, no exit side when cash-settled) into its
price, so the report backs it out of paper's fills and P&L.

The two bots often pick different flies from near-tied candidates, so live minus paper P&L
mixes selection, path and fills. The live fill check compares live's own fly with its
before-submit marks. This benchmark includes movement while the order works; it is
not isolated slippage. Posted fees/net cash are additional reporting-only fields.

Order-time marks are the fly quote seen just before each order: the FILLED intent's
before_submit observation for live, the execution diagnostics for paper. On a wide fly they
can sit well away from the selection mark (paper's 2026-11-18 entry: 3.45 at selection, 3.63
at the order), so that gap is reported as drift and never counted as fill cost.

Each bot reads its own market data, so the report also shows when each read its entry inputs
(chain, spot, VIX) and how often its monitor polled: two bots on the same day can pick different
flies or exit at different times because they read the market seconds apart, not because of
fills (docs/operations/schwab-429-concurrent-spx.md §2.7).
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from typing import Any

from butterfly_guy.core.time_utils import EASTERN, PACIFIC
from butterfly_guy.reports.trade_accounting import (
    fill_costs_usd,
    paper_execution_mark,
    trade_accounting,
)

# Entry decisions worth showing when a bot did not trade.
NO_TRADE_EVENTS = (
    "entry_blocked",
    "entry_exhausted",
    "gap_regime_skip",
    "bias_filter_no_signal",
)

TRADES_SQL = """
SELECT * FROM butterfly_trades
WHERE underlying = 'SPX' AND trade_date = $1
ORDER BY entry_time
"""
BLOCKS_SQL = """
SELECT ts, event_type, data FROM decision_log
WHERE underlying = 'SPX' AND event_type = ANY($1::text[]) AND ts >= $2 AND ts < $3
ORDER BY ts DESC
LIMIT 3
"""
POLLS_SQL = """
SELECT count(*) AS polls,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY gap) AS median_gap_s
FROM (
    SELECT extract(epoch FROM ts - lag(ts) OVER (ORDER BY ts)) AS gap
    FROM (SELECT DISTINCT ts FROM monitoring_leg_quotes WHERE trade_id = $1) p
) g
"""
INTENT_MARKS_SQL = """
SELECT side, candidate_snapshot->'execution_observations' AS observations, raw_broker_payload
FROM broker_order_intents
WHERE trade_id = $1 AND status = 'FILLED'
ORDER BY id
"""
SESSION_INTENTS_SQL = """
SELECT id, side, trade_id, status, broker_order_id, limit_price, quantity,
       candidate_snapshot, raw_broker_payload
FROM broker_order_intents
WHERE underlying = 'SPX' AND trade_date = $1
ORDER BY id
"""
# Entry inputs read this far apart are flagged: the market can move a strike in a few seconds.
ENTRY_INPUT_GAP_FLAG_SECONDS = 2.0


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("metadata") or {}
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


def _num(value: Any) -> float | None:
    return None if value is None else round(float(value), 4)


def _pt(ts: dt.datetime | None) -> str | None:
    return None if ts is None else ts.astimezone(PACIFIC).strftime("%H:%M:%S")


def _diff(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else round(a - b, 4)


def intent_order_marks(rows: list[dict[str, Any]]) -> dict[str, float | None]:
    """Each side's before_submit fly mark from its last FILLED intent."""
    marks: dict[str, float | None] = {}
    for row in rows:
        observations = row.get("observations") or []
        if isinstance(observations, str):
            observations = json.loads(observations)
        before = next((o for o in observations if o.get("phase") == "before_submit"), {})
        spread = (before.get("quote") or {}).get("spread") or {}
        marks[row["side"]] = _num(spread.get("mark"))
    return marks


def _iso(value: Any) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if isinstance(value, str) else value


def _json_object(value: Any) -> dict[str, Any]:
    return (json.loads(value) if isinstance(value, str) else value) or {}


def _seconds(start: dt.datetime | None, end: dt.datetime | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds(), 4)


def _attempt_report(row: dict[str, Any]) -> dict[str, Any]:
    candidate = _json_object(row["candidate_snapshot"])
    payload = _json_object(row["raw_broker_payload"])
    observations = {
        observation["phase"]: observation
        for observation in (candidate.get("execution_observations") or [])
    }
    submit_quote = (observations.get("before_submit", {}).get("quote") or {}).get("spread") or {}
    cancel = observations.get("cancel_requested", {})
    entered, closed = payload.get("enteredTime"), payload.get("closeTime")
    return {
        "intent_id": row["id"],
        "trade_id": row["trade_id"],
        "side": row["side"],
        "status": row["status"],
        "broker_status": payload.get("status"),
        "broker_order_id": row["broker_order_id"],
        "quantity": row["quantity"],
        "filled_quantity": _num(payload.get("filledQuantity")),
        "limit": _num(row["limit_price"]),
        "direction": candidate.get("direction"),
        "strikes": [candidate.get(f"{leg}_strike") for leg in ("lower", "center", "upper")],
        "exit_reason": candidate.get("exit_reason"),
        "broker_entered_at": entered,
        "broker_closed_at": closed,
        "broker_working_s": _seconds(_iso(entered), _iso(closed)),
        "submit_mark": _num(submit_quote.get("mark")),
        "submit_spread_width": _diff(submit_quote.get("ask"), submit_quote.get("bid")),
        "cancel_requested_at": cancel.get("event_at"),
        "cancel_quote_observed_at": cancel.get("observed_at"),
        "cancel_quote": cancel.get("quote"),
        "fill_detected_quote": (
            observations.get("post_cancel_fill_detected") or observations.get("fill_detected") or {}
        ).get("quote"),
    }


def _execution_summary(attempts: list[dict], live: list[dict]) -> dict[str, Any]:
    entry = [row for row in attempts if row["side"] == "ENTRY" and row["broker_entered_at"]]
    filled_entry = [row for row in attempts if row["side"] == "ENTRY" and row["status"] == "FILLED"]
    # Canceled entries have no trade_id. Report the session-wide interval only
    # when a single entry filled, even if several walks preceded it.
    entry_seconds = None
    if len(filled_entry) == 1 and filled_entry[0]["broker_entered_at"]:
        first = min(_iso(row["broker_entered_at"]) for row in entry)
        entry_seconds = _seconds(first, _iso(filled_entry[0]["broker_closed_at"]))
    exits = []
    for trade in live:
        orders = [
            row for row in attempts
            if row["side"] == "EXIT" and row["trade_id"] == trade["trade_id"]
        ]
        if not orders:
            continue
        first_submitted = next((row for row in orders if row["broker_entered_at"]), None)
        exits.append({
            "trade_id": trade["trade_id"],
            "reason": trade["exit_reason"] or orders[0]["exit_reason"],
            "urgency": trade["exit_urgency"],
            "attempts": len(orders),
            "first_attempt_filled": orders[0]["status"] == "FILLED",
            "first_submit_spread_width": (
                first_submitted["submit_spread_width"] if first_submitted else None
            ),
            "signal_to_fill_s": trade["exit_signal_to_fill_s"],
            "fill_cost_usd": trade["exit_fill_cost_usd"],
        })
    return {
        "status_counts": dict(Counter(row["status"] for row in attempts)),
        "first_entry_submit_to_fill_s": entry_seconds,
        "exits": exits,
    }


def intent_execution_details(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Submission, broker fill and later detection are distinct observations."""
    details = {}
    for row in rows:
        observations = row.get("observations") or []
        if isinstance(observations, str):
            observations = json.loads(observations)
        payload = row.get("raw_broker_payload") or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        before = next((o for o in observations if o.get("phase") == "before_submit"), {})
        detected = next(
            (o for o in observations if o.get("phase") in {
                "fill_detected", "post_cancel_fill_detected",
            }),
            {},
        )
        quote = before.get("quote") or {}
        received = _iso(quote.get("received_at"))
        quote_times = [dt.datetime.fromtimestamp(leg["quote_time_ms"] / 1000, dt.timezone.utc)
                       for leg in quote.get("legs", []) if leg.get("quote_time_ms")]
        entered, filled = _iso(payload.get("enteredTime")), _iso(payload.get("closeTime"))
        details[row["side"]] = {
            "before_submit_at": before.get("observed_at"),
            "quote_requested_at": quote.get("requested_at"),
            "quote_received_at": quote.get("received_at"),
            "oldest_leg_quote_age_at_receive_s": round(
                (received - min(quote_times)).total_seconds(), 4
            ) if received and quote_times else None,
            "broker_entered_at": payload.get("enteredTime"),
            "broker_filled_at": payload.get("closeTime"),
            "broker_working_s": round((filled - entered).total_seconds(), 4)
            if filled and entered else None,
            "broker_timestamp_resolution_s": 1.0,
            "broker_working_time_uncertainty_s": 1.0,
            "fill_detected_at": detected.get("event_at") or detected.get("observed_at"),
            "fill_detection_time_basis": "app detection" if detected.get("event_at")
            else "later quote observation" if detected.get("observed_at") else None,
            "fill_detected_quote_observed_at": detected.get("observed_at"),
            "fill_detected_quote_is_execution_nbbo": False,
        }
    return details


def _pt_tenths(ts: dt.datetime | None) -> str | None:
    return None if ts is None else ts.astimezone(PACIFIC).strftime("%H:%M:%S.%f")[:10]


def summarize_trade(
    row: dict[str, Any], paper_commission_per_contract: float | None = None
) -> dict[str, Any]:
    meta = _metadata(row)
    width = row["wing_width"]
    center = float(row["center_strike"])
    best = next(
        (b for b in meta.get("per_width_bests") or [] if b.get("width") == width
         and b.get("center") == center), {}
    )
    entry_attempts = meta.get("entry_attempts") or []
    # TradeService stores the attempts in order, ending with the one that filled.
    selected = next(
        (attempt for attempt in reversed(entry_attempts) if attempt.get("width") == width
         and attempt.get("center") == center), {}
    )
    entry_mark = _num(selected.get("mark", best.get("cost")))
    exit_mark = _num(meta.get("exit_mark_at_signal"))
    quantity = int(row.get("quantity") or 1)
    # Mirrors OrderManager._commission: the per-side fee booked into a paper fill price.
    side_fee = (
        4 * paper_commission_per_contract / 100
        if meta.get("paper_fill_model") and paper_commission_per_contract is not None
        else 0.0
    )
    exit_fee = side_fee if row.get("exit_price") is not None and (
        row.get("exit_reason") != "cash_settled"
    ) else 0.0
    entry_fill = _num(float(row["entry_price"]) - side_fee)
    exit_fill = _num(None if row.get("exit_price") is None else float(row["exit_price"]) + exit_fee)
    pnl = row.get("pnl")
    live_fees = None
    if pnl is not None:
        if meta.get("paper_fill_model") or row.get("exit_price") is None:
            pnl = float(pnl) + side_fee + exit_fee
        else:
            # Live fills store exit minus entry price; cash settlements store Schwab's net.
            gross = float(row["exit_price"]) - float(row["entry_price"])
            live_fees = round((gross - float(pnl)) * 100 * quantity, 2)
            pnl = gross
    intent_marks = row.get("intent_order_marks") or {}
    signal = meta.get("pending_exit") or meta.get("suppressed_exit_signal") or {}
    signal_time = _iso(signal.get("signal_time"))
    exit_time = _iso(row.get("exit_time"))
    entry_order_mark = _num(
        (meta.get("entry_execution_diagnostics") or {}).get("observed_mark")
    )
    if entry_order_mark is None:
        entry_order_mark = intent_marks.get("ENTRY")
    if row.get("exit_reason") == "cash_settled":
        exit_order_mark = exit_mark  # no order: the settlement value
    else:
        exit_order_mark = _num(
            (meta.get("exit_execution_diagnostics") or {}).get("observed_mark")
        )
        if exit_order_mark is None:
            exit_order_mark = intent_marks.get("EXIT")
    accounting = trade_accounting(row)
    if meta.get("paper_fill_model") and paper_commission_per_contract is not None:
        accounting["gross_pnl_usd"] = None if pnl is None else round(pnl * 100 * quantity, 2)
    initial_debit = round(float(row["entry_price"]) * 100 * quantity, 2)
    net_pnl = accounting["net_pnl_usd"]
    entry_cost, exit_cost = fill_costs_usd(
        row,
        entry_mark=paper_execution_mark(meta, "entry")
        if meta.get("paper_fill_model") else entry_order_mark,
        exit_mark=paper_execution_mark(meta, "exit")
        if meta.get("paper_fill_model") else exit_order_mark,
    )
    return {
        "trade_id": row["id"],
        "status": row["status"],
        "entry_time_pt": _pt(row["entry_time"]),
        "direction": row["direction"],
        "strikes": [float(row["lower_strike"]), float(row["center_strike"]),
                    float(row["upper_strike"])],
        "width": width,
        "vix": _num(meta.get("vix")),
        # The collector's minute row the bot used, not when the bot read it.
        "vix_as_of_pt": _pt_tenths(_iso(meta.get("vix_timestamp"))),
        "chain_fetched_at": meta.get("selected_chain_snapshot_time"),
        "chain_fetched_pt": _pt_tenths(_iso(meta.get("selected_chain_snapshot_time"))),
        "entry_spot": _num(meta.get("entry_spot")),
        "reward_risk": _num(selected.get("reward_risk", best.get("reward_risk"))),
        "first_entry_attempt": entry_attempts[0] if entry_attempts else None,
        "entry_mark": entry_mark,
        "entry_fill": entry_fill,
        "entry_vs_mark": _diff(entry_fill, entry_mark),
        "entry_order_mark": entry_order_mark,
        "initial_debit_usd": initial_debit,
        "entry_fill_cost_usd": entry_cost,
        "entry_drift": _diff(entry_order_mark, entry_mark),
        "entry_vs_order_mark": _diff(entry_fill, entry_order_mark),
        "exit_time_pt": _pt(row.get("exit_time")),
        "exit_signal_time_pt": _pt_tenths(signal_time),
        "exit_signal_at": signal.get("signal_time"),
        "exit_signal_to_fill_s": round((exit_time - signal_time).total_seconds(), 4)
        if signal_time and exit_time else None,
        "exit_fill_time_basis": "modeled paper fill" if meta.get("paper_fill_model")
        else "broker timestamp (~±1 s)",
        "exit_signal_to_fill_uncertainty_s": None if meta.get("paper_fill_model") else 1.0,
        "exit_reason": row.get("exit_reason"),
        "exit_urgency": signal.get("urgency"),
        "exit_mark": exit_mark,
        "exit_fill": exit_fill,
        "exit_vs_mark": _diff(exit_fill, exit_mark),
        "exit_order_mark": exit_order_mark,
        "exit_fill_cost_usd": exit_cost,
        "exit_drift": _diff(exit_order_mark, exit_mark),
        "exit_vs_order_mark": _diff(exit_fill, exit_order_mark),
        "pnl_usd": None if pnl is None else round(pnl * 100 * quantity, 2),
        "paper_fees_backed_out_usd": round((side_fee + exit_fee) * 100 * quantity, 2),
        "live_fees_in_db_pnl_usd": live_fees,
        "net_pnl_per_debit": net_pnl / initial_debit
        if net_pnl is not None and initial_debit > 0 else None,
        **accounting,
        "entry_snapshot_comparison": meta.get("selection_parity"),
        "exit_snapshot_comparison": meta.get("exit_mark_parity"),
        "execution_timing": row.get("intent_execution_details") or {},
        "paper_fill_model": meta.get("paper_fill_model"),
        "per_width_bests": meta.get("per_width_bests") or [],
        "monitor_polls": row.get("monitor_polls"),
        "monitor_median_gap_s": _num(row.get("monitor_median_gap_s")),
    }


def live_fill_check(trade: dict[str, Any], quantity: int = 1) -> dict[str, Any] | None:
    """Live's actual P&L against its own fly at the order-time marks, before fees."""
    marks = (trade["entry_order_mark"], trade["exit_order_mark"])
    if None in marks or trade["pnl_usd"] is None:
        return None
    mark_pnl = round((marks[1] - marks[0]) * 100 * quantity, 2)
    return {
        "order_mark_pnl_usd": mark_pnl,
        "actual_pnl_usd": trade["pnl_usd"],
        "fill_cost_usd": round(trade["pnl_usd"] - mark_pnl, 2),
        "entry_fill_usd": round(-trade["entry_vs_order_mark"] * 100 * quantity, 2),
        "exit_fill_usd": round(trade["exit_vs_order_mark"] * 100 * quantity, 2),
    }


def _blocks(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        data = row["data"]
        data = json.loads(data) if isinstance(data, str) else dict(data or {})
        out.append({"time_pt": _pt(row["ts"]), "event": row["event_type"],
                    "reason": data.get("reason")})
    return out


def pair_report(
    session: dt.date,
    paper_trades: list[dict[str, Any]],
    live_trades: list[dict[str, Any]],
    paper_blocks: list[dict[str, Any]],
    live_blocks: list[dict[str, Any]],
    rate_limited: dict[str, int] | None = None,
    paper_commission_per_contract: float | None = None,
    live_intents: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """``rate_limited`` is each bot's Schwab 429 count for the session, when the caller has it."""
    paper = [summarize_trade(r, paper_commission_per_contract) for r in paper_trades]
    live = [summarize_trade(r, paper_commission_per_contract) for r in live_trades]
    report: dict[str, Any] = {
        "date": session.isoformat(),
        "paper": paper,
        "live": live,
        "flags": [],
        "limitations": [
            "Before-submit marks are benchmarks, not execution-time NBBO; their fill gaps "
            "include market movement while orders work, not only execution quality.",
            "Quotes captured after fill detection follow execution "
            "and are not execution-time NBBO.",
            "Snapshot lag measures observation timing, not the age of every constituent quote.",
            "Paper fills include modeled commissions; posted live fees "
            "are separate from gross P&L.",
        ],
    }
    if rate_limited is not None:
        report["rate_limited"] = rate_limited
    if live_intents is not None:
        attempts = [_attempt_report(row) for row in live_intents]
        report["live_order_attempts"] = attempts
        report["live_execution_summary"] = _execution_summary(attempts, live)
    flags = report["flags"]
    for trade in live:
        if trade["fee_status"] in {"unavailable", "stale"}:
            flags.append(
                f"live trade {trade['trade_id']} broker fees {trade['fee_status']}: "
                "automatic fee reconciliation stopped; manual review required"
            )
        selection = trade["entry_snapshot_comparison"] or {}
        if selection.get("available") and selection.get("center_match") is False:
            flags.append(
                f"entry snapshot differs: live center "
                f"{(selection.get('live_selected') or {}).get('center')} vs snapshot "
                f"{(selection.get('db_selected') or {}).get('center')}; snapshot lag "
                f"{selection.get('snapshot_lag_seconds')} s, spot "
                f"{selection.get('live_spot')} vs {selection.get('db_spot')}"
            )
        parity = trade["exit_snapshot_comparison"] or {}
        if parity.get("available") and abs(parity.get("fly_mark_delta") or 0) > 0.01:
            flags.append(
                f"exit snapshot differs: live signal {parity.get('live_fly_mark')} vs "
                f"snapshot {parity.get('db_fly_mark')}; snapshot lag "
                f"{float(parity['snapshot_lag_seconds']):.2f} s. "
                f"Comparison uses the same live peak {parity.get('live_peak')}; "
                "it does not reproduce replay peak/state or signal timing."
            )
    if live and any(t["paper_fill_model"] for t in live):
        flags.append("live DB holds a paper trade (rehearsal or misconfiguration)")
    if live:
        check = live_fill_check(live[0], int(live_trades[0].get("quantity") or 1))
        if check is not None:
            report["live_fill_check"] = check
    if not paper or not live:
        for name, trades, blocks in (("paper", paper, paper_blocks),
                                     ("live", live, live_blocks)):
            if not trades:
                report[f"{name}_no_trade_reasons"] = _blocks(blocks)
        if paper or live:
            flags.append(f"only {'paper' if paper else 'live'} traded")
        return report

    p, q = paper[0], live[0]
    p_read, q_read = _iso(p["chain_fetched_at"]), _iso(q["chain_fetched_at"])
    if p_read and q_read:
        inputs: dict[str, Any] = {
            "chain_read_gap_s": round((q_read - p_read).total_seconds(), 1),
            "spot_diff": None if None in (p["entry_spot"], q["entry_spot"])
            else round(q["entry_spot"] - p["entry_spot"], 2),
            "vix_diff": None if None in (p["vix"], q["vix"]) else round(q["vix"] - p["vix"], 2),
        }
        report["entry_inputs_live_minus_paper"] = inputs
        if abs(inputs["chain_read_gap_s"]) >= ENTRY_INPUT_GAP_FLAG_SECONDS:
            flags.append(
                f"entry inputs read {inputs['chain_read_gap_s']:+} s apart (live minus paper; "
                f"spot {inputs['spot_diff']}, VIX {inputs['vix_diff']}): selection and price "
                "differences may be timing, not fills"
            )
    same_fly = (p["direction"], p["strikes"]) == (q["direction"], q["strikes"])
    symbol_keys = ("lower_symbol", "center_symbol", "upper_symbol")
    if all(paper_trades[0].get(k) and live_trades[0].get(k) for k in symbol_keys):
        same_fly = same_fly and all(paper_trades[0][k] == live_trades[0][k] for k in symbol_keys)
    if not same_fly:
        flags.append(
            f"different fly: paper {p['direction']} {p['strikes']} vs "
            f"live {q['direction']} {q['strikes']}"
        )
        flags.append("different instruments: live-minus-paper P&L is not slippage attribution")
    if p["exit_reason"] != q["exit_reason"]:
        flags.append(f"different exit: paper {p['exit_reason']} vs live {q['exit_reason']}")
    p_exit, q_exit = paper_trades[0].get("exit_time"), live_trades[0].get("exit_time")
    p_signal, q_signal = _iso(p["exit_signal_at"]), _iso(q["exit_signal_at"])
    if p_signal and q_signal:
        report["exit_signal_gap_s"] = round((q_signal - p_signal).total_seconds(), 4)
        if abs(report["exit_signal_gap_s"]) >= ENTRY_INPUT_GAP_FLAG_SECONDS:
            flags.append(f"exit signal gap {report['exit_signal_gap_s']:+} s (live minus paper)")
    if p_exit and q_exit:
        gap = round((q_exit - p_exit).total_seconds() / 60, 1)
        report["exit_gap_minutes"] = gap
        if abs(gap) >= 1:
            flags.append(f"exit time gap {gap:+} min (live minus paper)")
    if p["pnl_usd"] is not None and q["pnl_usd"] is not None:
        diff = round(q["pnl_usd"] - p["pnl_usd"], 2)
        attribution: dict[str, Any] = {"live_minus_paper_usd": diff}
        quantity = int(live_trades[0].get("quantity") or 1)
        if (same_fly and quantity == int(paper_trades[0].get("quantity") or 1)
                and q["entry_vs_order_mark"] is not None
                and q["exit_vs_order_mark"] is not None):
            # Unknown order-time marks never become zero execution cost.
            entry_gap = q["entry_vs_order_mark"]
            exit_gap = q["exit_vs_order_mark"]
            entry = -entry_gap * 100 * quantity
            exit_ = exit_gap * 100 * quantity
            attribution.update(
                entry_fill_usd=round(entry, 2),
                exit_fill_usd=round(exit_, 2),
                path_and_timing_usd=round(diff - entry - exit_, 2),
            )
        report["pnl_attribution"] = attribution
    return report


def session_window(session: dt.date) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.combine(session, dt.time(0), tzinfo=EASTERN)
    return start, start + dt.timedelta(days=1)


async def fetch_side(conn: Any, session: dt.date) -> tuple[list[dict], list[dict]]:
    trades = [dict(r) for r in await conn.fetch(TRADES_SQL, session)]
    for trade in trades:
        polls = await conn.fetchrow(POLLS_SQL, trade["id"])
        trade["monitor_polls"] = polls["polls"] if polls else None
        trade["monitor_median_gap_s"] = polls["median_gap_s"] if polls else None
        intents = [dict(r) for r in await conn.fetch(INTENT_MARKS_SQL, trade["id"])]
        trade["intent_order_marks"] = intent_order_marks(intents)
        trade["intent_execution_details"] = intent_execution_details(intents)
    blocks = [
        dict(r)
        for r in await conn.fetch(BLOCKS_SQL, list(NO_TRADE_EVENTS), *session_window(session))
    ]
    return trades, blocks


async def fetch_session_intents(conn: Any, session: dt.date) -> list[dict]:
    return [dict(row) for row in await conn.fetch(SESSION_INTENTS_SQL, session)]


def render_markdown(report: dict[str, Any]) -> str:
    lines = [f"# SPX paper vs live, {report['date']} "
             "(times PT; fills/gross comparison before fees; net labeled separately)", ""]
    rows = [
        ("trade id", "trade_id"), ("entry", "entry_time_pt"), ("direction", "direction"),
        ("strikes", "strikes"), ("width", "width"), ("VIX", "vix"), ("VIX as of", "vix_as_of_pt"),
        ("latest entry chain read", "chain_fetched_pt"), ("entry spot", "entry_spot"),
        ("RR", "reward_risk"),
        ("entry mark (selection)", "entry_mark"), ("entry mark (order)", "entry_order_mark"),
        ("entry drift (order − selection)", "entry_drift"), ("entry fill", "entry_fill"),
        ("entry fill − order mark", "entry_vs_order_mark"), ("exit", "exit_time_pt"),
        ("exit reason", "exit_reason"), ("exit mark (signal)", "exit_mark"),
        ("exit signal time", "exit_signal_time_pt"),
        ("signal to fill s (live ~±1 s; paper modeled)", "exit_signal_to_fill_s"),
        ("fill time basis", "exit_fill_time_basis"),
        ("exit mark (order)", "exit_order_mark"), ("exit fill", "exit_fill"),
        ("exit fill − order mark", "exit_vs_order_mark"), ("P&L $", "pnl_usd"),
        ("paper fees backed out $", "paper_fees_backed_out_usd"),
        ("live fees in DB P&L $", "live_fees_in_db_pnl_usd"),
        ("broker fee status", "fee_status"), ("posted broker fees $", "actual_fees_usd"),
        ("net P&L $ (paper modeled; live posted)", "net_pnl_usd"),
        ("Initial debit $", "initial_debit_usd"),
        ("Net P&L / initial debit", "net_pnl_per_debit"),
        ("Entry fill cost $", "entry_fill_cost_usd"), ("Exit fill cost $", "exit_fill_cost_usd"),
        ("monitor polls", "monitor_polls"), ("median poll gap s", "monitor_median_gap_s"),
    ]
    paper = report["paper"][0] if report["paper"] else {}
    live = report["live"][0] if report["live"] else {}
    lines += ["| | paper | live |", "|---|---|---|"]
    for label, key in rows:
        paper_value, live_value = paper.get(key, "—"), live.get(key, "—")
        if key == "net_pnl_per_debit":
            paper_value, live_value = (
                f"{value:+.4f}" if isinstance(value, (int, float)) else "—"
                for value in (paper_value, live_value)
            )
        elif key in {"entry_fill_cost_usd", "exit_fill_cost_usd"}:
            paper_value, live_value = (
                "—" if value is None else value for value in (paper_value, live_value)
            )
        lines.append(f"| {label} | {paper_value} | {live_value} |")
    if "rate_limited" in report:
        counts = report["rate_limited"]
        lines.append(
            f"| Schwab 429s | {counts.get('paper', '—')} | {counts.get('live', '—')} |"
        )
    lines.append("")
    for name in ("paper", "live"):
        reasons = report.get(f"{name}_no_trade_reasons")
        if reasons is not None:
            text = "; ".join(f"{r['time_pt']} {r['event']} {r['reason'] or ''}".strip()
                             for r in reasons) or "no entry decisions logged"
            lines.append(f"- **{name} did not trade:** {text}")
    if "entry_inputs_live_minus_paper" in report:
        lines.append(f"- **Entry inputs, live minus paper:** "
                     f"{report['entry_inputs_live_minus_paper']}")
    if "live_fill_check" in report:
        c = report["live_fill_check"]
        lines.append(
            f"- **Live fill check** (live's own fly at its before-submit marks, before fees; "
            f"benchmark includes time working, not isolated slippage): marks "
            f"${c['order_mark_pnl_usd']}, actual "
            f"${c['actual_pnl_usd']}, benchmark gap ${c['fill_cost_usd']} "
            f"(entry ${c['entry_fill_usd']}, exit ${c['exit_fill_usd']})"
        )
    if "pnl_attribution" in report:
        lines.append(f"- **P&L attribution:** {report['pnl_attribution']}")
    for trade in report["live"]:
        if trade["execution_timing"]:
            lines.append(f"- **Live submission/fill timing:** {trade['execution_timing']}")
        first = trade["first_entry_attempt"]
        if first:
            first_chain = _pt_tenths(_iso(first.get("chain_fetched_at")))
            lines.append(
                f"- Live first selection had center {first.get('center')}, "
                f"width {first.get('width')}, and mark {first.get('mark')}"
                + (f" at the {first_chain} chain read." if first_chain else ".")
            )
    if "live_order_attempts" in report:
        lines += ["", "## Live order attempts", ""]
        attempts = report["live_order_attempts"]
        if attempts:
            lines += [
                "| Intent | Side | Broker entered PT | Limit | Status | Filled qty | "
                "Submit bid–ask width | Working seconds |",
                "|---|---|---|---:|---|---:|---:|---:|",
            ]
            for attempt in attempts:
                entered = _pt(_iso(attempt["broker_entered_at"])) or "—"
                values = [attempt[k] for k in (
                    "limit", "status", "filled_quantity", "submit_spread_width", "broker_working_s",
                )]
                cells = [attempt["intent_id"], attempt["side"], entered, *values]
                lines.append("| " + " | ".join("—" if v is None else str(v) for v in cells) + " |")
            summary = report["live_execution_summary"]
            entry_seconds = summary["first_entry_submit_to_fill_s"]
            if entry_seconds is not None:
                lines += [
                    "",
                    f"- From first entry submission to the session's sole fill "
                    f"took ~{entry_seconds:g} s.",
                ]
            lines += [
                f"- Exit trade {item['trade_id']} used {item['attempts']} attempt(s). "
                f"Signal-to-fill seconds {item['signal_to_fill_s']}, "
                f"first submit bid–ask width {item['first_submit_spread_width']}."
                for item in summary["exits"]
            ]
        else:
            lines.append("No live order intents recorded for this session.")
    lines += [
        "", "## Interpretation",
        "- Initial debit and fill costs use booked prices. Paper prices include modeled fees. "
        "Posted live fees are shown separately. Positive fill costs reduce P&L versus the "
        "order-time mark. Cash settlement has zero exit fill cost.",
        *[f"- {item}" for item in report["limitations"]],
    ]
    if report.get("flags"):
        lines += ["", "## Flags", *[f"- {flag}" for flag in report["flags"]]]
    else:
        lines += ["", "No divergence flags."]
    if paper and live and paper.get("strikes") != live.get("strikes"):
        lines += [
            "",
            "## Candidates at selection (per_width_bests)",
            f"- paper: {paper['per_width_bests']}",
            f"- live: {live['per_width_bests']}",
        ]
    return "\n".join(lines) + "\n"
