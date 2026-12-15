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
import statistics

from butterfly_guy.core.config import ExecutionSettings, load_config
from butterfly_guy.core.entry_pricing import capped_entry_limit
from butterfly_guy.scripts.spx_live_db import connect_read_only

# Both sessions ran EXECUTION__EXIT_PRICING=mid_walk before exit steps recorded their rule.
MID_WALK_EXITS_FROM = dt.date(2026, 12, 2)
EXIT_LATE_SECONDS = 60      # still unfilled when the bid ladder's natural step is due
ENTRY_MEAN_AFTER = 5        # mean saving below zero after this many walk entries: revert
REVIEW_AFTER = 10           # walk entries or exits before the owner re-decides / refits
WIDE_SPREAD = 0.60         # wide-spread bucket from the exit ladder research plan
# OrderManager never sends a live-test entry above this, whatever the width cap says.
LIVE_MAX_DEBIT = ExecutionSettings.model_fields["live_test_max_debit"].default


def _meta(row) -> dict:
    meta = row["metadata"]
    return json.loads(meta) if isinstance(meta, str) else dict(meta or {})


def _walk_attempt0(attempts) -> dict | None:
    if attempts and attempts[0].get("entry_pricing") == "mid_walk":
        return attempts[0]
    return None


def _live_cap(attempt0: dict) -> float:
    """The highest debit the live bot could send: the width cap or the live-test ceiling."""
    return min(float(attempt0["max_entry_price"]), LIVE_MAX_DEBIT)


def ask_rule_limit(attempt0: dict) -> float:
    """The original rule's first limit for the same quote: the ask, under the live cap."""
    return capped_entry_limit(float(attempt0["ask"]), _live_cap(attempt0), "SPX")


def entry_row(trade) -> dict | None:
    """A walk entry: what it paid against the ask the original rule would have bid."""
    attempts = _meta(trade).get("entry_attempts") or []
    a0 = _walk_attempt0(attempts)
    if a0 is None:
        return None
    fill = float(trade["entry_price"])
    first = ask_rule_limit(a0)
    return {
        "trade_id": trade["id"], "date": str(trade["trade_date"]),
        "mark": a0.get("mark"), "ask": a0.get("ask"), "ask_rule_limit": first,
        "fill": fill, "filled_step": len(attempts) - 1,
        "saving_usd": round((first - fill) * 100, 2),
    }


def missed_entry(event_data: dict) -> dict | None:
    """Apply the stop rule's proxy for a miss using the recorded step-0 ask and cap."""
    attempts = event_data.get("entry_attempts") or []
    a0 = _walk_attempt0(attempts)
    if a0 is None or float(a0["ask"]) > _live_cap(a0):
        return None
    return {
        "ask": a0["ask"], "cap": _live_cap(a0),
        "mark": a0.get("mark"), "steps": len(attempts),
    }


def exit_row(trade) -> dict | None:
    """A bot mid-walk exit: how fast it filled after the signal and at what credit."""
    meta = _meta(trade)
    steps = meta.get("exit_ladder_steps") or []
    if not steps or trade["exit_price"] is None:
        return None  # operator close or never exited by the bot
    rule = steps[0].get("rule") or (
        "mid_walk" if trade["trade_date"] >= MID_WALK_EXITS_FROM else "bid_ladder"
    )
    if rule != "mid_walk":
        return None
    filled_index = next((i for i, step in enumerate(steps) if step.get("filled")), None)
    filled = steps[filled_index]["step"] if filled_index is not None else None
    signal = (meta.get("pending_exit") or {}).get("signal_time")
    seconds = None
    if signal:
        seconds = round((trade["exit_time"] - dt.datetime.fromisoformat(signal)).total_seconds(), 1)
    exit_price = float(trade["exit_price"])
    bid, mark, ask = (None if steps[0].get(k) is None else round(steps[0][k], 2)
                      for k in ("bid", "mark", "ask"))
    spread_width = None if ask is None or bid is None else round(ask - bid, 2)
    return {
        "trade_id": trade["id"], "date": str(trade["trade_date"]),
        "reason": trade["exit_reason"], "filled_step": filled, "signal_to_fill_s": seconds,
        "first_attempt_filled": filled_index == 0,
        "fill": exit_price, "bid": bid, "mark": mark,
        "first_spread_width": spread_width,
        "urgency": (meta.get("pending_exit") or {}).get("urgency") or trade.get("exit_urgency"),
        "vs_bid_usd": None if bid is None else round((exit_price - bid) * 100, 2),
        "late": seconds is not None and seconds > EXIT_LATE_SECONDS,
    }


