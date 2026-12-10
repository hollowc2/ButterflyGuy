"""Compare the live entry with the VIX-scenario pick from its saved first candidate scan.

The capture path uses the live database in a read-only transaction. The report
uses collector quotes for both hypothetical paths and retains the actual trade
separately. Sessions without a filled trade are recorded without an inferred
selection. Use a fresh output directory for a later capture.

    PYTHONPATH=src:. .venv/bin/python -m tools.spx_vix_shadow run YYYY-MM-DD --out DIR
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import math
import shlex
import subprocess
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
LIVE_DB = "butterfly_guy_spx_live"


def decode(value):
    return json.loads(value) if isinstance(value, str) else value


def json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    raise TypeError(f"Unsupported evidence value {type(value).__name__}")


async def capture(day: dt.date) -> dict:
    from butterfly_guy.core.config import load_config
    from butterfly_guy.core.time_utils import market_close_time
    from butterfly_guy.scripts.spx_live_db import connect_read_only

    config = load_config("configs/config.yaml")
    close = dt.datetime.combine(day, market_close_time(day), tzinfo=EASTERN)
    conn = await connect_read_only(config.database, LIVE_DB)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '15s'")
            trades = await conn.fetch("""
                SELECT id, direction, entry_time, exit_time, entry_price, exit_price,
                       lower_strike, center_strike, upper_strike, exit_reason, status,
                       metadata->'entry_attempts'->0 AS first_attempt,
                       metadata->'entry_strategy' AS entry_strategy,
                       metadata->'broker_cash_pnl'->>'net_pnl_usd' AS net_pnl_usd
                FROM butterfly_trades WHERE underlying = 'SPX' AND trade_date = $1
            """, day)
            header = {
                "date": day, "database": LIVE_DB, "captured_at": dt.datetime.now(dt.UTC),
                "market_close": close,
            }
            if not trades:
                return {**header, "status": "no_filled_live_trade"}
            if len(trades) != 1:
                raise ValueError("Cannot associate a single candidate scan with this session")
            trade = dict(trades[0])
            attempt = decode(trade.pop("first_attempt"))
            strategy = decode(trade.pop("entry_strategy"))
            if not attempt or not strategy or attempt["step"] != 0:
                raise ValueError("First entry attempt or recorded strategy is unavailable")
            chain_time = dt.datetime.fromisoformat(attempt["chain_fetched_at"])
            scans = await conn.fetch("""
                SELECT DISTINCT scan_time
                FROM butterfly_candidates
                WHERE underlying = 'SPX' AND direction = $1
                  AND scan_time >= $2 AND scan_time < $3::timestamptz + interval '1 second'
                  AND spot_price = $4 AND center_strike = $5 AND wing_width = $6
                  AND cost = $7 AND selected
            """, trade["direction"], chain_time, trade["entry_time"],
                Decimal(str(attempt["spot"])).quantize(Decimal("0.01")),
                Decimal(str(attempt["center"])), attempt["width"],
                Decimal(str(attempt["mark"])))
            if len(scans) != 1:
                raise ValueError("Could not uniquely match first attempt to its saved scan")
            scan_time = scans[0]["scan_time"]
            pool = await conn.fetch("""
                SELECT direction, lower_strike, center_strike, upper_strike, wing_width,
                       cost, max_profit, reward_risk, lower_be, upper_be,
                       distance_from_spot, spot_price, selected
                FROM butterfly_candidates
                WHERE underlying = 'SPX' AND direction = $1 AND scan_time = $2
                ORDER BY wing_width, center_strike
            """, trade["direction"], scan_time)
            strikes = sorted({row[k] for row in pool
                              for k in ("lower_strike", "center_strike", "upper_strike")})
            quotes = await conn.fetch("""
                SELECT snapshot_time, strike, bid, ask, mark, spot_price
                FROM option_chain_snapshots
                WHERE underlying = 'SPX' AND expiration = $1 AND option_type = $2
                  AND snapshot_time >= $3 AND snapshot_time <= $4
                  AND strike = ANY($5::numeric[])
                ORDER BY snapshot_time, strike
            """, day, trade["direction"], scan_time, close, strikes)
            return {
                **header, "status": "captured", "trade": trade, "strategy": strategy,
                "scan_time": scan_time,
                "attempt": {k: attempt[k] for k in (
                    "chain_fetched_at", "spot", "vix", "active_widths", "active_sigmas",
                    "center", "width", "mark", "bid", "ask",
                )},
                "candidates": [dict(row) for row in pool],
                "collector_quotes": [dict(row) for row in quotes],
                "profit_management": config.profit_management.model_dump(mode="json"),
                "fee_per_contract": config.execution.paper_commission_per_contract,
            }
    finally:
        await conn.close()


def quote_path(records: list[dict], strikes: list[float]) -> list[dict]:
    from itertools import groupby
    from math import isfinite

    path = []
    for stamp, group in groupby(records, key=lambda row: row["snapshot_time"]):
        relevant = [row for row in group if row["strike"] in strikes]
        by_strike = {row["strike"]: row for row in relevant}
        if len(relevant) != len(by_strike):
            raise ValueError(f"Duplicate strike at {stamp}")
        legs = [by_strike.get(strike) for strike in strikes]
        snapshot = {"timestamp": stamp, "bid": None, "ask": None, "mark": None}
        if all(
            leg is not None
            and all(leg[k] is not None and isfinite(leg[k]) for k in ("bid", "ask", "mark"))
            and 0 <= leg["bid"] <= leg["ask"]
            for leg in legs
        ):
            lower, center, upper = legs
            snapshot.update(
                bid=round(lower["bid"] + upper["bid"] - 2 * center["ask"], 4),
                ask=round(lower["ask"] + upper["ask"] - 2 * center["bid"], 4),
                mark=round(lower["mark"] + upper["mark"] - 2 * center["mark"], 4),
            )
        path.append(snapshot)
    return path


def evaluate_path(path: list[dict], evidence: dict, cap: float) -> dict:
    import numpy as np

    from butterfly_guy.core.config import AppConfig
    from butterfly_guy.core.exit_pricing import MIN_CREDIT
    from butterfly_guy.research.exits import INCOMPLETE, config_exit_rules, monitor
    from butterfly_guy.research.market import FlyPath, us_to_datetime

    good = [(i, point) for i, point in enumerate(path) if point["ask"] is not None]
    if not good:
        return {"status": "no_complete_collector_quotes"}
    first_i, first = good[0]
    result = {"first_complete_quote": first, "max_observed_mark": max(p["mark"] for _, p in good)}
    elapsed = (dt.datetime.fromisoformat(first["timestamp"])
               - dt.datetime.fromisoformat(evidence["scan_time"])).total_seconds()
    if elapsed > 120:
        return {**result, "status": "first_quote_after_two_minutes"}
    if not 0 < first["ask"] <= cap:
        return {**result, "status": "first_natural_ask_outside_cap"}
    ts = np.array([round(dt.datetime.fromisoformat(p["timestamp"]).timestamp() * 1e6)
                   for p in path], dtype=np.int64)
    mark = np.array([p["mark"] if p["mark"] is not None else np.nan for p in path])
    observed = np.isfinite(mark)
    market = FlyPath(
        mark=mark,
        debit=np.array([p["ask"] if p["ask"] is not None else np.nan for p in path]),
        credit=np.array([p["bid"] if p["bid"] is not None else np.nan for p in path]),
        observed=observed, missing=~observed, crossed=np.zeros(len(path), dtype=bool),
    )
    fee = 4 * evidence["fee_per_contract"] / 100
    close = dt.datetime.fromisoformat(evidence["market_close"]).timetz().replace(tzinfo=None)
    cfg = AppConfig(profit_management=evidence["profit_management"])
    decision = monitor(
        date=dt.date.fromisoformat(evidence["date"]), clock_ts=ts, snapshot_ts=ts, path=market,
        entry_ts_us=int(ts[first_i]), entry_price=first["ask"] + fee,
        rules=config_exit_rules(cfg), session_close=close,
    )
    if decision.reason == INCOMPLETE:
        return {**result, "status": "monitoring_path_incomplete"}
    if decision.index is None:
        return {**result, "status": "no_intraday_exit", "exit_reason": decision.reason}
    quote = path[decision.index]
    signal = {
        **result, "exit_reason": decision.reason,
        "exit_at": us_to_datetime(decision.ts_us).isoformat(), "exit_quote": quote,
    }
    if quote["bid"] < MIN_CREDIT:
        return {**signal, "status": "natural_bid_below_minimum_credit"}
    return {**signal, "status": "modeled_intraday_exit",
            "modeled_net_usd": round(100 * (quote["bid"] - first["ask"] - 2 * fee), 2)}


def report(evidence: dict, live_debit_cap: float) -> dict:
    from butterfly_guy.core.config import AppConfig
    from butterfly_guy.data.schemas import ButterflyCandidate
    from butterfly_guy.research.entry import BaselineEntry, Entry, RunContext
    from butterfly_guy.research.market import Fly
    from butterfly_guy.strategy.entry_selection import EntrySelectionResult
    from tools.research_studies.spx_directional_geometry import ScenarioPayoffEntry

    header = {k: evidence[k] for k in ("date", "database", "captured_at", "status")}
    if evidence["status"] != "captured":
        return header
    attempt, strategy = evidence["attempt"], evidence["strategy"]
    if strategy["selection_method"] != "VIX" or attempt["vix"] is None:
        raise ValueError("Scenario ranking requires the recorded VIX entry profile")
    pool = tuple(ButterflyCandidate(**{k: v for k, v in row.items() if k != "selected"})
                 for row in evidence["candidates"])
    selected = [c for c, row in zip(pool, evidence["candidates"], strict=True) if row["selected"]]
    if len(selected) != 1:
        raise ValueError("Saved live scan must have exactly one selected candidate")
    base = selected[0]
    ctx = RunContext(AppConfig(
        strategy=strategy["strategy"],
        entry={"strike_selection_method": "VIX", "center_tolerance": strategy["center_tolerance"]},
    ))
    entry = Entry(Fly.from_candidate(base), 0, 0, base.cost, base.direction,
                  vix=attempt["vix"], spot=attempt["spot"])
    scan = EntrySelectionResult(
        base, pool, tuple(attempt["active_widths"]), tuple(attempt["active_sigmas"]), (), "VIX"
    )
    rule = ScenarioPayoffEntry(BaselineEntry())
    alternative = rule.pick(entry, ctx, scan)
    selections = {}
    for label, candidate in (("live_pick", base), ("shadow_pick", alternative)):
        if candidate is None:
            selections[label] = {"status": "no_eligible_candidate"}
            continue
        strikes = [candidate.lower_strike, candidate.center_strike, candidate.upper_strike]
        cap = min(live_debit_cap, ctx.config.strategy.max_cost_per_width[candidate.wing_width])
        path = quote_path(evidence["collector_quotes"], strikes)
        selections[label] = {
            "strikes": strikes, "mark_at_decision": candidate.cost,
            "decision_ask": attempt["ask"] if label == "live_pick" or candidate == base else None,
            "reward_risk_at_decision": candidate.reward_risk,
            "scenario_payoff_score": rule.score(entry, candidate),
            "modeled_debit_cap": cap, "collector_path": path,
            "collector_ask_replay": evaluate_path(path, evidence, cap),
        }
    return {
        **header, "candidate_scan_time": evidence["scan_time"],
        "collector_model": "first complete post-scan natural ask, up to two minutes; "
        "require the debit cap; configured trailer on collector marks, "
        "natural bid at the exit signal must meet the live minimum credit",
        "decision_chain_time": attempt["chain_fetched_at"], "candidate_count": len(pool),
        "spot": entry.spot, "vix": entry.vix, "actual_live_trade": evidence["trade"], **selections,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    source = modes.add_parser("capture")
    source.add_argument("date", type=dt.date.fromisoformat)
    run = modes.add_parser("run")
    run.add_argument("date", type=dt.date.fromisoformat)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--from-capture", type=Path, help="reuse an already saved evidence.json")
    run.add_argument("--live-debit-cap", type=float, default=4.0)
    args = parser.parse_args()
    if args.mode == "capture":
        print(json.dumps(asyncio.run(capture(args.date)), default=json_value))
        return
    if not math.isfinite(args.live_debit_cap) or args.live_debit_cap <= 0:
        parser.error("--live-debit-cap must be finite and positive")
    args.out.mkdir(parents=True)
    remote = shlex.join([
        "docker", "exec", "-i", "butterfly_spx_app", "python", "-", "capture", str(args.date),
    ])
    raw = args.from_capture.read_bytes() if args.from_capture else subprocess.check_output(
        ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "billy@helios", remote],
        input=Path(__file__).read_bytes(), timeout=45,
    )
    evidence = json.loads(raw)
    if evidence["date"] != str(args.date):
        raise ValueError("Evidence date does not match the requested session")
    (args.out / "evidence.json").write_bytes(raw)
    result = report(evidence, args.live_debit_cap)
    result["evidence_sha256"] = hashlib.sha256(raw).hexdigest()
    (args.out / "report.json").write_text(json.dumps(result, indent=2) + "\n")
    print(args.out / "report.json")


if __name__ == "__main__":
    main()
