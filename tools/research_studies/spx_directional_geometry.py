"""Paired SPX geometry replay on the baseline's entry timestamp and direction."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import logging
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np
import structlog

from butterfly_guy.data.schemas import ButterflyCandidate
from butterfly_guy.position.position_manager import fly_settlement_value
from butterfly_guy.research.accounting import Costs
from butterfly_guy.research.dataset import Dataset
from butterfly_guy.research.entry import (
    PROFILES,
    SPX_CONFIG,
    BaselineEntry,
    Entry,
    RunContext,
    Session,
    SessionLoader,
    cached_entries,
    load_spx_config,
    selection_span,
)
from butterfly_guy.research.evaluate import EvalParams, common_dates, evaluate
from butterfly_guy.research.market import Fly
from butterfly_guy.research.report import dump_canonical, trade_record
from butterfly_guy.research.simulate import Variant, run_variants
from butterfly_guy.strategy.butterfly_builder import vix_expected_move, vix_target_center
from butterfly_guy.strategy.entry_selection import EntrySelectionResult, select_entry_candidate

MINUTE = 60_000_000


def selection_at_entry(s: Session, ctx: RunContext, entry: Entry) -> EntrySelectionResult:
    assert entry.spot is not None
    key = ("geometry_candidates", entry.ts_us, entry.direction)
    if key not in s.cache:
        quotes = s.market.quotes_at(
            entry.index, entry.direction, near=entry.spot, span=selection_span(ctx.config)
        )
        s.cache[key] = select_entry_candidate(
            quotes=quotes, spot=entry.spot, direction=entry.direction, vix=entry.vix,
            config=ctx.config, asset=ctx.asset,
        )
    return s.cache[key]


@dataclass(frozen=True)
class GeometryEntry:
    base: BaselineEntry
    center_shift_fraction: float = 0.0
    widest: bool = False
    search_feasible: bool = False

    def target(self, entry: Entry, active_widths: tuple[int, ...]) -> tuple[float, int]:
        assert entry.vix is not None and entry.spot is not None
        sign = 1 if entry.direction == "CALL" else -1
        shift = 5 * round(self.center_shift_fraction * vix_expected_move(entry.vix, entry.spot) / 5)
        width = max(active_widths) if self.widest else entry.fly.width
        return entry.fly.center + sign * shift, width

    def nearby_candidate(
        self, entry: Entry, candidates: tuple[ButterflyCandidate, ...], center: float
    ) -> ButterflyCandidate | None:
        assert entry.vix is not None and entry.spot is not None
        sign = 1 if entry.direction == "CALL" else -1
        shift = abs(center - entry.fly.center)
        move = vix_expected_move(entry.vix, entry.spot)
        eligible: list[tuple[tuple, ButterflyCandidate]] = []
        for candidate in candidates:
            farther = sign * (candidate.center_strike - entry.fly.center)
            wider = candidate.wing_width - entry.fly.width
            if self.widest and self.center_shift_fraction:
                near_wing_shift = farther - wider
                if wider > 0 and 0 <= near_wing_shift <= 0.5 * move:
                    key = (-candidate.wing_width, abs(near_wing_shift - shift), near_wing_shift)
                    eligible.append((key, candidate))
            elif self.widest:
                if wider > 0 and farther == 0:
                    eligible.append(((-candidate.wing_width,), candidate))
            elif wider == 0 and 5 <= farther <= shift:
                eligible.append(((-farther,), candidate))
        return min(eligible, key=lambda pair: pair[0])[1] if eligible else None

    def entries(self, s: Session, ctx: RunContext) -> list[Entry]:
        base = cached_entries(s, ctx, self.base)
        if not base:
            return []
        entry = base[0]
        selection = selection_at_entry(s, ctx, entry)
        center, width = self.target(entry, selection.active_widths)
        if (center, width) == (entry.fly.center, entry.fly.width):
            return [replace(entry, tag="target_already_held")]
        if self.widest and width == entry.fly.width:
            return [replace(entry, tag="already_widest")]
        ceiling = ctx.config.strategy.rr_max
        if self.search_feasible:
            eligible = tuple(c for c in selection.candidates if c.reward_risk <= ceiling)
            candidate = self.nearby_candidate(entry, eligible, center)
            if candidate is None:
                return [replace(entry, tag="no_eligible_nearby_fly")]
            return [replace(entry, fly=Fly.from_candidate(candidate), cost=candidate.cost,
                            candidate=candidate, tag="changed")]
        for candidate in selection.candidates:
            if candidate.center_strike != center or candidate.wing_width != width:
                continue
            if candidate.reward_risk > ceiling:
                return [replace(entry, tag="above_rr_ceiling")]
            return [replace(
                entry, fly=Fly.from_candidate(candidate), cost=candidate.cost, candidate=candidate,
                tag="changed",
            )]
        return [replace(entry, tag="target_failed_builder")]


@dataclass(frozen=True)
class ScenarioPayoffEntry:
    """Rank the VIX-qualified pool by net intrinsic payoff across common spot scenarios."""

    base: BaselineEntry
    move_fractions: tuple[float, ...] = (0.25, 0.50, 0.75)

    def score(self, entry: Entry, candidate: ButterflyCandidate) -> float:
        assert entry.spot is not None and entry.vix is not None
        sign = 1 if entry.direction == "CALL" else -1
        move = vix_expected_move(entry.vix, entry.spot)
        total = sum(fly_settlement_value(candidate, entry.spot + sign * move * fraction)
                    for fraction in self.move_fractions)
        return round(total / len(self.move_fractions) - candidate.cost, 6)

    def pick(
        self, entry: Entry, ctx: RunContext, selection: EntrySelectionResult,
    ) -> ButterflyCandidate | None:
        assert entry.spot is not None and entry.vix is not None
        centers = {
            width: vix_target_center(entry.vix, entry.spot, entry.direction, width, sigma)
            for width, sigma in zip(selection.active_widths, selection.active_sigmas, strict=True)
        }
        eligible = [
            candidate for candidate in selection.candidates
            if candidate.reward_risk <= ctx.config.strategy.rr_max
            and abs(candidate.center_strike - centers[candidate.wing_width])
            <= ctx.config.entry.center_tolerance
        ]
        return max(
            eligible,
            key=lambda c: (self.score(entry, c), -c.cost, -c.center_strike),
            default=None,
        )

    def entries(self, s: Session, ctx: RunContext) -> list[Entry]:
        base = cached_entries(s, ctx, self.base)
        if not base:
            return []
        entry = base[0]
        candidate = self.pick(entry, ctx, selection_at_entry(s, ctx, entry))
        if candidate is None:
            return [replace(entry, tag="no_eligible_scenario_fly")]
        fly = Fly.from_candidate(candidate)
        if fly == entry.fly:
            return [replace(entry, tag="target_already_held")]
        return [replace(entry, fly=fly, cost=candidate.cost, candidate=candidate, tag="changed")]


def first_hour(ts: np.ndarray, spot: np.ndarray, entry_us: int) -> np.ndarray | None:
    grid = entry_us + np.arange(61) * MINUTE
    positions = np.searchsorted(ts, grid, side="right") - 1
    if positions[0] < 0 or np.any(grid - ts[positions] > 2 * MINUTE):
        return None
    values = spot[positions]
    return values if np.isfinite(values).all() else None


def path_diagnostics(path: np.ndarray | None, fly: Fly, em: float) -> dict:
    if path is None:
        return {}
    sign = 1 if fly.direction == "CALL" else -1
    distance = sign * (path[-1] - path[0]) / em
    advancing = int(np.sum(sign * np.diff(path[::5]) > 0))
    inside = (path >= fly.lower) & (path <= fly.upper)
    return {
        "tent_touch": bool(inside.any()),
        "center_reached": bool((sign * (path - fly.center) >= 0).any()),
        "far_wing_crossed": bool((path > fly.upper).any() if sign == 1 else (path < fly.lower).any()),
        "inside_fraction": float(inside.mean()),
        "first_hour_net_move_em": round(float(distance), 4),
        "advancing_5m_intervals": advancing,
        "sustained_directional_move": bool(distance >= 0.5 and advancing >= 8),
    }


def detail(trade, clock, caps: dict[int, float], costs: Costs) -> dict:
    row = {**trade_record(trade), "selection": trade.tag or "baseline"}
    limit = min(caps[trade.fly.width], 4.0)
    marketable_entry = row["marketable"]["entry"]
    ask = round(marketable_entry - costs.commission, 6) if marketable_entry is not None else None
    at_cap = ask is not None and 0 < ask <= limit
    stressed = row["stressed"]["pnl"]
    row.update(
        natural_ask=ask,
        max_live_debit=limit,
        ask_within_cap=at_cap,
        ask_cap_stressed_pnl=None if ask is None or stressed is None else stressed if at_cap else 0.0,
    )
    if trade.spot is not None and trade.vix:
        row.update(path_diagnostics(
            first_hour(clock.ts, clock.spot, trade.entry_ts_us), trade.fly,
            vix_expected_move(trade.vix, trade.spot),
        ))
    return row


def path_rates(rows: list[dict]) -> dict:
    paths = [r for r in rows if "tent_touch" in r]
    counts = {
        field: round(float(np.mean([r[field] for r in paths])), 4) if paths else None
        for field in ("tent_touch", "center_reached", "far_wing_crossed", "inside_fraction")
    }
    return {"paths_observed": len(paths), **counts}


def paired_metrics(base: dict[str, dict], arm: dict[str, dict]) -> dict:
    changed = [d for d in arm if arm[d]["selection"] == "changed" and d in base]
    assert all(
        (base[d]["entry_time"], base[d]["direction"]) == (arm[d]["entry_time"], arm[d]["direction"])
        for d in arm
    )
    delta = {}
    for name in ("midpoint", "marketable", "stressed", "stressed_delayed", "ask_cap_stressed_pnl"):
        def price(row: dict) -> float | None:
            return row[name] if name == "ask_cap_stressed_pnl" else row[name]["pnl"]

        diffs = [round(price(arm[d]) - price(base[d]), 4) for d in sorted(arm)
                 if price(arm[d]) is not None and price(base[d]) is not None]
        gains = sorted((x for x in diffs if x > 0), reverse=True)
        delta[name] = {
            "priced_pairs": len(diffs), "delta": round(sum(diffs), 2),
            "without_top_three": round(sum(diffs) - sum(gains[:3]), 2),
            "better": sum(x > 0 for x in diffs), "worse": sum(x < 0 for x in diffs),
        }
    path_groups = {}
    for group, days in (
        ("all_changed", changed),
        ("sustained_move", [d for d in changed if base[d].get("sustained_directional_move")]),
    ):
        path_groups[group] = {
            "changed_picks": len(days),
            "baseline": path_rates([base[d] for d in days]),
            "alternative": path_rates([arm[d] for d in days]),
        }
    return {
        "selection_counts": dict(Counter(row["selection"] for row in arm.values())),
        "ask_cap_passes": sum(row["ask_within_cap"] for row in arm.values()),
        "models": delta, "path_groups": path_groups,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--profile", choices=("live", "vendor_1m"), required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--search-feasible", action="store_true")
    modes.add_argument("--rank-vix-scenarios", action="store_true")
    for arg in ("start", "end", "split"):
        parser.add_argument(f"--{arg}", type=dt.date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    dataset = Dataset.open(args.dataset, args.cache)
    ctx = RunContext(load_spx_config())
    costs = Costs(ctx.config.execution.paper_commission_per_contract)
    base = BaselineEntry()
    variants = [Variant("E0", base)]
    if args.rank_vix_scenarios:
        variants.append(Variant("VIX scenario payoff", ScenarioPayoffEntry(base)))
    else:
        variants.extend([
            Variant("Farther center", GeometryEntry(
                base, center_shift_fraction=0.25, search_feasible=args.search_feasible)),
            Variant("Wider wings", GeometryEntry(
                base, widest=True, search_feasible=args.search_feasible)),
            Variant("Both", GeometryEntry(
                base, center_shift_fraction=0.25, widest=True,
                search_feasible=args.search_feasible)),
        ])
    result = run_variants(
        SessionLoader(dataset, PROFILES[args.profile]), variants, ctx,
        start=args.start, end=args.end, costs=costs,
    )
    eval_params = EvalParams(split=args.split)
    evaluation = evaluate(result, "E0", eval_params)
    dates, _ = common_dates(result, list(result.runs))
    clocks = {date: dataset.clock(date) for date in dates}
    rows = {
        name: {t.date.isoformat(): detail(t, clocks[t.date], ctx.config.strategy.max_cost_per_width,
                                       costs) for t in run.trades if t.date in clocks}
        for name, run in result.runs.items()
    }
    reference = rows["E0"]
    assert all(per_date.keys() == reference.keys() for per_date in rows.values())
    stats = {
        name: paired_metrics(reference, per_date)
        for name, per_date in rows.items() if name != "E0"
    }
    summary = {
        "dataset": dataset.name, "dataset_hash": dataset.hash,
        "profile": args.profile, "start": str(args.start), "end": str(args.end),
        "baseline_trades": len(reference),
        "baseline_ask_cap_passes": sum(row["ask_within_cap"] for row in reference.values()),
        "eval_params": eval_params.as_dict(), "costs": asdict(costs),
        "variants": [v.definition() for v in variants],
        "evaluation": evaluation, "comparison": stats,
    }
    (args.out / "results.json").write_text(dump_canonical(summary))
    (args.out / "trades.jsonl").write_text("".join(
        dump_canonical(row).replace("\n", " ").strip() + "\n"
        for per_date in rows.values() for row in per_date.values()
    ))
    provenance = {
        "git": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "command_args": sys.argv,
        "input_sha256": {
            str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (SPX_CONFIG, Path(__file__).resolve(), dataset.root / "manifest.json")
        },
    }
    (args.out / "provenance.json").write_text(dump_canonical(provenance))
    print(args.out / "results.json")


if __name__ == "__main__":
    main()
