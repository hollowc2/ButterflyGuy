"""Independent re-derivation of a seeded sample of Time Warp fly-lots from raw files.

Deliberately does not import time_warp.py: it re-reads the raw ThetaData parquet and the Cboe
close file and recomputes entry natural/mid, arming, trail signal, exit credit, settlement
value and conservative P&L for each sampled fly, then compares with the run's sessions.jsonl.
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

import pandas as pd

FEE, STRESS, W = 4 * 1.22, 0.05, 20.0
GIVE = (("10:30", 0.75), ("12:00", 0.50), ("23:59", 0.30))


def leg_rows(path: Path, right: str, body: float) -> pd.DataFrame:
    f = pd.read_parquet(path)
    return f.loc[(f.right == right) & f.strike.isin([body - W, body, body + W])]


def natural_open(r: pd.DataFrame, body: float) -> tuple[float, float]:
    lo, mid_, hi = (r.set_index("strike").loc[k] for k in (body - W, body, body + W))
    nat = lo.ask + hi.ask - 2 * mid_.bid
    mark = (lo.bid + lo.ask + hi.bid + hi.ask) / 2 - (mid_.bid + mid_.ask)
    return float(nat), float(mark)


def check(rec: dict, key: str, v: dict, root: Path, closes: dict) -> dict:
    day, exp, right, body = rec["date"], rec["expiration"], v["right"], v["body"]
    arch = root / "data/thetadata"
    e = leg_rows(arch / f"spxw_1dte/quote_1m/{day[:4]}/{day}.parquet", right, body)
    e = e.loc[e.timestamp == pd.Timestamp(f"{day} 15:46", tz="America/New_York")]
    nat, mid = natural_open(e, body)
    x = leg_rows(arch / f"spxw_0dte/quote_1m/{exp[:4]}/{exp}.parquet", right, body)
    close_hhmm = "13:00" if rec["expiry_early_close"] else "16:00"
    x = x.loc[
        (x.timestamp > pd.Timestamp(f"{exp} 09:30", tz="America/New_York"))
        & (x.timestamp < pd.Timestamp(f"{exp} {close_hhmm}", tz="America/New_York"))
    ]
    sign = {body - W: 1, body: -2, body + W: 1}
    x = x.assign(q=x.strike.map(sign))
    ok = (x.bid >= 0) & (x.bid <= x.ask) & (x.ask > 0)
    marks = (
        x.assign(m=x.q * (x.bid + x.ask) / 2, ok=ok)
        .groupby("timestamp")
        .agg(m=("m", "sum"), ok=("ok", "all"), n=("m", "size"))
    )
    marks = marks.loc[marks.ok & (marks.n == 3), "m"]
    last_signal = pd.Timestamp(f"{exp} {close_hhmm}", tz="America/New_York") - pd.Timedelta("2min")
    armed = signal = None
    peak = None
    for t, m in marks.loc[marks.index <= last_signal].items():
        if armed is None and m >= nat * 1.75:
            armed = t
        if armed is None:
            continue
        peak = m if peak is None else max(peak, m)
        g = next(g for edge, g in GIVE if t.strftime("%H:%M") < edge)
        if m <= peak - g * (peak - nat):
            signal = t
            break
    settle = float(closes[exp])
    payoff = max(W - abs(settle - body), 0.0)
    out = {
        "date": day,
        "fly": key,
        "natural": (nat, v["natural"]),
        "entry_mid": (mid, v["entry_mid"]),
        "armed_at": (armed.isoformat() if armed is not None else None, v["trail"].get("armed_at")),
        "signal_at": (
            signal.isoformat() if signal is not None else None,
            v["trail"].get("signal_at"),
        ),
        "hold_pnl": ((payoff - nat - STRESS) * 100 - FEE, v["hold"]["pnl"]),
    }
    if v["trail"].get("how") == "trail":
        t = pd.Timestamp(v["trail"]["exit_at"])
        r = x.loc[x.timestamp == t].set_index("strike")
        credit = r.loc[body - W].bid + r.loc[body + W].bid - 2 * r.loc[body].ask
        out["exit_credit"] = (float(credit), v["trail"]["credit"])
        out["trail_pnl"] = ((credit - nat - 2 * STRESS) * 100 - 2 * FEE, v["trail"]["pnl"])
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--data-root", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--n", type=int, default=60)
    a = p.parse_args()
    daily = pd.read_csv(
        a.data_root
        / "reports/thetadata_completion/2026-10-01/thetadata-daily"
        / "SPX_778e5f33f32685473b8e2a1cf5c3ab18286589e310ab7140dd014d65241c3e07.csv"
    )
    closes = dict(
        zip(pd.to_datetime(daily.DATE, format="%m/%d/%Y").dt.strftime("%Y-%m-%d"), daily.SPX)
    )
    recs = [json.loads(line) for line in (a.run / "sessions.jsonl").open()]
    lots = [
        (r, k, v)
        for r in recs
        if r["status"] == "entered"
        for k, v in r["plan"].items()
        if v["status"] == "filled" and v["trail"]["status"] == "completed"
    ]
    rng = random.Random(20261207)
    sample = rng.sample(lots, a.n)
    # Always include trail exits so the exit-credit path is exercised.
    sample += rng.sample([s for s in lots if s[2]["trail"].get("how") == "trail"], a.n // 2)
    rows = [check(r, k, v, a.data_root, closes) for r, k, v in sample]
    mismatches = []
    for row in rows:
        for field, val in row.items():
            if isinstance(val, tuple):
                mine, theirs = val
                same = (
                    mine == theirs
                    if not isinstance(mine, float)
                    else theirs is not None and abs(mine - theirs) < 1e-6
                )
                if not same:
                    mismatches.append({"date": row["date"], "fly": row["fly"], field: val})
    a.out.parent.mkdir(parents=True, exist_ok=True)
    result = {"checked": len(rows), "mismatches": mismatches, "rows": rows}
    a.out.write_text(json.dumps(result, indent=2, default=str) + "\n")
    print(json.dumps({"checked": len(rows), "mismatches": len(mismatches)}))
    for m in mismatches[:10]:
        print(m)


if __name__ == "__main__":
    main()
