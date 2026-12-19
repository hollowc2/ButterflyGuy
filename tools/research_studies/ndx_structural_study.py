"""NDX structural backtest study (stdlib-only, read-only over saved outputs).

Combines:
- Dataset A (4-year ThetaData development window, 2022-09-01..2026-09-25, 985 sessions)
  from reports/research/ndx-width-20261116/trades.csv.
- Dataset B (fresh out-of-sample Schwab chain replay, 2026-09-28..2026-12-17)
  from reports/research/ndx-structural-20261218/oos_schwab_20260928_20261217.json
  when present.

Outputs summary.json and report.md under reports/research/ndx-structural-20261218/.
Never modifies configs, databases, registries, or running services.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CSV = ROOT / "reports/research/ndx-width-20261116/trades.csv"
DEFAULT_OOS = ROOT / "reports/research/ndx-structural-20261218/oos_schwab_20260928_20261217.json"
DEFAULT_OUT = ROOT / "reports/research/ndx-structural-20261218"

DRAG_PTS = (0.0, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0)
ARMS = ("live", "w30", "w40", "w50", "w60", "w80", "w100")
KEY_ARMS = ("live", "w50", "w60", "w80", "w100")
REGIMES = (("<17", 0.0, 17.0), ("17-24.5", 17.0, 24.5), (">=24.5", 24.5, math.inf))
VIX_COMPOSITES = {
    "vix_wide": {"<17": "w60", "17-24.5": "w80", ">=24.5": "w100"},
    "vix_mid": {"<17": "w50", "17-24.5": "w80", ">=24.5": "w100"},
    "vix_budget": {"<17": "w50", "17-24.5": "w60", ">=24.5": "w80"},
}

FLY_RE = re.compile(
    r"Fly\(direction='(?P<dir>CALL|PUT)',\s*lower=(?P<lo>[0-9.]+),\s*center=(?P<ce>[0-9.]+),\s*upper=(?P<up>[0-9.]+)\)"
)


def _regime_label(vix: float) -> str:
    for label, lo, hi in REGIMES:
        if lo <= vix < hi:
            return label
    return ">=24.5"


def _round_grid_label(lo: float, ce: float, up: float) -> str:
    vals = (int(round(lo)), int(round(ce)), int(round(up)))
    if all(v % 50 == 0 for v in vals):
        return "all_50"
    if all(v % 25 == 0 for v in vals):
        return "all_25"
    return "off_grid_10"


def _max_drawdown(pnls: list[float]) -> float:
    equity = 0.0
    peak = 0.0
    worst = 0.0
    for p in pnls:
        equity += p
        if equity > peak:
            peak = equity
        dd = equity - peak
        if dd < worst:
            worst = dd
    return worst


def _profit_factor(pnls: list[float]) -> float | None:
    gains = sum(p for p in pnls if p > 0)
    losses = -sum(p for p in pnls if p < 0)
    if losses == 0:
        return None
    return gains / losses


def _metrics(rows: list[dict[str, Any]], *, entry_drag_pts: float = 0.0, early_exit_drag_pts: float = 0.0) -> dict[str, Any]:
    if not rows:
        return {"trades": 0}
    ordered = sorted(rows, key=lambda r: r["date"])
    pnls = [
        r["pnl_midpoint"]
        - entry_drag_pts * 100.0
        - (early_exit_drag_pts * 100.0 if r["exit_reason"] != "cash_settled" else 0.0)
        for r in ordered
    ]
    debits = [r["cost"] * 100.0 for r in ordered]
    total = sum(pnls)
    n = len(pnls)
    total_debit = sum(debits)
    pf = _profit_factor(pnls)
    return {
        "trades": n,
        "win_rate": round(sum(1 for p in pnls if p > 0) / n, 4),
        "total_usd": round(total, 2),
        "mean_usd": round(total / n, 2),
        "breakeven_entry_drag_pts": round(total / n / 100.0, 2),
        "profit_factor": round(pf, 3) if pf is not None else None,
        "max_drawdown_usd": round(_max_drawdown(pnls), 2),
        "avg_debit_usd": round(total_debit / n, 2),
        "roi_on_debit": round(total / total_debit, 4) if total_debit > 0 else None,
    }


def load_dev_trades(csv_path: Path) -> tuple[list[str], dict[tuple[str, str], dict[str, dict[str, Any]]]]:
    """Return sorted evaluated dates and nested map {(arm, exit): {date: row}}."""
    evaluated_dates: set[str] = set()
    by_key: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    with csv_path.open() as f:
        for raw in csv.DictReader(f):
            d = raw["date"]
            if raw.get("evaluated") == "True":
                evaluated_dates.add(d)
            if not raw.get("fly"):
                continue
            m = FLY_RE.search(raw["fly"])
            if not m:
                continue
            lo = float(m.group("lo"))
            ce = float(m.group("ce"))
            up = float(m.group("up"))
            arm = raw["arm"]
            ex = raw["exits"]
            pnl_mid = float(raw["pnl_midpoint"])
            pnl_mkt = float(raw["pnl_marketable"]) if raw.get("pnl_marketable") else pnl_mid
            by_key[(arm, ex)][d] = {
                "date": d,
                "year": d[:4],
                "arm": arm,
                "exits": ex,
                "direction": m.group("dir"),
                "width": int(round(float(raw["width"]))),
                "lower": lo,
                "center": ce,
                "upper": up,
                "vix": float(raw["vix"]),
                "regime": _regime_label(float(raw["vix"])),
                "grid": _round_grid_label(lo, ce, up),
                "cost": float(raw["cost"]),
                "exit_reason": raw["exit_reason"],
                "pnl_midpoint": pnl_mid,
                "pnl_marketable": pnl_mkt,
                "synth_spread_drag_usd": pnl_mid - pnl_mkt,
            }
    return sorted(evaluated_dates), by_key


def build_vix_composite(
    by_key: dict[tuple[str, str], dict[str, dict[str, Any]]],
    dates: list[str],
    exit_name: str,
    mapping: dict[str, str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for d in dates:
        # Determine regime causally from any arm that recorded VIX on date d (entry VIX is identical per day).
        vix_val = None
        for a in ("live", "w50", "w60", "w80", "w100"):
            r = by_key.get((a, exit_name), {}).get(d)
            if r is not None:
                vix_val = r["vix"]
                break
        if vix_val is None:
            continue
        target_arm = mapping[_regime_label(vix_val)]
        picked = by_key.get((target_arm, exit_name), {}).get(d)
        if picked is not None:
            rows.append(picked)
    return rows


def analyze_dev(csv_path: Path) -> dict[str, Any]:
    dates, by_key = load_dev_trades(csv_path)

    drag_grid: dict[str, Any] = {}
    for ex in ("E0", "X1"):
        for arm in ARMS:
            rows = list(by_key[(arm, ex)].values())
            base = _metrics(rows)
            drag_grid[f"{arm}:{ex}"] = {
                "base": base,
                "entry_drag_usd": {
                    f"{d:.2f}": _metrics(rows, entry_drag_pts=d)["total_usd"]
                    for d in DRAG_PTS
                },
                "early_exit_sensitivity": {
                    "extra_0.50_exit_drag_breakeven_pts": _metrics(rows, early_exit_drag_pts=0.50)["breakeven_entry_drag_pts"],
                    "extra_1.00_exit_drag_breakeven_pts": _metrics(rows, early_exit_drag_pts=1.00)["breakeven_entry_drag_pts"],
                } if ex == "E0" else None,
            }

    exit_comparison: dict[str, Any] = {}
    for arm in KEY_ARMS:
        e0_rows = list(by_key[(arm, "E0")].values())
        x1_rows = list(by_key[(arm, "X1")].values())
        by_reason: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in e0_rows:
            by_reason[r["exit_reason"]].append(r)
        exit_comparison[arm] = {
            "E0": _metrics(e0_rows),
            "X1": _metrics(x1_rows),
            "E0_by_reason": {
                reason: {
                    "trades": len(rlist),
                    "total_mid_usd": round(sum(r["pnl_midpoint"] for r in rlist), 2),
                    "mean_mid_usd": round(sum(r["pnl_midpoint"] for r in rlist) / len(rlist), 2),
                }
                for reason, rlist in sorted(by_reason.items())
            },
            "breakeven_diff_X1_minus_E0_pts": round(
                _metrics(x1_rows)["breakeven_entry_drag_pts"]
                - _metrics(e0_rows)["breakeven_entry_drag_pts"],
                2,
            ),
        }

    direction_breakdown: dict[str, Any] = {}
    for arm in ("live", "w50", "w80", "w100"):
        rows = list(by_key[(arm, "X1")].values())
        entry: dict[str, Any] = {}
        for side in ("CALL", "PUT"):
            srows = [r for r in rows if r["direction"] == side]
            by_year: dict[str, Any] = {}
            for y in sorted({r["year"] for r in srows}):
                yrows = [r for r in srows if r["year"] == y]
                by_year[y] = _metrics(yrows)
            entry[side] = {"overall": _metrics(srows), "by_year": by_year}
        direction_breakdown[arm] = entry

    vix_regime_breakdown: dict[str, Any] = {}
    for arm in KEY_ARMS:
        rows = list(by_key[(arm, "X1")].values())
        vix_regime_breakdown[arm] = {
            label: _metrics([r for r in rows if r["regime"] == label])
            for label, _, _ in REGIMES
        }

    vix_composites: dict[str, Any] = {}
    for name, mapping in VIX_COMPOSITES.items():
        crows = build_vix_composite(by_key, dates, "X1", mapping)
        vix_composites[name] = {
            "mapping": mapping,
            "base": _metrics(crows),
            "entry_drag_usd": {
                f"{d:.2f}": _metrics(crows, entry_drag_pts=d)["total_usd"]
                for d in DRAG_PTS
            },
        }

    round_strike_liquidity: dict[str, Any] = {}
    for arm in ("live", "w50", "w80", "w100"):
        rows = list(by_key[(arm, "X1")].values())
        buckets: dict[str, Any] = {}
        for label in ("all_50", "all_25", "off_grid_10"):
            grows = [r for r in rows if r["grid"] == label]
            if not grows:
                buckets[label] = {"trades": 0}
                continue
            drags = [r["synth_spread_drag_usd"] for r in grows]
            buckets[label] = {
                "trades": len(grows),
                "mean_mid_usd": round(sum(r["pnl_midpoint"] for r in grows) / len(grows), 2),
                "median_synth_spread_drag_usd": round(statistics.median(drags), 2),
                "mean_synth_spread_drag_usd": round(sum(drags) / len(drags), 2),
            }
        round_strike_liquidity[arm] = buckets

    half_sample: dict[str, Any] = {}
    for arm in ("live", "w50", "w80", "w100"):
        rows = list(by_key[(arm, "X1")].values())
        h1 = [r for r in rows if r["date"] <= "2024-09-30"]
        h2 = [r for r in rows if r["date"] >= "2024-10-01"]
        total = sum(r["pnl_midpoint"] for r in rows)
        top5 = sum(sorted((r["pnl_midpoint"] for r in rows), reverse=True)[:5])
        half_sample[arm] = {
            "2022-09_to_2024-09": _metrics(h1),
            "2024-10_to_2026-09": _metrics(h2),
            "top5_total_usd": round(top5, 2),
            "top5_share_of_total": round(top5 / total, 4) if total > 0 else None,
        }

    return {
        "window": [dates[0], dates[-1]],
        "evaluated_sessions": len(dates),
        "source": str(csv_path.relative_to(ROOT)),
        "commission_per_contract_usd": 1.15,
        "drag_grid": drag_grid,
        "exit_comparison": exit_comparison,
        "direction_breakdown_X1": direction_breakdown,
        "vix_regime_breakdown_X1": vix_regime_breakdown,
        "vix_composites_X1": vix_composites,
        "round_strike_liquidity_X1": round_strike_liquidity,
        "half_sample_and_concentration_X1": half_sample,
    }


def _fmt_usd(v: float | None) -> str:
    if v is None:
        return "n/a"
    return f"${v:+,.0f}" if v < 0 or v > 0 else "$0"


def render_markdown(dev: dict[str, Any], oos: dict[str, Any] | None) -> str:
    lines: list[str] = [
        "# NDX Structural Backtest Study (2026-12-18)",
        "",
        "> **Research verdict:** **Insufficient evidence** to enable NDX paper/live trading until Monday's morning complex-limit fill probe measures actual fill drag over mid. All historical results below are parameterized by assumed entry fill drag over midpoint.",
        "",
        "## Dataset A — 4-Year Development Window (ThetaData NDXP, 2022-09-01 to 2026-09-25)",
        "",
        f"- Sessions evaluated: **{dev['evaluated_sessions']}** (commission: `${dev['commission_per_contract_usd']:.2f}`/contract, source: `{dev['source']}`).",
        "- Caveat: ThetaData 1-minute quotes with put-call-parity intraday spot and Yahoo `^NDX` official closes. Previously inspected in `ndx-width-20261116` (development data, not a fresh holdout).",
        "",
        "### 1. Fill-drag sensitivity over mid (X1 = hold to cash settlement)",
        "",
        "| Arm | Trades | Win % | Avg Debit | Mid Total | ROI/Debit | Max DD | Break-even Drag (pts) | @ $1.00 | @ $2.00 | @ $3.00 | @ $4.00 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        item = dev["drag_grid"][f"{arm}:X1"]
        b = item["base"]
        dg = item["entry_drag_usd"]
        lines.append(
            f"| `{arm}` | {b['trades']} | {b['win_rate']*100:.1f}% | ${b['avg_debit_usd']:,.0f} | "
            f"{_fmt_usd(b['total_usd'])} | {b['roi_on_debit']*100:.1f}% | {_fmt_usd(b['max_drawdown_usd'])} | "
            f"**{b['breakeven_entry_drag_pts']:.2f}** | {_fmt_usd(dg['1.00'])} | {_fmt_usd(dg['2.00'])} | "
            f"{_fmt_usd(dg['3.00'])} | {_fmt_usd(dg['4.00'])} |"
        )

    lines += [
        "",
        "### 2. Exit rule comparison: `E0` (live drawdown trailer) vs `X1` (cash settlement)",
        "",
        "| Arm | E0 Mid Total | E0 BE Drag (pts) | E0 BE w/ +$0.50 exit drag | X1 Mid Total | X1 BE Drag (pts) | X1 − E0 BE (pts) | E0 Early Exits |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in KEY_ARMS:
        ec = dev["exit_comparison"][arm]
        e0_sens = dev["drag_grid"][f"{arm}:E0"]["early_exit_sensitivity"]
        early = sum(v["trades"] for k, v in ec["E0_by_reason"].items() if k != "cash_settled")
        lines.append(
            f"| `{arm}` | {_fmt_usd(ec['E0']['total_usd'])} | {ec['E0']['breakeven_entry_drag_pts']:.2f} | "
            f"{e0_sens['extra_0.50_exit_drag_breakeven_pts']:.2f} | {_fmt_usd(ec['X1']['total_usd'])} | "
            f"{ec['X1']['breakeven_entry_drag_pts']:.2f} | {ec['breakeven_diff_X1_minus_E0_pts']:+.2f} | {early}/{ec['E0']['trades']} |"
        )

    lines += [
        "",
        "### 3. VIX-bucketed width composites (causal at entry, X1)",
        "",
        "| Composite | Mapping (`<17 / 17-24.5 / >=24.5`) | Trades | Avg Debit | Mid Total | ROI/Debit | Max DD | BE Drag (pts) | @ $1.00 | @ $2.00 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, c in dev["vix_composites_X1"].items():
        b = c["base"]
        dg = c["entry_drag_usd"]
        m = c["mapping"]
        m_str = f"{m['<17']} / {m['17-24.5']} / {m['>=24.5']}"
        lines.append(
            f"| `{name}` | `{m_str}` | {b['trades']} | ${b['avg_debit_usd']:,.0f} | {_fmt_usd(b['total_usd'])} | "
            f"{b['roi_on_debit']*100:.1f}% | {_fmt_usd(b['max_drawdown_usd'])} | **{b['breakeven_entry_drag_pts']:.2f}** | "
            f"{_fmt_usd(dg['1.00'])} | {_fmt_usd(dg['2.00'])} |"
        )

    lines += [
        "",
        "### 4. VIX-regime breakdown (X1, mid total & break-even drag)",
        "",
        "| Arm | `<17` (n / Mid / BE) | `17-24.5` (n / Mid / BE) | `>=24.5` (n / Mid / BE) |",
        "|---|---|---|---|",
    ]
    for arm in KEY_ARMS:
        vr = dev["vix_regime_breakdown_X1"][arm]
        cells = [
            f"{vr[k]['trades']} / {_fmt_usd(vr[k]['total_usd'])} / {vr[k]['breakeven_entry_drag_pts']:.2f}"
            for k, _, _ in REGIMES
        ]
        lines.append(f"| `{arm}` | {cells[0]} | {cells[1]} | {cells[2]} |")

    lines += [
        "",
        "### 5. CALL vs. PUT asymmetry (X1, 4-year overall & half-sample)",
        "",
        "| Arm | CALL (n / Win% / Mid / BE) | PUT (n / Win% / Mid / BE) | 2022-09..2024-09 (Mid / BE) | 2024-10..2026-09 (Mid / BE) | Top-5 Share |",
        "|---|---|---|---|---|---|",
    ]
    for arm in ("live", "w50", "w80", "w100"):
        db = dev["direction_breakdown_X1"][arm]
        co, po = db["CALL"]["overall"], db["PUT"]["overall"]
        hs = dev["half_sample_and_concentration_X1"][arm]
        h1, h2 = hs["2022-09_to_2024-09"], hs["2024-10_to_2026-09"]
        lines.append(
            f"| `{arm}` | {co['trades']} / {co['win_rate']*100:.1f}% / {_fmt_usd(co['total_usd'])} / {co['breakeven_entry_drag_pts']:.2f} | "
            f"{po['trades']} / {po['win_rate']*100:.1f}% / {_fmt_usd(po['total_usd'])} / {po['breakeven_entry_drag_pts']:.2f} | "
            f"{_fmt_usd(h1['total_usd'])} / {h1['breakeven_entry_drag_pts']:.2f} | "
            f"{_fmt_usd(h2['total_usd'])} / {h2['breakeven_entry_drag_pts']:.2f} | {hs['top5_share_of_total']*100:.1f}% |"
        )

    lines += [
        "",
        "### 6. Strike-grid liquidity (synthetic spread drag = mid − marketable, X1)",
        "",
        "| Arm | All-50 (n / Med Spread / Mean Mid) | All-25 (n / Med Spread / Mean Mid) | Off-grid 10-pt (n / Med Spread / Mean Mid) |",
        "|---|---|---|---|",
    ]
    for arm in ("live", "w50", "w80", "w100"):
        rl = dev["round_strike_liquidity_X1"][arm]
        cells = []
        for g in ("all_50", "all_25", "off_grid_10"):
            b = rl[g]
            if b["trades"] == 0:
                cells.append("0 / n/a / n/a")
            else:
                cells.append(f"{b['trades']} / ${b['median_synth_spread_drag_usd']:,.0f} / {_fmt_usd(b['mean_mid_usd'])}")
        lines.append(f"| `{arm}` | {cells[0]} | {cells[1]} | {cells[2]} |")

    if oos is not None:
        lines += [
            "",
            f"## Dataset B — Fresh Out-of-Sample Schwab Chains ({oos['window'][0]} to {oos['window'][1]})",
            "",
            f"- Sessions loaded: **{oos['sessions_loaded']}** (skipped: {len(oos['sessions_skipped'])}, exit: `{oos['exit_rule']}`, commission: `${oos['commission_assumption_per_contract']:.2f}`/contract — update after Monday's real NDX fee receipt).",
            "- Separate from the 4-year ThetaData development window above.",
            "",
            "| Arm | Trades | Win % | Avg Debit | Mid Total | ROI/Debit | BE Drag (pts) | Med Half-Spread (pts) | CALL Mid (n) | PUT Mid (n) | @ $1.00 | @ $2.00 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for arm, s in oos["summary"].items():
            if s.get("trades", 0) == 0:
                lines.append(f"| `{arm}` | 0 | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a |")
                continue
            dg = s["drag_grid_usd"]
            lines.append(
                f"| `{arm}` | {s['trades']} | {s['win_rate']*100:.1f}% | ${s['avg_debit_usd']:,.0f} | "
                f"{_fmt_usd(s['total_mid_usd'])} | {s['roi_on_debit']*100:.1f}% | **{s['breakeven_drag_pts']:.2f}** | "
                f"{s['median_half_spread_pts']:.2f} | {_fmt_usd(s['call_total_mid_usd'])} ({s['call_trades']}) | "
                f"{_fmt_usd(s['put_total_mid_usd'])} ({s['put_trades']}) | {_fmt_usd(dg['1.00'])} | {_fmt_usd(dg['2.00'])} |"
            )

    lines += [
        "",
        "## What Monday's Fill Probe Needs to Beat",
        "",
        "Using the 4-year `X1` break-even entry drag over midpoint as the decision gate:",
        "- If Monday's morning complex-limit fills land **≤ $1.00–$1.50 over mid**: `w50` / `vix_mid` / `live` warrant a calibrated NDX paper model and follow-up live-fill tracking.",
        "- If fills require **$2.00–$3.50 over mid**: only `w80`/`w100`/`live` remain borderline positive on 4-year mid expectancy (with thin margin after live NDX exchange fees).",
        "- If fills require **≥ $4.00 over mid**: NDX spread drag destroys the strategy across every tested width.",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    p.add_argument("--oos", type=Path, default=DEFAULT_OOS)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = p.parse_args()

    dev = analyze_dev(args.csv)
    oos = json.loads(args.oos.read_text()) if args.oos.is_file() else None
    args.out.mkdir(parents=True, exist_ok=True)
    summary = {"dataset_a_dev": dev, "dataset_b_oos": oos["summary"] if oos else None}
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (args.out / "report.md").write_text(render_markdown(dev, oos))
    print(f"Wrote {args.out / 'summary.json'} and {args.out / 'report.md'}")


if __name__ == "__main__":
    main()