def exit_spread_summary(exits: list[dict]) -> dict:
    buckets = {}
    for row in exits:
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
    entry = "CONTINUE"
    if missed:
        entry = "REVERT: a walk missed with its initial ask within the recorded cap"
    elif len(entries) >= ENTRY_MEAN_AFTER and statistics.fmean(
        e["saving_usd"] for e in entries
    ) < 0:
        entry = f"REVERT: mean saving below $0 after {len(entries)} walk entries"
    elif len(entries) >= REVIEW_AFTER:
        entry = f"REVIEW: {len(entries)} walk entries, owner re-decides the default"
    exit_ = "CONTINUE"
    if any(x["late"] for x in exits):
        exit_ = f"REVERT: an exit was still unfilled at +{EXIT_LATE_SECONDS} s"
    elif len(exits) >= REVIEW_AFTER:
        exit_ = f"REFIT: {len(exits)} mid-walk exits, refit p and re-run Step 1"
    return {
        "entry": entry,
        "exit": exit_,
        # Plan §5's second exit rule (2 of the first 5 later than the bid ladder under
        # FM-touch) needs the post-exit quote path; it is checked by hand from the evidence.
        "exit_fm_touch_check": "by hand" if len(exits) <= 5 else "n/a",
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
            exit_signals = await conn.fetch("""
                SELECT DISTINCT ON (data->>'trade_id')
                       data->>'trade_id' AS trade_id, data->>'urgency' AS urgency
                FROM decision_log
                WHERE underlying = 'SPX' AND event_type = 'exit_signal_fired'
                ORDER BY data->>'trade_id', ts DESC, id DESC
            """)
    finally:
        await conn.close()
    entries = [r for r in map(entry_row, trades) if r]
    urgency_by_trade = {row["trade_id"]: row["urgency"] for row in exit_signals}
    exits = [
        row for trade in trades
        if (row := exit_row({**dict(trade), "exit_urgency": urgency_by_trade.get(str(trade["id"]))}))
    ]
    missed = []
    for ev in events:
        data = ev["data"] if isinstance(ev["data"], dict) else json.loads(ev["data"])
        row = missed_entry(data)
        if row:
            missed.append({"ts": ev["ts"].isoformat(), **row})
    for e in entries:
        print(f"entry {e['trade_id']} {e['date']}: mark {e['mark']} ask {e['ask']} -> paid "
              f"{e['fill']:.2f} at step {e['filled_step']}, saved ${e['saving_usd']:.2f} "
              f"vs bidding {e['ask_rule_limit']:.2f}")
    for m in missed:
        print(f"MISSED entry {m['ts']}: ask {m['ask']} within cap {m['cap']}, walk of {m['steps']} "
              "steps never filled")
    for x in exits:
        print(f"exit {x['trade_id']} {x['date']} ({x['reason']}): filled {x['fill']:.2f} at "
              f"step {x['filled_step']}, {x['signal_to_fill_s']} s after the signal, "
              f"bid {x['bid']} mark {x['mark']}, {x['vs_bid_usd']} USD vs the bid"
              + ("  LATE" if x["late"] else ""))
    v = verdicts(entries, missed, exits)
    n = len(entries)
    mean = round(statistics.fmean(e["saving_usd"] for e in entries), 2) if entries else None
    print(f"entries: {n} walk, mean saving {mean} USD -> {v['entry']}")
    print(f"exits: {len(exits)} mid walk -> {v['exit']} (FM-touch check: "
          f"{v['exit_fm_touch_check']})")
    spreads = exit_spread_summary(exits)
    print(f"completed exits by urgency and spread (wide > {WIDE_SPREAD:.2f}): {spreads}")
    print(json.dumps({"entries": entries, "missed": missed, "exits": exits,
                      "exit_spread_summary": spreads,
                      "mean_entry_saving_usd": mean, "verdicts": v}, default=str))


if __name__ == "__main__":
    asyncio.run(main())
