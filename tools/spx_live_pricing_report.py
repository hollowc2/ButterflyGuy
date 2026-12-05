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

from butterfly_guy.core.config import load_config
from butterfly_guy.core.entry_pricing import capped_entry_limit
from butterfly_guy.scripts.spx_live_db import connect_read_only

# Both sessions ran EXECUTION__EXIT_PRICING=mid_walk before exit steps recorded their rule.
MID_WALK_EXITS_FROM = dt.date(2026, 12, 2)
EXIT_LATE_SECONDS = 60      # still unfilled when the bid ladder's natural step is due
ENTRY_MEAN_AFTER = 5        # mean saving below zero after this many walk entries: revert
REVIEW_AFTER = 10           # walk entries or exits before the owner re-decides / refits


def _meta(row) -> dict:
    meta = row["metadata"]
    return json.loads(meta) if isinstance(meta, str) else dict(meta or {})


def _walk_attempt0(attempts) -> dict | None:
    if attempts and attempts[0].get("entry_pricing") == "mid_walk":
        return attempts[0]
    return None


def ask_rule_limit(attempt0: dict) -> float:
    """The original rule's first limit for the same quote: the ask, under the width cap."""
    return capped_entry_limit(float(attempt0["ask"]), float(attempt0["max_entry_price"]), "SPX")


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
    """A walk that ended unfilled although the step-0 ask was under the cap.

    The original rule would have bid that ask, and every live ask limit so far has filled
    at once, so this is a trade the walk cost us.
    """
    attempts = event_data.get("entry_attempts") or []
    a0 = _walk_attempt0(attempts)
    if a0 is None or float(a0["ask"]) > float(a0["max_entry_price"]):
        return None
    return {"ask": a0["ask"], "mark": a0.get("mark"), "steps": len(attempts)}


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
    filled = next((s["step"] for s in steps if s.get("filled")), None)
    signal = (meta.get("pending_exit") or {}).get("signal_time")
    seconds = None
    if signal:
        seconds = round((trade["exit_time"] - dt.datetime.fromisoformat(signal)).total_seconds(), 1)
    exit_price = float(trade["exit_price"])
    bid, mark = (None if steps[0].get(k) is None else round(steps[0][k], 2)
                 for k in ("bid", "mark"))
    return {
        "trade_id": trade["id"], "date": str(trade["trade_date"]),
        "reason": trade["exit_reason"], "filled_step": filled, "signal_to_fill_s": seconds,
        "fill": exit_price, "bid": bid, "mark": mark,
        "vs_bid_usd": None if bid is None else round((exit_price - bid) * 100, 2),
        "late": seconds is not None and seconds > EXIT_LATE_SECONDS,
    }


def verdicts(entries: list[dict], missed: list[dict], exits: list[dict]) -> dict:
    entry = "CONTINUE"
    if missed:
        entry = "REVERT: a walk missed a trade the ask would have filled"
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
    finally:
        await conn.close()
    entries = [r for r in map(entry_row, trades) if r]
    exits = [r for r in map(exit_row, trades) if r]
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
        print(f"MISSED entry {m['ts']}: ask {m['ask']} under the cap, walk of {m['steps']} "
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
    print(json.dumps({"entries": entries, "missed": missed, "exits": exits,
                      "mean_entry_saving_usd": mean, "verdicts": v}, default=str))


if __name__ == "__main__":
    asyncio.run(main())
