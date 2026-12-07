"""SPXW "Time Warp" (1DTE call fly above + put fly below) retrospective replay; research only.

Two subcommands:
- `audit`: coverage of 1DTE entry quotes, expiry-day 0DTE quotes and official settlement.
  It reads entry prices for candidate selection and counts expiry-day quote coverage; it never
  computes a trade outcome.
- `run`: the registered replay (see docs/research/spx-time-warp-2026-12-07/SPEC.md). It refuses
  to run unless the frozen spec hash matches.

No runtime imports, configuration, services or credentials are touched. Quote grids establish
observation availability, not executable complex-order fills.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from butterfly_guy.research.event_calendar import EventCalendar

ROOT = Path(__file__).resolve().parents[2]
SPEC_DOC = ROOT / "docs/research/spx-time-warp-2026-12-07/SPEC.md"
REGISTERED_SPEC_SHA256 = "a9d85b0bf470460c72ff3c864ab2f8e78056b1912a88b7d2720adec1c94803cb"
_eod_spec = importlib.util.spec_from_file_location(
    "one_dte_eod", Path(__file__).with_name("one_dte_eod.py")
)
eod = importlib.util.module_from_spec(_eod_spec)
_eod_spec.loader.exec_module(eod)
sha, write_json, valid, proxy, ts, next_session, payoff = (
    eod.sha,
    eod.write_json,
    eod.valid,
    eod.proxy,
    eod.ts,
    eod.next_session,
    eod.payoff,
)

DAILY_DIR = Path("reports/thetadata_completion/2026-10-01/thetadata-daily")
SPX_DAILY = DAILY_DIR / "SPX_778e5f33f32685473b8e2a1cf5c3ab18286589e310ab7140dd014d65241c3e07.csv"
VIX_DAILY = DAILY_DIR / "VIX_bf94230bd444c887014019d66274f6e6018558437959944d300242ea82dc00d3.csv"
# Market-events calendar starts 2022-11; earlier scheduled 13:00 ET closes (NYSE/Cboe schedule).
EARLY_CLOSE_EXTRA = {"2020-11-27", "2020-12-24", "2021-11-26"}

WIDTH = 20.0
TW_RATIO = 0.05  # each side: debit / (width - debit)
SINGLE_RATIO = 0.10  # same-budget single fly: Ernie's ordinary single-fly rule
BAND = 0.5  # selection accepts mid ratio within target x (1 +/- BAND)
CAP = 1.5  # entry limit: natural ratio <= target x CAP
SIGNAL_REF = "09:35"
DECISION = "15:45"
ENTRY = "15:46"
FEE_PER_CONTRACT = 1.22  # configs/config.yaml paper_commission_per_contract (2026-12-02 live bill)
FLY_FEE = 4 * FEE_PER_CONTRACT
STRESS = 0.05  # adverse points per fly per traded transaction
STRESS_HIGH = 0.20
EXIT_WAIT = 3  # minutes to find a valid closing quote after a trail signal
ARM = 0.75  # management starts once open profit reaches 75% of the debit ("on touch")
# Trail give-back of peak open profit by expiry-day time (ET), from the 2026-12-07 stream:
# morning 75%, mid-morning 50%, past noon 30%.
TRAIL = (("10:30", 0.75), ("12:00", 0.50), ("23:59", 0.30))


def ratio(debit: float) -> float:
    return debit / (WIDTH - debit)


def max_debit(r: float) -> float:
    """Debit whose ratio to max profit (width - debit) equals r."""
    return WIDTH * r / (1 + r)


def legs(right: str, body: float) -> list[tuple[float, int]]:
    return [(body - WIDTH, 1), (body, -2), (body + WIDTH, 1)]


def otm(right: str, body: float, forward: float) -> bool:
    """Every strike on the out-of-the-money side of the forward proxy."""
    return body - WIDTH >= forward if right == "CALL" else body + WIDTH <= forward


def price(q: pd.DataFrame, right: str, body: float, *, side: str) -> dict | None:
    """side: 'mid' (two-sided valid), 'open' (pay asks, sell body bids), 'close' (reverse)."""
    out = {"mid": 0.0, "px": 0.0, "legs": []}
    for strike, qty in legs(right, body):
        key = (right, strike)
        if key not in q.index:
            return None
        row = q.loc[key]
        if side == "mid":
            ok = valid(row)
        else:
            buy = (qty > 0) == (side == "open")
            ok = valid(row, buy=buy, size=abs(qty))
        if not ok:
            return None
        mid = (row.bid + row.ask) / 2
        out["mid"] += qty * mid
        if side != "mid":
            out["px"] += qty * (row.ask if (qty > 0) == (side == "open") else row.bid)
        out["legs"].append(
            [strike, qty, float(row.bid), float(row.ask), int(row.bid_size), int(row.ask_size)]
        )
    return out


def select(q: pd.DataFrame, right: str, forward: float, target: float) -> dict | None:
    """OTM 20-wide fly whose decision-time mid ratio is closest to target; farther OTM on ties."""
    strikes = sorted(set(q.loc[right].index)) if right in q.index.get_level_values(0) else []
    best = None
    for body in strikes:
        if body % 5 or not otm(right, body, forward):
            continue
        p = price(q, right, body, side="mid")
        if p is None or not 0 < p["mid"] < WIDTH:
            continue
        r = ratio(p["mid"])
        distance = abs(body - forward)
        key = (abs(r - target), -distance)
        if best is None or key < best[0]:
            best = (key, {"body": body, "mid": p["mid"], "ratio": r, "distance": distance})
    if best is None or abs(best[1]["ratio"] - target) > BAND * target:
        return None
    return best[1]


def load(path: Path, times: tuple[str, ...] | None = None) -> pd.DataFrame | None:
    if not path.exists():
        return None
    cols = ["symbol", "expiration", "strike", "right", "timestamp", "bid", "ask"]
    f = pd.read_parquet(path, columns=cols + ["bid_size", "ask_size"])
    if times is not None:
        day = path.stem
        f = f.loc[f.timestamp.isin([ts(day, t) for t in times])]
    if len(f) and set(f.symbol) != {"SPXW"}:
        raise ValueError(f"wrong root in {path}")
    if f.duplicated(["timestamp", "right", "strike"]).any():
        raise ValueError(f"duplicate contract snapshots in {path}")
    return f


def snap_at(f: pd.DataFrame, day: str, time: str) -> pd.DataFrame:
    return f.loc[f.timestamp == ts(day, time)].set_index(["right", "strike"]).sort_index()


def minute_forwards(f: pd.DataFrame) -> pd.Series:
    """Per-minute zero-carry parity forward, same rule as one_dte_eod.proxy, vectorised."""
    ok = (
        np.isfinite(f.bid)
        & np.isfinite(f.ask)
        & (f.bid >= 0)
        & (f.bid <= f.ask)
        & (f.ask > 0)
        & (f.bid_size >= 1)
        & (f.ask_size >= 1)
    )
    g = f.loc[ok].assign(mid=lambda x: (x.bid + x.ask) / 2)
    w = g.pivot_table(index=["timestamp", "strike"], columns="right", values="mid").dropna()
    if w.empty:
        return pd.Series(dtype=float)
    w = w.assign(straddle=w.CALL + w.PUT, fwd=w.index.get_level_values("strike") + w.CALL - w.PUT)
    w = w.sort_values("straddle").groupby(level="timestamp").head(5)
    agg = w.groupby(level="timestamp").fwd.agg(["median", "min", "max", "count"])
    agg = agg.loc[(agg["count"] >= 3) & (agg["max"] - agg["min"] <= 2)]
    return agg["median"]


def fly_minutes(f: pd.DataFrame, right: str, body: float) -> pd.DataFrame:
    """Per-minute mid mark and closing natural credit for one fly (NaN when invalid)."""
    out = None
    for strike, qty in legs(right, body):
        r = f.loc[(f.right == right) & (f.strike == strike)].set_index("timestamp")
        two = (r.bid >= 0) & (r.bid <= r.ask) & (r.ask > 0) & np.isfinite(r.bid)
        mid = ((r.bid + r.ask) / 2).where(two)
        # A long wing bid at 0 is sold for nothing (needs no displayed size).
        size_ok = ((r.bid_size >= qty) | (r.bid == 0)) if qty > 0 else (r.ask_size >= -qty)
        close = (r.bid if qty > 0 else r.ask).where(two & size_ok)
        part = pd.DataFrame({"mark": qty * mid, "close": qty * close})
        out = part if out is None else out.add(part)  # missing timestamps -> NaN
    return out.sort_index()


def trail_giveback(t: pd.Timestamp) -> float:
    hhmm = t.strftime("%H:%M")
    return next(g for edge, g in TRAIL if hhmm < edge)


def calendar(data_root: Path) -> dict:
    spx = pd.read_csv(data_root / SPX_DAILY)
    spx["date"] = pd.to_datetime(spx.DATE, format="%m/%d/%Y").dt.strftime("%Y-%m-%d")
    vix = pd.read_csv(data_root / VIX_DAILY)
    vix["date"] = pd.to_datetime(vix.DATE, format="%m/%d/%Y").dt.strftime("%Y-%m-%d")
    cal = EventCalendar()
    early = {e.event_date.isoformat() for e in cal.events if e.event_type == "EARLY_CLOSE"}
    return {
        "closes": dict(zip(spx.date, spx.SPX)),
        "sessions": sorted(spx.date),
        "vix": dict(zip(vix.date, vix.CLOSE)),
        "early": early | EARLY_CLOSE_EXTRA,
        "calendar_path": cal.path,
    }


def prior_vix(day: str, vix: dict) -> float | None:
    earlier = [d for d in vix if d < day]
    return float(vix[max(earlier)]) if earlier else None


def catalog(archive: Path) -> dict[str, str]:
    rows = [json.loads(line) for line in (archive / "catalog.jsonl").read_text().splitlines()]
    return {
        r["date"]: r["expiration"]
        for r in rows
        if r["set"] == "spxw_1dte" and r["kind"] == "quote_1m" and r["status"] == "ok"
    }


def entry_plan(q_dec: pd.DataFrame, q_ent: pd.DataFrame, forward: float) -> dict:
    """Decision-time selection and entry-minute fill test for the four candidate flies."""
    plan = {}
    for name, right, target in (
        ("tw_call", "CALL", TW_RATIO),
        ("tw_put", "PUT", TW_RATIO),
        ("single_call", "CALL", SINGLE_RATIO),
        ("single_put", "PUT", SINGLE_RATIO),
    ):
        pick = select(q_dec, right, forward, target)
        if pick is None:
            plan[name] = {"right": right, "status": "no_candidate"}
            continue
        fill = price(q_ent, right, pick["body"], side="open")
        mid = price(q_ent, right, pick["body"], side="mid")
        base = {"right": right, "target": target} | pick
        if fill is None:
            plan[name] = base | {"status": "no_fill_quote"}
        elif not 0 < fill["px"] <= max_debit(target * CAP):
            plan[name] = base | {"status": "no_fill_limit", "natural": fill["px"]}
        else:
            plan[name] = base | {
                "status": "filled",
                "natural": fill["px"],
                "entry_mid": mid["mid"] if mid else fill["mid"],
                "entry_legs": fill["legs"],
            }
    return plan


def eligibility(day: str, expiry: str, cal: dict) -> str | None:
    if not next_session(day, expiry, cal["sessions"]):
        return "excluded_not_next_session"
    if day in cal["early"]:
        return "excluded_entry_early_close"
    if expiry not in cal["closes"]:
        return "unresolved_no_settlement"
    return None


# ---------------------------------------------------------------- audit


def audit_job(arg: tuple) -> dict:
    day, expiry, archive, cal = arg
    a = {
        "date": day,
        "expiration": expiry,
        "weekday": dt.date.fromisoformat(day).strftime("%a"),
        "calendar_days": (dt.date.fromisoformat(expiry) - dt.date.fromisoformat(day)).days,
        "expiry_early_close": expiry in cal["early"],
        "prior_vix": prior_vix(day, cal["vix"]),
    }
    reason = eligibility(day, expiry, cal)
    if reason and reason != "unresolved_no_settlement":
        return a | {"status": reason}
    a["settlement_present"] = expiry in cal["closes"]
    ent = load(archive / f"spxw_1dte/quote_1m/{day[:4]}/{day}.parquet", (DECISION, ENTRY))
    if ent is None or ent.empty:
        return a | {"status": "missing_entry_file"}
    if set(ent.expiration.astype(str)) != {expiry}:
        return a | {"status": "wrong_entry_expiration"}
    q_dec, q_ent = snap_at(ent, day, DECISION), snap_at(ent, day, ENTRY)
    a["entry_minutes_present"] = [t for t, q in ((DECISION, q_dec), (ENTRY, q_ent)) if len(q)]
    fwd = proxy(q_dec) if len(q_dec) else None
    if fwd is None:
        return a | {"status": "missing_decision_forward"}
    a["forward"] = fwd["forward"]
    plan = entry_plan(q_dec, q_ent, fwd["forward"])
    a["plan"] = {
        k: {
            x: v[x]
            for x in ("status", "body", "ratio", "distance", "natural", "entry_legs")
            if x in v
        }
        for k, v in plan.items()
    }
    exp_path = archive / f"spxw_0dte/quote_1m/{expiry[:4]}/{expiry}.parquet"
    exp = load(exp_path)
    if exp is None or exp.empty:
        return a | {"status": "missing_expiry_file"}
    close = "13:00" if expiry in cal["early"] else "16:00"
    session = exp.loc[(exp.timestamp > ts(expiry, "09:30")) & (exp.timestamp < ts(expiry, close))]
    grid = pd.date_range(
        ts(expiry, "09:31"), ts(expiry, close) - pd.Timedelta(minutes=1), freq="1min"
    )
    a["expiry_grid_minutes"] = len(grid)
    a["expiry_minutes_present"] = int(session.timestamp.nunique())
    a["expiry_forward_minutes"] = int(len(minute_forwards(session)))
    for k, v in plan.items():
        if v["status"] != "filled":
            continue
        m = fly_minutes(session, v["right"], v["body"]).reindex(grid)
        a["plan"][k]["mark_minutes"] = int(m.mark.notna().sum())
        a["plan"][k]["close_minutes"] = int(m.close.notna().sum())
    a["status"] = "audited" if a["settlement_present"] else "unresolved_no_settlement"
    return a


def audit(out: Path, data_root: Path, workers: int) -> None:
    out.mkdir(parents=True, exist_ok=True)
    archive = data_root / "data/thetadata"
    cal = calendar(data_root)
    jobs = [(d, e, archive, cal) for d, e in sorted(catalog(archive).items())]
    with ProcessPoolExecutor(workers) as pool:
        rows = list(pool.map(audit_job, jobs, chunksize=4))
    pd.DataFrame(rows).to_json(out / "coverage.jsonl", orient="records", lines=True)
    write_json(
        out / "coverage-manifest.json",
        {
            "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "command": " ".join(sys.argv),
            "git_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            "git_status": subprocess.check_output(["git", "status", "--short"], text=True),
            "inputs": {
                str(p): sha(p)
                for p in (
                    Path(__file__).resolve(),
                    Path(eod.__file__).resolve(),
                    data_root / SPX_DAILY,
                    data_root / VIX_DAILY,
                    cal["calendar_path"],
                    archive / "catalog.jsonl",
                )
            },
            "entries": len(rows),
        },
    )
    print(json.dumps(pd.Series([r["status"] for r in rows]).value_counts().to_dict()))


# ---------------------------------------------------------------- replay


def simulate(m: pd.DataFrame, debit: float, close_ts: pd.Timestamp) -> dict:
    """Independent trail for one fly on 1-minute mid marks; otherwise held to settlement.

    Touch: the mark first reaches debit * (1 + ARM). From then the peak mark is tracked and
    the trail fires when mark <= peak - g(t) * (peak - debit). The fill is the closing
    natural credit at the first valid minute within EXIT_WAIT minutes after the signal and
    before the close. No valid quote there: unresolved (never a silent settlement fallback).
    """
    armed_at, peak = None, None
    last_signal = close_ts - pd.Timedelta(minutes=2)
    last_fill = close_ts - pd.Timedelta(minutes=1)
    for t, mark in m.mark.loc[m.index <= last_signal].items():
        if not np.isfinite(mark):
            continue
        if armed_at is None:
            if mark < debit * (1 + ARM):
                continue
            armed_at = t
        peak = mark if peak is None else max(peak, mark)
        if mark > peak - trail_giveback(t) * (peak - debit):
            continue
        window = m.loc[
            (m.index > t) & (m.index <= min(t + pd.Timedelta(minutes=EXIT_WAIT), last_fill))
        ]
        ok = window.loc[window.close.notna()]
        base = {"armed_at": armed_at.isoformat(), "signal_at": t.isoformat(), "peak": float(peak)}
        if ok.empty:
            return base | {"status": "unresolved_exit_quote"}
        return base | {
            "status": "completed",
            "how": "trail",
            "exit_at": ok.index[0].isoformat(),
            "credit": float(ok.close.iloc[0]),
            "exit_mid": float(ok.mark.iloc[0]),
        }
    return {
        "status": "completed",
        "how": "settlement",
        "armed_at": armed_at.isoformat() if armed_at is not None else None,
        "peak": float(peak) if peak is not None else None,
    }


def fly_pnl(fill: dict, out: dict, settle: float, body: float) -> dict:
    """Dollar P&L of one fly-lot under conservative, high-stress and midpoint pricing."""
    if out["status"] != "completed":
        return {"pnl": None, "pnl_high": None, "pnl_mid": None}
    if out["how"] == "settlement":
        value = max(WIDTH - abs(settle - body), 0.0)
        credit, credit_mid, tx = value, value, 1
    else:
        credit, credit_mid, tx = out["credit"], out["exit_mid"], 2
    fees = tx * FLY_FEE

    def pnl(entry: float, exit_: float | None, stress: float) -> float | None:
        return None if exit_ is None else (exit_ - entry - tx * stress) * 100 - fees

    return {
        "pnl": pnl(fill["natural"], credit, STRESS),
        "pnl_high": pnl(fill["natural"], credit, STRESS_HIGH),
        "pnl_mid": pnl(fill["entry_mid"], credit_mid, 0.0),
        "settle_value": max(WIDTH - abs(settle - body), 0.0),
    }


def session_job(arg: tuple) -> dict:
    day, expiry, archive, cal = arg
    rec = {
        "date": day,
        "expiration": expiry,
        "calendar_days": (dt.date.fromisoformat(expiry) - dt.date.fromisoformat(day)).days,
        "prior_vix": prior_vix(day, cal["vix"]),
        "expiry_early_close": expiry in cal["early"],
    }
    reason = eligibility(day, expiry, cal)
    if reason:
        return rec | {"status": reason}
    ent = load(
        archive / f"spxw_1dte/quote_1m/{day[:4]}/{day}.parquet", (SIGNAL_REF, DECISION, ENTRY)
    )
    if ent is None or ent.empty or set(ent.expiration.astype(str)) != {expiry}:
        return rec | {"status": "missing_entry_file"}
    q_dec, q_ent = snap_at(ent, day, DECISION), snap_at(ent, day, ENTRY)
    q_ref = snap_at(ent, day, SIGNAL_REF)
    fwd = proxy(q_dec) if len(q_dec) else None
    if fwd is None:
        return rec | {"status": "missing_decision_forward"}
    ref = proxy(q_ref) if len(q_ref) else None
    rec["forward"] = fwd["forward"]
    rec["trend"] = None if ref is None else int(np.sign(fwd["forward"] - ref["forward"]))
    plan = entry_plan(q_dec, q_ent, fwd["forward"])
    filled = {k: v for k, v in plan.items() if v["status"] == "filled"}
    rec["plan"] = plan
    if not filled:
        return rec | {"status": "no_fill_any"}
    exp = load(archive / f"spxw_0dte/quote_1m/{expiry[:4]}/{expiry}.parquet")
    if exp is None or exp.empty:
        return rec | {"status": "unresolved_missing_expiry_file"}
    close_ts = ts(expiry, "13:00" if expiry in cal["early"] else "16:00")
    session = exp.loc[(exp.timestamp > ts(expiry, "09:30")) & (exp.timestamp < close_ts)]
    grid = pd.date_range(ts(expiry, "09:31"), close_ts - pd.Timedelta(minutes=1), freq="1min")
    settle = float(cal["closes"][expiry])
    rec["settlement"] = settle
    for v in filled.values():
        m = fly_minutes(session, v["right"], v["body"]).reindex(grid)
        trail = simulate(m, v["natural"], close_ts)
        hold = {"status": "completed", "how": "settlement"}
        v["trail"] = trail | fly_pnl(v, trail, settle, v["body"])
        v["hold"] = hold | fly_pnl(v, hold, settle, v["body"])
    rec["inputs"] = [
        {"path": str(p), "sha256": sha(p)}
        for p in (
            archive / f"spxw_1dte/quote_1m/{day[:4]}/{day}.parquet",
            archive / f"spxw_0dte/quote_1m/{expiry[:4]}/{expiry}.parquet",
        )
    ]
    return rec | {"status": "entered"}


ARMS = ("tw", "single_avg", "single_trend", "tw_call", "tw_put")
PRICING = {"pnl": "conservative", "pnl_high": "high_stress", "pnl_mid": "midpoint"}


def arm_rows(rec: dict) -> list[dict]:
    """Session-level rows per arm x exit. Arms combine fly-lots as the spec defines."""
    plan = rec.get("plan") or {}
    filled = {k: v for k, v in plan.items() if v.get("status") == "filled"}
    tw_sides = [k for k in ("tw_call", "tw_put") if k in filled]
    trend_side = {1: "single_call", -1: "single_put"}.get(rec.get("trend"))
    members = {
        "tw": (tw_sides, 1.0),
        "single_avg": (["single_call", "single_put"], 0.5),
        "single_trend": ([trend_side] if trend_side else [], 1.0),
        "tw_call": (["tw_call"], 1.0),
        "tw_put": (["tw_put"], 1.0),
    }
    base = {
        k: rec.get(k) for k in ("date", "expiration", "calendar_days", "prior_vix", "status")
    } | {"tw_fill": "+".join(s[3:] for s in tw_sides) or "none"}
    rows = []
    for arm, (keys, weight) in members.items():
        entered = bool(keys) and all(k in filled for k in keys)
        for exit_ in ("trail", "hold"):
            row = base | {"arm": arm, "exit": exit_, "entered": entered}
            if entered:
                outs = [filled[k][exit_] for k in keys]
                done = all(o["status"] == "completed" for o in outs)
                row["resolved"] = done
                row["debit"] = weight * sum(filled[k]["natural"] for k in keys) * 100
                row["debit_mid"] = weight * sum(filled[k]["entry_mid"] for k in keys) * 100
                row["trail_exits"] = sum(o.get("how") == "trail" for o in outs)
                for col in PRICING:
                    row[col] = weight * sum(o[col] for o in outs) if done else None
            rows.append(row)
    return rows


def metrics(x: pd.DataFrame, col: str = "pnl") -> dict:
    """x: entered rows of one arm/exit, chronological."""
    x = x.sort_values("date")
    done = x.loc[x.resolved.astype(bool)]
    pnl = done[col].astype(float)
    if done.empty:
        return {"entered": len(x), "resolved": 0}
    equity = np.r_[0.0, pnl.cumsum().to_numpy()]
    top = pnl.sort_values(ascending=False)
    total = float(pnl.sum())
    thirds = np.array_split(pnl.to_numpy(), 3)
    debit_col = "debit_mid" if col == "pnl_mid" else "debit"
    return {
        "entered": len(x),
        "resolved": len(done),
        "completion_rate": len(done) / len(x),
        "net": total,
        "mean": float(pnl.mean()),
        "net_per_debit_dollar": total / float(done[debit_col].sum()),
        "win_rate": float((pnl > 0).mean()),
        "profit_factor": float(pnl[pnl > 0].sum() / -pnl[pnl < 0].sum())
        if (pnl < 0).any()
        else None,
        "max_drawdown": float((np.maximum.accumulate(equity) - equity).max()),
        "top1": float(top.iloc[:1].sum()),
        "top5": float(top.iloc[:5].sum()),
        "top10": float(top.iloc[:10].sum()),
        "net_ex_top5": float(total - top.iloc[:5].sum()),
        "net_ex_top10": float(total - top.iloc[:10].sum()),
        "thirds": [float(t.sum()) for t in thirds],
        "best": float(pnl.max()),
        "worst": float(pnl.min()),
        "avg_debit": float(done[debit_col].mean()),
        "trail_exit_share": float((done.trail_exits > 0).mean()),
    }


def paired(a: pd.DataFrame, b: pd.DataFrame, col: str, reps: int = 5000) -> dict:
    """Matched-date comparison of a vs b: dollar mean difference and per-debit-dollar spread,
    with a session bootstrap (seed fixed) for both."""
    debit_col = "debit_mid" if col == "pnl_mid" else "debit"
    j = a.loc[a.resolved.astype(bool), ["date", col, debit_col]].merge(
        b.loc[b.resolved.astype(bool), ["date", col, debit_col]], on="date", suffixes=("_a", "_b")
    )
    if j.empty:
        return {"n": 0}
    pa, pb = j[f"{col}_a"].to_numpy(float), j[f"{col}_b"].to_numpy(float)
    da, db = j[f"{debit_col}_a"].to_numpy(float), j[f"{debit_col}_b"].to_numpy(float)
    rng = np.random.default_rng(20261207)
    idx = rng.integers(0, len(j), (reps, len(j)))
    diff = (pa - pb)[idx].mean(axis=1)
    rr = pa[idx].sum(1) / da[idx].sum(1) - pb[idx].sum(1) / db[idx].sum(1)
    return {
        "n": len(j),
        "net_a": float(pa.sum()),
        "net_b": float(pb.sum()),
        "mean_diff": float((pa - pb).mean()),
        "mean_diff_ci90": [float(np.quantile(diff, 0.05)), float(np.quantile(diff, 0.95))],
        "per_debit_a": float(pa.sum() / da.sum()),
        "per_debit_b": float(pb.sum() / db.sum()),
        "per_debit_diff": float(pa.sum() / da.sum() - pb.sum() / db.sum()),
        "per_debit_diff_ci90": [float(np.quantile(rr, 0.05)), float(np.quantile(rr, 0.95))],
    }


def summarize(rows: pd.DataFrame) -> dict:
    e = rows.loc[rows.entered.astype(bool)].copy()
    e["year"] = e.date.str[:4]
    e["vix_zone"] = np.where(e.prior_vix < 17, "lt17", "ge17")
    e["horizon"] = np.where(e.calendar_days == 1, "overnight", "multi_day")
    e["era"] = np.where(e.date < "2022-05-16", "pre_daily", "daily")
    g = {k: v for k, v in e.groupby(["arm", "exit"])}
    out = {"arms": {}, "comparisons": {}, "subgroups": {}}
    for (arm, exit_), x in g.items():
        out["arms"][f"{arm}|{exit_}"] = {PRICING[c]: metrics(x, c) for c in PRICING}
    for c in PRICING:
        cmp = out["comparisons"].setdefault(PRICING[c], {})
        cmp["tw_trail_vs_tw_hold"] = paired(g[("tw", "trail")], g[("tw", "hold")], c)
        for exit_ in ("trail", "hold"):
            tw, single = g[("tw", exit_)], g[("single_avg", exit_)]
            cmp[f"tw_vs_single_avg|{exit_}"] = paired(tw, single, c)
            both = tw.loc[tw.tw_fill == "call+put"]
            cmp[f"tw_both_vs_single_avg|{exit_}"] = paired(both, single, c)
            cmp[f"tw_vs_single_trend|{exit_}"] = paired(tw, g[("single_trend", exit_)], c)
    tw = g[("tw", "trail")]
    for dim in ("year", "vix_zone", "horizon", "era", "tw_fill"):
        out["subgroups"][dim] = {
            str(k): {
                "trail": metrics(v, "pnl"),
                "hold": metrics(g[("tw", "hold")].loc[lambda y, k=k, dim=dim: y[dim] == k], "pnl"),
            }
            for k, v in tw.groupby(dim)
        }
    p = out["arms"]["tw|trail"]["conservative"]
    out["decision"] = {
        "D1_completion_ge_95pct": p["completion_rate"] >= 0.95,
        "D2_net_positive": p["net"] > 0,
        "D3_net_ex_top5_positive": p["net_ex_top5"] > 0,
        "D4_two_of_three_thirds_positive": sum(t > 0 for t in p["thirds"]) >= 2,
    }
    out["decision"]["merits_paper_observation"] = all(out["decision"].values())
    return out


def spec_sha() -> str:
    return sha(SPEC_DOC)


def run(out: Path, data_root: Path, workers: int) -> None:
    if spec_sha() != REGISTERED_SPEC_SHA256:
        raise ValueError("SPEC.md differs from the registered hash; register a new run instead")
    dirty = subprocess.check_output(
        ["git", "status", "--porcelain", "--", str(SPEC_DOC), __file__, eod.__file__], text=True
    )
    if dirty.strip():
        raise ValueError(f"registered files must be committed before running:\n{dirty}")
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError("Use a new output directory; prior evidence is immutable")
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    source_start = sha(Path(__file__))
    archive = data_root / "data/thetadata"
    cal = calendar(data_root)
    jobs = [(d, e, archive, cal) for d, e in sorted(catalog(archive).items())]
    with ProcessPoolExecutor(workers) as pool:
        recs = list(pool.map(session_job, jobs, chunksize=4))
    inputs = {i["path"]: i["sha256"] for r in recs for i in r.pop("inputs", [])}
    with (out / "sessions.jsonl").open("w") as fh:
        for r in recs:
            fh.write(json.dumps(r, default=float) + "\n")
    rows = pd.DataFrame([row for r in recs for row in arm_rows(r)])
    rows.to_csv(out / "journal.csv", index=False)
    summary = summarize(rows)
    summary["session_status"] = pd.Series([r["status"] for r in recs]).value_counts().to_dict()
    write_json(out / "summary.json", summary)
    if sha(Path(__file__)) != source_start:
        raise ValueError("Source changed during run; evidence needs explicit review")
    write_json(
        out / "manifest.json",
        {
            "started_utc": started,
            "finished_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "command": " ".join(sys.argv),
            "git_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            "git_status": subprocess.check_output(["git", "status", "--short"], text=True),
            "spec_sha256": spec_sha(),
            "python": sys.version,
            "pandas": pd.__version__,
            "numpy": np.__version__,
            "sources": {
                str(p): sha(p)
                for p in (
                    Path(__file__).resolve(),
                    Path(eod.__file__).resolve(),
                    SPEC_DOC,
                    data_root / SPX_DAILY,
                    data_root / VIX_DAILY,
                    cal["calendar_path"],
                    archive / "catalog.jsonl",
                )
            },
            "quote_files": inputs,
            "outputs": {p.name: sha(p) for p in sorted(out.iterdir()) if p.is_file()},
        },
    )
    print(json.dumps({"out": str(out), "decision": summary["decision"]}, default=str))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("audit", "run"):
        p = sub.add_parser(name)
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--data-root", type=Path, default=ROOT)
        p.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    if args.cmd == "audit":
        audit(args.out, args.data_root, args.workers)
    else:
        run(args.out, args.data_root, args.workers)
