"""Data-quality diagnostics for Time Warp run-01 (exploratory, read-only, no new strategy rule).

Answers "is the data the problem?" for the hold-to-settlement arm, which depends only on the
15:46 1DTE NBBO and the official Cboe close: entry half-spread and sizes, payout per $ of entry
mid (with a session bootstrap), minute-to-minute noise of the entry mid, and the official close
against the expiry day's last-minute parity forward. Linux fork start method assumed.
"""

import argparse
import importlib.util
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ARCH = RUN = None  # set in main() before the fork
spec = importlib.util.spec_from_file_location("tw", HERE / "time_warp.py")
tw = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(HERE))
spec.loader.exec_module(tw)


def fly_mid(snap, right, body):
    try:
        lo, mid, hi = (snap.loc[(right, k)] for k in (body - 20, body, body + 20))
    except KeyError:
        return np.nan
    return (lo.bid + lo.ask + hi.bid + hi.ask) / 2 - (mid.bid + mid.ask)


def job(rec):
    day, exp = rec["date"], rec["expiration"]
    out = {"date": day, "exp": exp, "settle": rec["settlement"]}
    f1 = tw.load(
        ARCH / f"spxw_1dte/quote_1m/{day[:4]}/{day}.parquet",
        ("15:44", "15:45", "15:46", "15:47", "15:48"),
    )
    for side in ("tw_call", "tw_put"):
        v = rec["plan"][side]
        if v["status"] != "filled":
            continue
        out[side] = {
            t: fly_mid(tw.snap_at(f1, day, t), v["right"], v["body"])
            for t in ("15:44", "15:45", "15:46", "15:47", "15:48")
        }
    last = "12:59" if rec["expiry_early_close"] else "15:59"
    f0 = tw.load(ARCH / f"spxw_0dte/quote_1m/{exp[:4]}/{exp}.parquet", (last,))
    p = tw.eod.proxy(tw.snap_at(f0, exp, last))
    out["fwd_last"] = p["forward"] if p else None
    return out


def main():
    global ARCH, RUN
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True, help="run-01 directory")
    p.add_argument("--data-root", type=Path, required=True)
    a = p.parse_args()
    ARCH, RUN = a.data_root / "data/thetadata", a.run / "sessions.jsonl"
    recs = [json.loads(x) for x in RUN.open()]
    recs = [r for r in recs if r["status"] == "entered"]
    rows = []
    for r in recs:
        for side in ("tw_call", "tw_put"):
            v = r["plan"][side]
            if v["status"] != "filled":
                continue
            legs = v["entry_legs"]
            rows.append(
                {
                    "date": r["date"],
                    "year": r["date"][:4],
                    "side": side,
                    "nat": v["natural"],
                    "mid": v["entry_mid"],
                    "leg_spread_sum": sum(abs(q) * (a - b) for _, q, b, a, _, _ in legs),
                    "min_size": min(min(bs, as_) for _, _, _, _, bs, as_ in legs),
                    "zero_bid_leg": any(b == 0 for _, _, b, _, _, _ in legs),
                    "settle_value": v["hold"]["settle_value"],
                }
            )
    d = pd.DataFrame(rows)
    d["half"] = d.nat - d.mid
    res = {"fly_lots": len(d)}
    res["entry_mid_median"] = d.mid.median()
    res["natural_minus_mid_median"] = d.half.median()
    res["natural_minus_mid_pct_of_mid_median"] = (d.half / d.mid).median()
    res["share_min_displayed_size_lt_10"] = float((d.min_size < 10).mean())
    res["share_with_zero_bid_leg"] = float(d.zero_bid_leg.mean())
    res["payout_per_mid_all"] = d.settle_value.sum() / d.mid.sum()
    res["payout_per_natural_all"] = d.settle_value.sum() / d.nat.sum()
    res["payout_per_mid_by_year"] = (
        (d.groupby("year").settle_value.sum() / d.groupby("year").mid.sum()).round(3).to_dict()
    )
    res["payout_per_mid_by_side"] = (
        (d.groupby("side").settle_value.sum() / d.groupby("side").mid.sum()).round(3).to_dict()
    )
    res["half_spread_by_year"] = d.groupby("year").half.median().round(3).to_dict()
    # bootstrap CI on payout/mid by session
    rng = np.random.default_rng(1)
    s = d.groupby("date")[["settle_value", "mid"]].sum().values
    bs = [
        s[i, 0].sum() / s[i, 1].sum()
        for i in (rng.integers(0, len(s), len(s)) for _ in range(2000))
    ]
    res["payout_per_mid_ci90"] = [float(np.quantile(bs, 0.05)), float(np.quantile(bs, 0.95))]

    with ProcessPoolExecutor(8) as pool:
        raw = list(pool.map(job, recs, chunksize=8))
    gaps, jumps = [], []
    for o in raw:
        if o["fwd_last"] is not None:
            gaps.append(o["settle"] - o["fwd_last"])
        for side in ("tw_call", "tw_put"):
            if side in o:
                m = o[side]
                jumps.append(
                    {
                        "d45": m["15:46"] - m["15:45"],
                        "d47": m["15:47"] - m["15:46"],
                        "mean_neighbors": np.nanmean(
                            [m[t] for t in ("15:44", "15:45", "15:47", "15:48")]
                        )
                        - m["15:46"],
                    }
                )
    g = np.array(gaps)
    res["settle_minus_last_minute_forward"] = {
        "n": len(g),
        "median": float(np.median(g)),
        "abs_p95": float(np.quantile(abs(g), 0.95)),
        "abs_max": float(abs(g).max()),
        "share_abs_gt_2": float((abs(g) > 2).mean()),
    }
    j = pd.DataFrame(jumps)
    res["entry_mid_minute_noise"] = {
        "abs_change_15:45_to_15:46_median": float(j.d45.abs().median()),
        "abs_change_15:46_to_15:47_median": float(j.d47.abs().median()),
        "neighbors_mean_minus_1546_mean": float(j.mean_neighbors.mean()),
    }
    print(json.dumps(res, indent=1, default=float))


if __name__ == "__main__":
    main()
