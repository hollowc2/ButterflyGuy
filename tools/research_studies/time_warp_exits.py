"""Exploratory (post hoc, unregistered): Time-Warp-specific early profit-taking rules.

Reuses run-01's exact fills (sessions.jsonl) and re-reads expiry-day quotes. The rule family
is fixed in this file before any of its results were computed. Every rule is reported, split
into 2020-2022 and 2023-2026; none is selected. Each fly is managed independently; exits pay
the closing natural plus stress and fees exactly as in run-01. Unfilled exit quotes within
EXIT_WAIT minutes are unresolved.

Rules (per fly):
- hold: settle (reference, equals run-01 hold).
- close@T: close at T in {09:45, 10:00, 12:00}.
- ifprofit@T: at T in {09:45, 10:00}, close if the closing natural credit exceeds the debit;
  otherwise hold to settlement ("woke up in profit, closed").
- target+X: close at the first minute the closing natural credit >= debit x (1 + X),
  X in {0.5, 1.0, 2.0}; otherwise hold ("+50% of risk, get very interested").
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

_spec = importlib.util.spec_from_file_location(
    "time_warp", Path(__file__).with_name("time_warp.py")
)
tw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tw)

TIMES = ("09:45", "10:00", "12:00")
IFPROFIT = ("09:45", "10:00")
TARGETS = (0.5, 1.0, 2.0)
RULES = (
    ["hold"]
    + [f"close@{t}" for t in TIMES]
    + [f"ifprofit@{t}" for t in IFPROFIT]
    + [f"target+{x:g}" for x in TARGETS]
)


def first_fill(m: pd.DataFrame, t: pd.Timestamp, last_fill: pd.Timestamp) -> pd.Series | None:
    w = m.loc[(m.index >= t) & (m.index <= min(t + pd.Timedelta(minutes=tw.EXIT_WAIT), last_fill))]
    ok = w.loc[w.close.notna()]
    return None if ok.empty else ok.iloc[0]


def outcomes(m: pd.DataFrame, debit: float, day: str, close_ts: pd.Timestamp) -> dict:
    last_fill = close_ts - pd.Timedelta(minutes=1)

    def traded(x: pd.Series) -> dict:
        return {
            "status": "completed",
            "how": "trail",
            "credit": float(x.close),
            "exit_mid": float(x.mark),
        }

    hold = {"status": "completed", "how": "settlement"}
    out = {"hold": hold}
    for t in TIMES:
        ts = tw.ts(day, t)
        if ts > last_fill:
            out[f"close@{t}"] = hold  # early-close expiry: 12:00 still before 13:00, so rare
            continue
        x = first_fill(m, ts, last_fill)
        out[f"close@{t}"] = traded(x) if x is not None else {"status": "unresolved"}
        if t in IFPROFIT:
            out[f"ifprofit@{t}"] = (
                {"status": "unresolved"} if x is None else traded(x) if x.close > debit else hold
            )
    for k in TARGETS:
        hit = m.loc[(m.index <= last_fill) & (m.close >= debit * (1 + k))]
        out[f"target+{k:g}"] = traded(hit.iloc[0]) if len(hit) else hold
    return out


def job(rec: dict) -> list[dict]:
    if rec["status"] != "entered":
        return []
    day, exp = rec["date"], rec["expiration"]
    archive = Path(rec["_archive"])
    f = tw.load(archive / f"spxw_0dte/quote_1m/{exp[:4]}/{exp}.parquet")
    close_ts = tw.ts(exp, "13:00" if rec["expiry_early_close"] else "16:00")
    session = f.loc[(f.timestamp > tw.ts(exp, "09:30")) & (f.timestamp < close_ts)]
    grid = pd.date_range(tw.ts(exp, "09:31"), close_ts - pd.Timedelta(minutes=1), freq="1min")
    rows = []
    for side in ("tw_call", "tw_put"):
        v = rec["plan"][side]
        if v["status"] != "filled":
            continue
        m = tw.fly_minutes(session, v["right"], v["body"]).reindex(grid)
        early = m.loc[m.index <= tw.ts(exp, "10:00")]
        diag = {
            "profit_by_1000": bool((early.close > v["natural"]).any()),
            "max_credit_by_1000": float(early.close.max()) if early.close.notna().any() else None,
        }
        for rule, o in outcomes(m, v["natural"], exp, close_ts).items():
            p = tw.fly_pnl(v, o, rec["settlement"], v["body"])
            rows.append(
                {
                    "date": day,
                    "side": side,
                    "rule": rule,
                    "debit": v["natural"] * 100,
                    "debit_mid": v["entry_mid"] * 100,
                    "resolved": o["status"] == "completed",
                    "early_exit": o.get("how") == "trail",
                    **diag,
                    **p,
                }
            )
    return rows


def summarize(fly: pd.DataFrame) -> dict:
    # Session level: sum sides; a session is resolved only if all its flies are.
    s = (
        fly.groupby(["rule", "date"])
        .agg(
            pnl=("pnl", lambda x: x.sum(min_count=len(x))),
            pnl_mid=("pnl_mid", lambda x: x.sum(min_count=len(x))),
            debit=("debit", "sum"),
            debit_mid=("debit_mid", "sum"),
            resolved=("resolved", "all"),
            early=("early_exit", "any"),
        )
        .reset_index()
    )
    s["period"] = np.where(s.date < "2023-01-01", "2020-2022", "2023-2026")
    out = {}
    for rule, g in s.groupby("rule"):
        d = g.loc[g.resolved].sort_values("date")
        r = {
            "sessions": len(g),
            "completion": float(g.resolved.mean()),
            "early_exit_share": float(d.early.mean()),
        }
        for col, deb in (("pnl", "debit"), ("pnl_mid", "debit_mid")):
            eq = np.r_[0.0, d[col].cumsum()]
            r[col] = {
                "net": float(d[col].sum()),
                "per_debit": float(d[col].sum() / d[deb].sum()),
                "win": float((d[col] > 0).mean()),
                "max_dd": float((np.maximum.accumulate(eq) - eq).max()),
                "net_ex_top5": float(d[col].sum() - d[col].nlargest(5).sum()),
                "by_period": {p: float(x[col].sum()) for p, x in d.groupby("period")},
            }
        out[rule] = r
    f = fly.loc[fly.rule == "hold"]
    out["_diagnostic"] = {
        "fly_lots": len(f),
        "share_in_profit_at_natural_by_1000": float(f.profit_by_1000.mean()),
    }
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--data-root", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    archive = str(a.data_root / "data/thetadata")
    recs = [json.loads(x) | {"_archive": archive} for x in (a.run / "sessions.jsonl").open()]
    with ProcessPoolExecutor(a.workers) as pool:
        rows = [r for rs in pool.map(job, recs, chunksize=4) for r in rs]
    fly = pd.DataFrame(rows)
    a.out.mkdir(parents=True, exist_ok=True)
    fly.to_csv(a.out / "fly-exits.csv", index=False)
    summary = {"label": "EXPLORATORY post hoc, unregistered; all rules reported", "rules": RULES}
    summary |= summarize(fly)
    (a.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({"rows": len(fly)}))


if __name__ == "__main__":
    main()
