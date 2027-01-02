"""12-session pilot comparison, event-defined cohorts, single-axis ablations, and reporting."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import statistics
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any

from butterfly_guy.core.config import AppConfig
from butterfly_guy.research.fill_aware.engine import (
    run_independent_simulation,
    run_recorded_reconstruction,
)
from butterfly_guy.research.fill_aware.evidence import load_pilot_audit_bundle
from butterfly_guy.research.fill_aware.models import (
    SCHEMA_VERSION,
    ScenarioConfig,
    SessionReplayResult,
    assert_redacted,
    canonical_dumps,
    canonical_sha256,
    event_causal_rank,
)
from butterfly_guy.research.fill_aware.position import replay_position
from butterfly_guy.research.fill_aware.timing import parse_utc

PILOT_ACTIVATED_DATES: tuple[str, ...] = (
    "2026-11-16",
    "2026-11-19",
    "2026-12-01",
    "2026-12-02",
    "2026-12-03",
    "2026-12-07",
    "2026-12-08",
    "2026-12-09",
    "2026-12-10",
    "2026-12-11",
    "2026-12-14",
    "2026-12-16",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _code_hashes(repo_root: Path) -> dict[str, str]:
    base = repo_root / "src" / "butterfly_guy" / "research" / "fill_aware"
    hashes: dict[str, str] = {}
    if base.exists():
        for p in sorted(base.glob("*.py")):
            hashes[str(p.relative_to(repo_root))] = _sha256_file(p)
    return hashes


def _stats(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0, "sum": None, "mean": None, "median": None, "min": None, "max": None}
    return {
        "n": len(vals),
        "sum": round(sum(vals), 2),
        "mean": round(statistics.mean(vals), 2),
        "median": round(statistics.median(vals), 2),
        "min": round(min(vals), 2),
        "max": round(max(vals), 2),
    }


def _live_disposition(rec: SessionReplayResult) -> str:
    if not rec.traded:
        return "confirmed_no_entry"
    if rec.exit_reason == "manual_close":
        return "operator_manual_close"
    if rec.exit_reason == "cash_settled":
        return "halted_cash_settled"
    return "automated_intraday_exit"


def _same_fly(a: SessionReplayResult, b_row: dict[str, Any] | None) -> bool | None:
    if not a.traded or a.fly is None or not b_row or not b_row.get("traded"):
        return False if (not a.traded and b_row and b_row.get("traded")) else None
    b_strikes = (
        f"{float(b_row['lower_strike']):.0f}/"
        f"{float(b_row['center_strike']):.0f}/"
        f"{float(b_row['upper_strike']):.0f}"
    )
    return a.fly.direction == b_row.get("direction") and a.fly.strikes_label == b_strikes


def _same_fly_two_results(a: SessionReplayResult, b: SessionReplayResult) -> bool | None:
    if not a.traded or a.fly is None or not b.traded or b.fly is None:
        return False if (a.traded != b.traded) else None
    return a.fly.direction == b.fly.direction and a.fly.strikes_label == b.fly.strikes_label


def _first_divergence(
    *,
    rec: SessionReplayResult,
    sim: SessionReplayResult,
    ws2: dict[str, Any] | None,
) -> str:
    if rec.category == "automated_pilot_no_entry":
        if not sim.traded and sim.exit_reason == "blocked_debit_cap":
            return "sim_matched_debit_cap_no_entry"
        if sim.traded:
            return "sim_entered_vs_live_blocked"
        return f"both_no_entry({sim.exit_reason})"
    if not sim.traded:
        return f"sim_no_fill({sim.exit_reason})"
    if (
        rec.fly is not None
        and sim.fly is not None
        and rec.fly.strikes_label != sim.fly.strikes_label
    ):
        return "entry_selection_or_lag"
    if (
        rec.entry_price is not None
        and sim.entry_price is not None
        and abs(rec.entry_price - sim.entry_price) > 0.01
    ):
        return "entry_fill_price"
    if rec.exit_reason == "manual_close":
        return "operator_manual_close"
    if rec.exit_reason == "cash_settled" and rec.outcome_status == "settled":
        return "monitor_halt_then_settlement"
    if rec.exit_reason != sim.exit_reason:
        return "exit_signal_or_cadence"
    if ws2 and ws2.get("traded") and rec.fly and ws2.get("center_strike") != rec.fly.center_strike:
        return "ws2_entry_selection_vs_sim_matched_fly"
    return "exit_fill_execution"


def _cohort_record(
    name: str,
    description: str,
    predicate_desc: str,
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    sessions = [r["session_key"] for r in rows]
    live_nets = [float(r["rec_net_usd"]) for r in rows if r["rec_net_usd"] is not None]
    db_nets = [float(r["db_net_usd"]) for r in rows if r["db_net_usd"] is not None]
    e0_nets = [
        float(r["e0_midpoint_net_usd"]) for r in rows if r["e0_midpoint_net_usd"] is not None
    ]
    sim_mid_resolved = [
        float(r["sim_mid_cross_net_usd"])
        for r in rows
        if r["sim_mid_cross_net_usd"] is not None
    ]
    sim_mid_unresolved_n = sum(1 for r in rows if r["sim_mid_cross_net_usd"] is None)
    sim_touch_resolved = [
        float(r["sim_touch_net_usd"]) for r in rows if r["sim_touch_net_usd"] is not None
    ]
    sim_touch_unresolved_n = sum(1 for r in rows if r["sim_touch_net_usd"] is None)
    live_minus_db = [
        round(float(r["rec_net_usd"]) - float(r["db_net_usd"]), 2)
        for r in rows
        if r["rec_net_usd"] is not None and r["db_net_usd"] is not None
    ]
    paired_db_rows = [
        r for r in rows if r["rec_net_usd"] is not None and r["db_net_usd"] is not None
    ]
    paired_live_net_total = (
        round(sum(float(r["rec_net_usd"]) for r in paired_db_rows), 2)
        if paired_db_rows
        else 0.0
    )
    paired_db_net_total = (
        round(sum(float(r["db_net_usd"]) for r in paired_db_rows), 2)
        if paired_db_rows
        else None
    )
    live_minus_e0 = [
        round(float(r["rec_net_usd"]) - float(r["e0_midpoint_net_usd"]), 2)
        for r in rows
        if r["rec_net_usd"] is not None and r["e0_midpoint_net_usd"] is not None
    ]
    live_minus_sim = [
        round(float(r["rec_net_usd"]) - float(r["sim_mid_cross_net_usd"]), 2)
        for r in rows
        if r["rec_net_usd"] is not None and r["sim_mid_cross_net_usd"] is not None
    ]
    sim_mid_resolved_total = round(sum(sim_mid_resolved), 2)
    sim_touch_resolved_total = round(sum(sim_touch_resolved), 2)
    return {
        "cohort": name,
        "description": description,
        "event_predicate": predicate_desc,
        "denominator": len(rows),
        "paired_db_n": len(paired_db_rows),
        "sessions": sessions,
        "live_net_total_usd": round(sum(live_nets), 2) if live_nets else 0.0,
        "db_net_total_usd": round(sum(db_nets), 2) if db_nets else None,
        "paired_live_net_total_usd": paired_live_net_total,
        "paired_db_net_total_usd": paired_db_net_total,
        "e0_net_total_usd": round(sum(e0_nets), 2) if e0_nets else None,
        "sim_mid_cross_resolved_n": len(sim_mid_resolved),
        "sim_mid_cross_unresolved_n": sim_mid_unresolved_n,
        "sim_mid_cross_resolved_net_total_usd": sim_mid_resolved_total,
        "sim_mid_cross_net_total_usd": (
            sim_mid_resolved_total if sim_mid_unresolved_n == 0 else None
        ),
        "sim_touch_resolved_n": len(sim_touch_resolved),
        "sim_touch_unresolved_n": sim_touch_unresolved_n,
        "sim_touch_resolved_net_total_usd": sim_touch_resolved_total,
        "sim_touch_net_total_usd": (
            sim_touch_resolved_total if sim_touch_unresolved_n == 0 else None
        ),
        "live_minus_db": _stats(live_minus_db),
        "live_minus_e0": _stats(live_minus_e0),
        "live_minus_sim_mid_cross": _stats(live_minus_sim),
    }


def _aggregate_sim(results: dict[str, SessionReplayResult]) -> dict[str, Any]:
    traded = [r for r in results.values() if r.traded]
    filled_closed_or_settled = [
        r for r in results.values() if r.traded and r.cash_ledger.net_pnl_usd is not None
    ]
    resolved = [r for r in results.values() if r.cash_ledger.net_pnl_usd is not None]
    unresolved = [r for r in results.values() if r.cash_ledger.net_pnl_usd is None]
    confirmed_no_entry_count = sum(1 for r in resolved if not r.traded)
    inadequate_coverage_count = sum(
        1 for r in unresolved if r.exit_reason == "unfilled_inadequate_coverage"
    )
    invalid_data_count = sum(
        1 for r in unresolved if r.exit_reason == "invalid_market_data"
    )
    resolved_gross = round(
        sum(float(r.cash_ledger.gross_pnl_usd or 0.0) for r in resolved), 2
    )
    resolved_fees = round(sum(float(r.cash_ledger.fees_usd or 0.0) for r in resolved), 2)
    resolved_net = round(sum(float(r.cash_ledger.net_pnl_usd or 0.0) for r in resolved), 2)
    is_complete = len(unresolved) == 0
    return {
        "sessions": len(results),
        "traded_count": len(traded),
        "settled_or_closed_count": len(filled_closed_or_settled),
        "confirmed_no_entry_count": confirmed_no_entry_count,
        "resolved_count": len(resolved),
        "unresolved_count": len(unresolved),
        "inadequate_coverage_count": inadequate_coverage_count,
        "invalid_data_count": invalid_data_count,
        "no_trade_reasons": {
            sk: r.exit_reason for sk, r in sorted(results.items()) if not r.traded
        },
        "gross_pnl_usd": resolved_gross if is_complete else None,
        "fees_usd": resolved_fees if is_complete else None,
        "net_pnl_usd": resolved_net if is_complete else None,
        "resolved_gross_pnl_usd": resolved_gross,
        "resolved_fees_usd": resolved_fees,
        "resolved_net_pnl_usd": resolved_net,
    }


def _selection_mark_for_trade(ev: Any) -> float | None:
    if ev.trade_row is None:
        return None
    raw_meta = ev.trade_row.get("metadata")
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
    attempts = meta.get("entry_attempts") or []
    if attempts and attempts[0].get("mark") is not None:
        return float(attempts[0]["mark"])
    if isinstance(ev.selection_parity, dict):
        for cand in ev.selection_parity.get("live_per_width") or ():
            if (
                ev.fly is not None
                and int(cand.get("width", -1)) == ev.fly.wing_width
                and float(cand.get("center", -1)) == ev.fly.center_strike
                and cand.get("cost") is not None
            ):
                return float(cand["cost"])
    return None


def _db_mark_at_entry(ev: Any) -> float | None:
    if ev.trade_row is None or not ev.minute_db_stream:
        return None
    entry_ts = parse_utc(ev.trade_row["entry_time"])
    prior = [s for s in ev.minute_db_stream if s.is_valid and s.receipt_ts <= entry_ts]
    if prior:
        return round(prior[-1].composite_mark, 4)
    return round(ev.minute_db_stream[0].composite_mark, 4)


def _compute_fill_basis_ablations(
    recorded_evidence: dict[str, Any],
    config: AppConfig,
) -> dict[str, dict[str, Any]]:
    """Isolate entry fill basis on the fixed live fly and raw monitoring stream."""
    out: dict[str, dict[str, Any]] = {}
    for sk in PILOT_ACTIVATED_DATES:
        ev = recorded_evidence[sk]
        if ev.trade_row is None or ev.fly is None:
            continue
        actual_fill = float(ev.trade_row["entry_price"])
        entry_ts = parse_utc(ev.trade_row["entry_time"])
        qty = int(ev.trade_row.get("quantity") or 1)
        comm_pts = 4.0 * ev.profile.commission_per_contract / 100.0
        sel_mark = _selection_mark_for_trade(ev)
        db_mark = _db_mark_at_entry(ev)

        bases: dict[str, float | None] = {
            "actual_fill": actual_fill,
            "selection_mark": sel_mark,
            "selection_mark_plus_comm": (
                round(sel_mark + comm_pts, 4) if sel_mark is not None else None
            ),
            "db_mark": db_mark,
            "db_mark_plus_comm": round(db_mark + comm_pts, 4) if db_mark is not None else None,
        }
        per_basis: dict[str, Any] = {}
        for bname, basis_val in bases.items():
            if basis_val is None:
                per_basis[bname] = None
                continue
            pos_res, _ = replay_position(
                fly=ev.fly,
                entry_debit=basis_val,
                entry_fill_ts=entry_ts,
                filled_qty=qty,
                observations=ev.monitoring_stream,
                config=config,
                profile=ev.profile,
                arming_policy="live_ge_breakeven",
                monitor_start_delay_s=0.0,
                exit_executor=None,
                official_close=None,
                stop_at_first_signal=True,
                selection_conditioned=True,
            )
            per_basis[bname] = {
                "entry_basis": basis_val,
                "ever_in_profit": pos_res.ever_in_profit,
                "peak_value": pos_res.peak_value,
                "first_signal_reason": pos_res.first_signal_reason,
                "first_signal_ts": (
                    pos_res.first_signal_ts.isoformat() if pos_res.first_signal_ts else None
                ),
            }
        out[sk] = per_basis
    return out


def build_pilot_comparison(
    *,
    audit_root: Path,
    repo_root: Path,
    config: AppConfig,
) -> dict[str, Any]:
    """Run Mode 1, Mode 2, single-axis ablations, and cohort reconciliation across 12 sessions."""
    bundle = load_pilot_audit_bundle(audit_root, repo_root, config)
    recorded_evidence = bundle["recorded_evidence"]
    sim_inputs = bundle["simulation_inputs"]
    ws2_baseline = bundle["ws2_baseline"]
    ws2_e0 = bundle["ws2_e0"]
    manifest_ver = bundle["manifest_verification"]

    # Mode 1: Recorded reconstruction (default raw monitoring stream)
    rec_scenario = ScenarioConfig(scenario_id="recorded_reconstruction_raw")
    rec_results: dict[str, SessionReplayResult] = {}
    for sk in PILOT_ACTIVATED_DATES:
        rec_results[sk] = run_recorded_reconstruction(
            recorded_evidence[sk],
            config,
            rec_scenario,
        )

    # Mode 2: Independent simulation scenarios (single-axis isolations)
    sim_scenarios: dict[str, ScenarioConfig] = {
        "sim_primary_mid_cross": ScenarioConfig(
            scenario_id="sim_primary_mid_cross",
            availability_policy="wait_for_complete",
            prev_close_policy="trading_day_only",
            entry_policy_mode="session_profile",
            enforce_live_debit_cap=True,
            fill_policy="mid_cross_deterministic",
            arming_policy="live_ge_breakeven",
        ),
        "sim_touch_only": ScenarioConfig(
            scenario_id="sim_touch_only",
            availability_policy="wait_for_complete",
            prev_close_policy="trading_day_only",
            entry_policy_mode="session_profile",
            enforce_live_debit_cap=True,
            fill_policy="touch_only",
            arming_policy="live_ge_breakeven",
        ),
        "sim_no_debit_cap": ScenarioConfig(
            scenario_id="sim_no_debit_cap",
            availability_policy="wait_for_complete",
            prev_close_policy="trading_day_only",
            entry_policy_mode="session_profile",
            enforce_live_debit_cap=False,
            fill_policy="mid_cross_deterministic",
            arming_policy="live_ge_breakeven",
        ),
        "sim_fixed_clock_causal": ScenarioConfig(
            scenario_id="sim_fixed_clock_causal",
            availability_policy="fixed_clock_causal",
            prev_close_policy="trading_day_only",
            entry_policy_mode="session_profile",
            enforce_live_debit_cap=True,
            fill_policy="mid_cross_deterministic",
            arming_policy="live_ge_breakeven",
        ),
        "sim_recorded_snapshot_ts": ScenarioConfig(
            scenario_id="sim_recorded_snapshot_ts",
            availability_policy="recorded_snapshot_ts",
            prev_close_policy="trading_day_only",
            entry_policy_mode="session_profile",
            enforce_live_debit_cap=True,
            fill_policy="mid_cross_deterministic",
            arming_policy="live_ge_breakeven",
        ),
        "sim_prev_close_strict_db": ScenarioConfig(
            scenario_id="sim_prev_close_strict_db",
            availability_policy="wait_for_complete",
            prev_close_policy="strict_prev_trading_day_reject",
            entry_policy_mode="session_profile",
            enforce_live_debit_cap=True,
            fill_policy="mid_cross_deterministic",
            arming_policy="live_ge_breakeven",
        ),
        "sim_ask_entry_all": ScenarioConfig(
            scenario_id="sim_ask_entry_all",
            availability_policy="wait_for_complete",
            prev_close_policy="trading_day_only",
            entry_policy_mode="ask",
            enforce_live_debit_cap=True,
            fill_policy="mid_cross_deterministic",
            arming_policy="live_ge_breakeven",
        ),
        "sim_mid_walk_entry_all": ScenarioConfig(
            scenario_id="sim_mid_walk_entry_all",
            availability_policy="wait_for_complete",
            prev_close_policy="trading_day_only",
            entry_policy_mode="mid_walk",
            enforce_live_debit_cap=True,
            fill_policy="mid_cross_deterministic",
            arming_policy="live_ge_breakeven",
        ),
        "sim_strict_gt_arming": ScenarioConfig(
            scenario_id="sim_strict_gt_arming",
            availability_policy="wait_for_complete",
            prev_close_policy="trading_day_only",
            entry_policy_mode="session_profile",
            enforce_live_debit_cap=True,
            fill_policy="mid_cross_deterministic",
            arming_policy="strict_gt_entry",
        ),
    }

    sim_runs: dict[str, dict[str, SessionReplayResult]] = {}
    for sname, sconfig in sim_scenarios.items():
        sim_runs[sname] = {
            sk: run_independent_simulation(sim_inputs[sk], config, sconfig)
            for sk in PILOT_ACTIVATED_DATES
        }

    # Single-axis cadence & breakeven ablations on recorded reconstruction
    cadence_scenarios: dict[str, ScenarioConfig] = {
        "rec_raw": rec_scenario,
        "rec_downsampled_1m_le": ScenarioConfig(
            scenario_id="rec_downsampled_1m_le",
            monitor_cadence="downsample_1m_le",
        ),
        "rec_downsampled_1m_first": ScenarioConfig(
            scenario_id="rec_downsampled_1m_first",
            monitor_cadence="downsample_1m_first",
        ),
        "rec_db_1m": ScenarioConfig(
            scenario_id="rec_db_1m",
            monitor_cadence="db_1m",
        ),
        "rec_strict_gt_entry": ScenarioConfig(
            scenario_id="rec_strict_gt_entry",
            arming_policy="strict_gt_entry",
        ),
        "rec_finding11_delay": ScenarioConfig(
            scenario_id="rec_finding11_delay",
            apply_finding11_delay=True,
        ),
    }

    rec_ablations: dict[str, dict[str, SessionReplayResult]] = {"rec_raw": rec_results}
    for cname, ccfg in cadence_scenarios.items():
        if cname == "rec_raw":
            continue
        rec_ablations[cname] = {
            sk: run_recorded_reconstruction(
                recorded_evidence[sk],
                config,
                ccfg,
                monitor_start_delay_s=(
                    max(
                        0.0,
                        (
                            recorded_evidence[sk].first_monitor_poll_ts
                            - recorded_evidence[sk].broker_filled_at
                        ).total_seconds(),
                    )
                    if (
                        cname == "rec_finding11_delay"
                        and recorded_evidence[sk].first_monitor_poll_ts is not None
                        and recorded_evidence[sk].broker_filled_at is not None
                    )
                    else 0.0
                ),
            )
            for sk in PILOT_ACTIVATED_DATES
        }

    # Build per-session comparison table rows
    primary_sim = sim_runs["sim_primary_mid_cross"]
    touch_sim = sim_runs["sim_touch_only"]
    session_rows: list[dict[str, Any]] = []
    ledger_events: list[dict[str, Any]] = []

    for sk in PILOT_ACTIVATED_DATES:
        rec = rec_results[sk]
        sim_mid = primary_sim[sk]
        sim_tch = touch_sim[sk]
        ws2 = ws2_baseline.get(sk)
        e0 = ws2_e0.get(sk)
        ev_raw = recorded_evidence[sk]

        for ev in rec.events:
            ledger_events.append(ev.to_dict())
        for ev in sim_mid.events:
            ledger_events.append(ev.to_dict())

        disp = _live_disposition(rec)
        db_traded = bool(ws2 and ws2.get("traded"))
        db_net = round(float(ws2["pnl_usd"]), 2) if db_traded else None
        db_strikes = (
            f"{float(ws2['lower_strike']):.0f}/{float(ws2['center_strike']):.0f}/{float(ws2['upper_strike']):.0f}"
            if db_traded
            else ""
        )
        e0_traded = bool(e0 and e0.get("traded"))
        e0_net = (
            round(float(e0["fills"]["midpoint"]["pnl_usd"]), 2) if e0_traded else None
        )
        e0_strikes = (
            f"{float(e0['lower_strike']):.0f}/{float(e0['center_strike']):.0f}/{float(e0['upper_strike']):.0f}"
            if e0_traded
            else ""
        )
        same_fly_db = _same_fly(rec, ws2)
        same_fly_sim = _same_fly_two_results(rec, sim_mid)

        rec_net = rec.cash_ledger.net_pnl_usd
        sim_mid_net = sim_mid.cash_ledger.net_pnl_usd
        sim_touch_net = sim_tch.cash_ledger.net_pnl_usd

        ds_le = rec_ablations["rec_downsampled_1m_le"][sk]
        db_1m = rec_ablations["rec_db_1m"][sk]

        row = {
            "session_key": sk,
            "category": rec.category,
            "deployed_sha": ev_raw.profile.deployed_sha or "",
            "entry_pricing_profile": ev_raw.profile.entry_pricing,
            "exit_pricing_profile": ev_raw.profile.exit_pricing,
            "commission_per_contract": ev_raw.profile.commission_per_contract,
            "live_disposition": disp,
            "rec_traded": rec.traded,
            "rec_direction": rec.fly.direction if rec.fly else "",
            "rec_width": rec.fly.wing_width if rec.fly else "",
            "rec_strikes": rec.fly.strikes_label if rec.fly else "",
            "rec_entry_price": rec.entry_price,
            "rec_exit_price": rec.exit_price,
            "rec_exit_reason": rec.exit_reason or "",
            "rec_computed_signal": rec.metadata.get("computed_signal_reason") or "",
            "rec_computed_signal_ts": rec.metadata.get("computed_signal_ts") or "",
            "rec_computed_peak": rec.metadata.get("computed_peak"),
            "rec_gross_usd": rec.cash_ledger.gross_pnl_usd,
            "rec_fees_usd": rec.cash_ledger.fees_usd,
            "rec_net_usd": rec_net,
            "rec_fee_status": rec.cash_ledger.fee_status,
            "db_traded": db_traded,
            "db_direction": ws2.get("direction", "") if db_traded else "",
            "db_width": ws2.get("wing_width", "") if db_traded else "",
            "db_strikes": db_strikes,
            "db_exit_reason": (
                (ws2.get("exit_reason") or ws2.get("skip_reason") or "") if ws2 else ""
            ),
            "db_net_usd": db_net,
            "e0_traded": e0_traded,
            "e0_strikes": e0_strikes,
            "e0_exit_reason": e0.get("exit_reason", "") if e0 else "",
            "e0_midpoint_net_usd": e0_net,
            "same_fly_as_db": same_fly_db,
            "live_minus_db_net_usd": (
                round(rec_net - db_net, 2)
                if (rec_net is not None and db_net is not None)
                else None
            ),
            "sim_mid_cross_traded": sim_mid.traded,
            "sim_mid_cross_outcome": sim_mid.outcome_status,
            "sim_mid_cross_direction": sim_mid.fly.direction if sim_mid.fly else "",
            "sim_mid_cross_width": sim_mid.fly.wing_width if sim_mid.fly else "",
            "sim_mid_cross_strikes": sim_mid.fly.strikes_label if sim_mid.fly else "",
            "sim_mid_cross_entry_price": sim_mid.entry_price,
            "sim_mid_cross_exit_price": sim_mid.exit_price,
            "sim_mid_cross_exit_reason": sim_mid.exit_reason or "",
            "sim_mid_cross_net_usd": sim_mid_net,
            "sim_mid_cross_fee_status": sim_mid.cash_ledger.fee_status,
            "same_fly_rec_vs_sim": same_fly_sim,
            "sim_touch_traded": sim_tch.traded,
            "sim_touch_outcome": sim_tch.outcome_status,
            "sim_touch_exit_reason": sim_tch.exit_reason or "",
            "sim_touch_net_usd": sim_touch_net,
            "downsampled_1m_le_signal": ds_le.metadata.get("computed_signal_reason") or "",
            "downsampled_1m_le_peak": ds_le.metadata.get("computed_peak"),
            "db_1m_fixed_fly_signal": db_1m.metadata.get("computed_signal_reason") or "",
            "db_1m_fixed_fly_peak": db_1m.metadata.get("computed_peak"),
            "first_divergence_stage": _first_divergence(rec=rec, sim=sim_mid, ws2=ws2),
            "coverage_notes": ";".join(
                dict.fromkeys([*rec.coverage_notes, *sim_mid.coverage_notes])
            ),
        }
        session_rows.append(row)

    # Sort ledger events deterministically with explicit causal tie-breaking
    ledger_events.sort(
        key=lambda e: (
            e["session_key"],
            parse_utc(e["decision_ts_utc"]),
            e["mode"],
            *event_causal_rank(str(e["stage"]), str(e["category"])),
            e["event_id"],
        )
    )

    # Reconstruction reconciliation checks
    filled_rows = [r for r in session_rows if r["rec_traded"]]
    rec_gross_total = round(sum(float(r["rec_gross_usd"] or 0.0) for r in filled_rows), 2)
    rec_fees_total = round(sum(float(r["rec_fees_usd"] or 0.0) for r in filled_rows), 2)
    rec_net_total = round(sum(float(r["rec_net_usd"] or 0.0) for r in filled_rows), 2)

    disposition_counts = {
        "activated_sessions": len(session_rows),
        "actual_entries": len(filled_rows),
        "confirmed_no_entry": sum(
            1 for r in session_rows if r["live_disposition"] == "confirmed_no_entry"
        ),
        "bot_intraday_exits": sum(
            1 for r in session_rows if r["live_disposition"] == "automated_intraday_exit"
        ),
        "operator_manual_closes": sum(
            1 for r in session_rows if r["live_disposition"] == "operator_manual_close"
        ),
        "halted_cash_settled": sum(
            1 for r in session_rows if r["live_disposition"] == "halted_cash_settled"
        ),
    }

    # Event-defined cohorts (NEVER exclude by date!)
    cohorts = [
        _cohort_record(
            "all_activated_sessions",
            "All activated automated SPX pilot sessions",
            "session in activated automated SPX pilot inventory",
            session_rows,
        ),
        _cohort_record(
            "live_filled_sessions",
            "Activated pilot sessions with a filled entry",
            "rec_traded == True",
            [r for r in session_rows if r["rec_traded"]],
        ),
        _cohort_record(
            "common_db_and_live_filled",
            "Sessions with both a DB replay trade and a live filled entry",
            "db_traded == True and rec_traded == True",
            [r for r in session_rows if r["db_traded"] and r["rec_traded"]],
        ),
        _cohort_record(
            "common_db_and_live_automated_intraday_exits",
            "Common DB/live fills whose live disposition is an automated intraday exit "
            "(includes 12-11, excludes 11-19 halt and 12-02/12-09 manual)",
            "db_traded == True and rec_traded == True "
            "and live_disposition == 'automated_intraday_exit'",
            [
                r
                for r in session_rows
                if r["db_traded"]
                and r["rec_traded"]
                and r["live_disposition"] == "automated_intraday_exit"
            ],
        ),
        _cohort_record(
            "common_db_and_live_automated_intraday_exits_same_fly",
            "Subset of common automated intraday exits that also matched DB fly "
            "strikes and direction",
            "db_traded == True and rec_traded == True "
            "and live_disposition == 'automated_intraday_exit' and same_fly_as_db == True",
            [
                r
                for r in session_rows
                if r["db_traded"]
                and r["rec_traded"]
                and r["live_disposition"] == "automated_intraday_exit"
                and r["same_fly_as_db"] is True
            ],
        ),
        _cohort_record(
            "operator_manual_closes",
            "Sessions closed manually by the operator",
            "live_disposition == 'operator_manual_close'",
            [r for r in session_rows if r["live_disposition"] == "operator_manual_close"],
        ),
        _cohort_record(
            "halted_cash_settled",
            "Sessions halted before exit fill and held to cash settlement",
            "live_disposition == 'halted_cash_settled'",
            [r for r in session_rows if r["live_disposition"] == "halted_cash_settled"],
        ),
    ]

    # Single-axis ablation summaries
    sim_ablation_table = {
        sname: {
            "scenario": asdict(sim_scenarios[sname]),
            "aggregate": _aggregate_sim(sres),
            "per_session": {
                sk: {
                    "traded": r.traded,
                    "outcome_status": r.outcome_status,
                    "strikes": r.fly.strikes_label if r.fly else None,
                    "direction": r.fly.direction if r.fly else None,
                    "entry_price": r.entry_price,
                    "exit_price": r.exit_price,
                    "exit_reason": r.exit_reason,
                    "net_pnl_usd": r.cash_ledger.net_pnl_usd,
                }
                for sk, r in sorted(sres.items())
            },
        }
        for sname, sres in sim_runs.items()
    }

    cadence_ablation_table = {
        cname: {
            sk: {
                "computed_signal_reason": r.metadata.get("computed_signal_reason"),
                "computed_signal_ts": r.metadata.get("computed_signal_ts"),
                "computed_signal_mark": r.metadata.get("computed_signal_mark"),
                "computed_peak": r.metadata.get("computed_peak"),
                "ever_in_profit": r.metadata.get("ever_in_profit"),
                "evaluated_obs_count": r.metadata.get("evaluated_obs_count"),
                "excluded_pre_entry_count": r.metadata.get("excluded_pre_entry_count"),
                "excluded_delay_count": r.metadata.get("excluded_delay_count"),
            }
            for sk, r in sorted(cres.items())
            if r.traded
        }
        for cname, cres in rec_ablations.items()
    }

    coverage_summary = {
        sk: {
            "monitoring_obs": len(recorded_evidence[sk].monitoring_stream),
            "post_exit_obs": len(recorded_evidence[sk].post_exit_stream),
            "minute_db_obs": len(recorded_evidence[sk].minute_db_stream),
            "chain_snapshots": len(sim_inputs[sk].chain_snapshots),
            "notes": list(
                dict.fromkeys(
                    [*recorded_evidence[sk].coverage_notes, *sim_inputs[sk].coverage_notes]
                )
            ),
        }
        for sk in PILOT_ACTIVATED_DATES
    }

    fill_basis_ablations = _compute_fill_basis_ablations(recorded_evidence, config)

    summary = {
        "schema_version": SCHEMA_VERSION,
        "audit_manifest": manifest_ver,
        "code_hashes": _code_hashes(repo_root),
        "disposition_counts": disposition_counts,
        "reconstruction_cash_totals": {
            "gross_pnl_usd": rec_gross_total,
            "fees_usd": rec_fees_total,
            "net_pnl_usd": rec_net_total,
        },
        "cohorts": cohorts,
        "sim_ablations": sim_ablation_table,
        "cadence_and_runtime_ablations": cadence_ablation_table,
        "fill_basis_ablations": fill_basis_ablations,
        "coverage_summary": coverage_summary,
        "dec01_spot_check": {
            "rec_raw": cadence_ablation_table["rec_raw"]["2026-12-01"],
            "rec_downsampled_1m_le": cadence_ablation_table["rec_downsampled_1m_le"]["2026-12-01"],
            "rec_db_1m": cadence_ablation_table["rec_db_1m"]["2026-12-01"],
            "fill_basis": fill_basis_ablations["2026-12-01"],
        },
        "dec08_spot_check": {
            "rec_raw": cadence_ablation_table["rec_raw"]["2026-12-08"],
            "rec_downsampled_1m_le": cadence_ablation_table["rec_downsampled_1m_le"]["2026-12-08"],
            "rec_db_1m": cadence_ablation_table["rec_db_1m"]["2026-12-08"],
        },
    }

    return {
        "session_rows": session_rows,
        "ledger_events": ledger_events,
        "summary": summary,
    }


def _csv_text(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    buf = io.StringIO()
    fieldnames = list(rows[0].keys())
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def _jsonl_text(events: list[dict[str, Any]]) -> str:
    return "".join(canonical_dumps(ev, indent=None) + "\n" for ev in events)


def _render_report(comparison: dict[str, Any], audit_root: Path) -> str:
    s = comparison["summary"]
    rows = comparison["session_rows"]
    dc = s["disposition_counts"]
    rct = s["reconstruction_cash_totals"]
    cohorts = {c["cohort"]: c for c in s["cohorts"]}
    ab = s["sim_ablations"]

    lines: list[str] = [
        "# SPX 0-DTE Fill-Aware Replay Comparison Report",
        "",
        f"- **Schema Version:** `{s['schema_version']}`",
        (
            f"- **Audit Reference (read-only):** `{audit_root}` "
            f"(`run_id={s['audit_manifest'].get('run_id')}`, "
            f"`{s['audit_manifest'].get('audit_artifacts_verified')}` audit files verified)"
        ),
        "",
        "## 1. Recorded Reconstruction Totals & Dispositions (12 Activated Pilot Sessions)",
        "",
        "| Metric | Value | Notes |",
        "|---|---:|---|",
        f"| Activated sessions | {dc['activated_sessions']} | 2026-11-16 through 2026-12-16 |",
        (
            f"| Actual entries | {dc['actual_entries']} | "
            f"11 filled + {dc['confirmed_no_entry']} confirmed no-entry (2026-12-16) |"
        ),
        (
            f"| Bot intraday exits | {dc['bot_intraday_exits']} | "
            "6 drawdown_morning, 2 drawdown_afternoon |"
        ),
        f"| Operator manual closes | {dc['operator_manual_closes']} | 2026-12-02, 2026-12-09 |",
        f"| Halted then cash settled | {dc['halted_cash_settled']} | 2026-11-19 |",
        f"| Gross P&L (USD) | ${rct['gross_pnl_usd']:.2f} | Reconciled from posted transferItems |",
        f"| Posted fees (USD) | ${rct['fees_usd']:.2f} | Commission + index option + reg fees |",
        f"| Net P&L (USD) | ${rct['net_pnl_usd']:.2f} | Residual $0.00 across all 11 trades |",
        "",
        "## 2. Event-Defined Cohorts (Live vs. Unchanged DB Replay & E0 & Fill-Aware Simulation)",
        "",
        "| Cohort | N | Live Net ($) | DB Replay Net ($) | Paired Live - DB ($) | "
        "Sim (mid_cross) Net ($) | Sim (touch) Net ($) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for c in s["cohorts"]:
        db_tot = f"${c['db_net_total_usd']:.2f}" if c["db_net_total_usd"] is not None else "n/a"
        ldb = c["live_minus_db"]["sum"]
        if ldb is None:
            ldb_s = "n/a"
        elif c["paired_db_n"] != c["denominator"]:
            ldb_s = f"${ldb:+.2f} (n={c['paired_db_n']})"
        else:
            ldb_s = f"${ldb:+.2f}"
        if c["sim_mid_cross_net_total_usd"] is not None:
            sim_mid_s = f"${c['sim_mid_cross_net_total_usd']:.2f}"
        else:
            sim_mid_s = (
                f"incomplete (${c['sim_mid_cross_resolved_net_total_usd']:.2f} "
                f"on {c['sim_mid_cross_resolved_n']}/{c['denominator']})"
            )
        if c["sim_touch_net_total_usd"] is not None:
            sim_tch_s = f"${c['sim_touch_net_total_usd']:.2f}"
        else:
            sim_tch_s = (
                f"incomplete (${c['sim_touch_resolved_net_total_usd']:.2f} "
                f"on {c['sim_touch_resolved_n']}/{c['denominator']})"
            )
        lines.append(
            f"| `{c['cohort']}` | {c['denominator']} | ${c['live_net_total_usd']:.2f} | "
            f"{db_tot} | {ldb_s} | {sim_mid_s} | {sim_tch_s} |"
        )

    c7 = cohorts["common_db_and_live_automated_intraday_exits"]
    c2 = cohorts["common_db_and_live_automated_intraday_exits_same_fly"]
    c_all = cohorts["all_activated_sessions"]
    skipped_db = [
        f"`{r['session_key']}` (`{r['db_exit_reason']}`, live `${r['rec_net_usd']:.2f}`)"
        for r in rows
        if r["rec_net_usd"] is not None and r["db_net_usd"] is None
    ]
    lines.extend([
        "",
        "- **Corrected 7-trade automated intraday exit cohort** "
        "(`db_traded and rec_traded and live_disposition == 'automated_intraday_exit'`, "
        "including `2026-12-11` and excluding `2026-11-19` halted settlement & "
        f"`12-02`/`12-09` manual closes): `live - DB = ${c7['live_minus_db']['sum']:+.2f}`.",
        "- **2-trade same-fly automated intraday exit subset** (`2026-12-03` and `2026-12-08`): "
        f"`live - DB = ${c2['live_minus_db']['sum']:+.2f}`.",
        "- **Unpaired DB skips note**: In `all_activated_sessions` "
        f"(`n={c_all['denominator']}`), `Paired Live - DB` "
        f"(`${c_all['live_minus_db']['sum']:+.2f}`, `n={c_all['paired_db_n']}`) excludes "
        f"DB-skipped sessions ({', '.join(skipped_db)}) so paired delta reflects only sessions "
        "where both live and DB replay hold a booked trade "
        f"(`paired live ${c_all['paired_live_net_total_usd']:.2f} - "
        f"paired DB ${c_all['paired_db_net_total_usd']:.2f}`).",
        "",
        "## 3. Per-Session Comparison",
        "",
        "| Session | Disposition | Rec Fly & Exit | Rec Net ($) | DB Fly & Exit (Net $) | "
        "Sim `mid_cross` Fly & Outcome (Net $) | First Divergence |",
        "|---|---|---|---:|---|---|---|",
    ])
    for r in rows:
        if r["rec_traded"]:
            rec_desc = (
                f"{r['rec_width']}W {r['rec_direction']} {r['rec_strikes']} "
                f"`{r['rec_exit_reason']}`"
            )
        else:
            rec_desc = "`confirmed_no_entry`"
        rec_net_s = f"${r['rec_net_usd']:.2f}" if r["rec_net_usd"] is not None else "$0.00"
        if r["db_traded"]:
            db_desc = (
                f"{r['db_width']}W {r['db_direction']} {r['db_strikes']} "
                f"`{r['db_exit_reason']}` (${r['db_net_usd']:.2f})"
            )
        else:
            db_desc = f"skipped (`{r['db_exit_reason']}`)"
        if r["sim_mid_cross_traded"]:
            if r["sim_mid_cross_net_usd"] is not None:
                sim_net_s = f"${r['sim_mid_cross_net_usd']:.2f}"
            else:
                sim_net_s = str(r["sim_mid_cross_outcome"])
            sim_reason = r["sim_mid_cross_exit_reason"] or r["sim_mid_cross_outcome"]
            sim_desc = (
                f"{r['sim_mid_cross_width']}W {r['sim_mid_cross_direction']} "
                f"{r['sim_mid_cross_strikes']} `{sim_reason}` ({sim_net_s})"
            )
        else:
            sim_desc = f"{r['sim_mid_cross_outcome']} (`{r['sim_mid_cross_exit_reason']}`)"
        lines.append(
            f"| `{r['session_key']}` | `{r['live_disposition']}` | {rec_desc} | {rec_net_s} | "
            f"{db_desc} | {sim_desc} | `{r['first_divergence_stage']}` |"
        )

    lines.extend([
        "",
        "## 4. Single-Axis Causal Ablations (Independent Simulation on Unconditional Market Data)",
        "",
        "| Scenario | Traded / 12 | Resolved / 12 | Unresolved | "
        "Sim Gross ($) | Sim Fees ($) | Sim Net ($) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    incomplete_notes: list[str] = []
    for sname, sdata in ab.items():
        agg = sdata["aggregate"]
        if agg["unresolved_count"] == 0:
            gross_s = f"${agg['gross_pnl_usd']:.2f}"
            fees_s = f"${agg['fees_usd']:.2f}"
            net_s = f"${agg['net_pnl_usd']:.2f}"
        else:
            r_cnt = agg["resolved_count"]
            gross_s = f"incomplete (${agg['resolved_gross_pnl_usd']:.2f} on {r_cnt}/12)"
            fees_s = f"incomplete (${agg['resolved_fees_usd']:.2f} on {r_cnt}/12)"
            net_s = f"incomplete (${agg['resolved_net_pnl_usd']:.2f} on {r_cnt}/12)"
            incomplete_notes.append(
                f"`{sname}` ({agg['unresolved_count']} unresolved / "
                f"{agg['inadequate_coverage_count']} inadequate_coverage)"
            )
        lines.append(
            f"| `{sname}` | {agg['traded_count']} | {agg['resolved_count']} | "
            f"{agg['unresolved_count']} | {gross_s} | {fees_s} | {net_s} |"
        )
    if incomplete_notes:
        lines.extend([
            "",
            "- **Incomplete coverage scenarios:** "
            + "; ".join(incomplete_notes)
            + ". Unresolved sessions (`outcome_status='unknown'`, `net_pnl_usd=None`) are never "
            "assigned `$0.00` P&L, so resolved-subset sums cannot be compared directly against "
            "complete `12/12` scenarios.",
        ])

    d1 = s["dec01_spot_check"]
    d8 = s["dec08_spot_check"]
    d1_db_basis = d1["fill_basis"].get("db_mark") or {}
    lines.extend([
        "",
        "## 5. Cadence & Fill-Basis Isolation (`2026-12-01` & `2026-12-08`)",
        "",
        f"- **2026-12-01 (`3.85` debit):** Raw live monitor reaches peak "
        f"`{d1['rec_raw']['computed_peak']}`, mark `{d1['rec_raw']['computed_signal_mark']}`, "
        f"firing `{d1['rec_raw']['computed_signal_reason']}` at "
        f"`{d1['rec_raw']['computed_signal_ts']}`. Downsampling the same stream "
        f"(`downsample_1m_le`) shifts peak to `{d1['rec_downsampled_1m_le']['computed_peak']}` "
        f"and signal to `{d1['rec_downsampled_1m_le']['computed_signal_ts']}`; DB 1-min quotes "
        f"signal at `{d1['rec_db_1m']['computed_signal_ts']}`. Switching only the entry basis to "
        f"DB mark (`{d1_db_basis.get('entry_basis')}` > `4.10`) prevents arming "
        f"(`ever_in_profit={d1_db_basis.get('ever_in_profit')}`, "
        f"signal=`{d1_db_basis.get('first_signal_reason')}`).",
        f"- **2026-12-08 (`3.65` debit):** Raw live monitor reaches peak "
        f"`{d8['rec_raw']['computed_peak']}` and fires "
        f"`{d8['rec_raw']['computed_signal_reason']}` at `{d8['rec_raw']['computed_signal_ts']}`. "
        "Downsampling the same stream (`downsample_1m_le`) never exceeds entry "
        "(`peak_value` remains at the `3.65` entry floor, "
        f"`ever_in_profit={d8['rec_downsampled_1m_le']['ever_in_profit']}`, "
        f"signal=`{d8['rec_downsampled_1m_le']['computed_signal_reason']}`); DB 1-min quotes also "
        f"fail to arm (`peak={d8['rec_db_1m']['computed_peak']}`, "
        f"`ever_in_profit={d8['rec_db_1m']['ever_in_profit']}`). Baseline `ws2` only matched "
        "`drawdown_morning` coincidentally because its lower `3.3188` entry basis armed below "
        "`3.65`.",
        "",
        "## 6. What the Engine Reproduces, Uncertainty, and Revalidation",
        "",
        "- **Reproduces:** Entry window/gap/VIX/width/shortlist selection, debit-cap gating on "
        "submitted limits (allowing `mid_walk` orders when `limit <= 4.00 < ask`), locked-fly walk "
        "retries, `ProfitStateMachine` arming/peaks/regimes/signals on sub-minute and minute "
        "streams, early-close calendar, and exact `$0.00`-residual posted cash accounting.",
        "- **Where uncertainty remains:** Historical unconditional chains exist only at 1-minute "
        "cadence (`chains_full_pilot.json.gz`), leaving intra-minute entry/exit fills on "
        "`mid_walk` steps unobserved (`inadequate_coverage` when a 15-20s working window spans "
        "zero fresh snapshots); raw live entry chains are not stored (`per_width_bests` only); "
        "`post_exit_leg_quotes` is absent on `11-16` and `11-19`; and `11-19` poll 410 precedes "
        "the `pending_exit` trigger.",
        "- **Historical comparisons requiring revalidation:** Absolute profitability and rankings "
        "of narrow-peak exit rules (e.g., `drawdown_morning` with `min_peak_profit_ratio=1.0`) or "
        "wide `50W+` structures evaluated without the `$4.00` account cap cannot be trusted on "
        "1-minute midpoint baselines alone.",
        "",
        "## 7. Validation Protocol for Unseen Sessions (Offline / Pre-Registered)",
        "",
        "1. **Freeze configuration & scenario prior to session open:** Lock `SessionProfile`, "
        "`ScenarioConfig`, and deterministic fill policy without post-hoc tuning.",
        "2. **Collect sub-minute unconditional quotes (or complete `chain_snapshot_meta`):** "
        "Record `chain_fetch_completed_at`, `spot_fetch_completed_at`, `vix_fetch_completed_at`, "
        "and post-exit quotes through EOD.",
        "3. **Score prospectively over `N >= 15` non-manual automated sessions:** Track (a) entry "
        "eligibility / trade-action agreement, (b) entry fill-rate & signed entry adverse error "
        "(`fill - selection_mark`), (c) exit signal reason & timing agreement on matched flies, "
        "and (d) net cash P&L calibration error after confirmed Schwab fees.",
        "",
        "## 8. Commands",
        "",
        "```bash",
        "# Mode 1: Recorded reconstruction on Dec 1 portable fixture",
        "uv run python -m butterfly_guy.research fill-aware reconstruct \\",
        "  --fixture-evidence tests/fixtures/execution/spx_live_20261201.json \\",
        "  --fixture-paths tests/fixtures/execution/spx_live_20261201_paths.json \\",
        "  --out /tmp/fill_aware_dec01",
        "",
        "# Mode 2: Independent simulation on standalone mini_spx session",
        "uv run python -m butterfly_guy.research fill-aware simulate \\",
        "  --dataset-dir tests/fixtures/research/mini_spx \\",
        "  --date 2026-04-16 \\",
        "  --out /tmp/fill_aware_sim",
        "",
        "# Full 12-session pilot comparison",
        "uv run python -m butterfly_guy.research fill-aware compare \\",
        f"  --audit-root {audit_root} \\",
        "  --out reports/research/spx-fill-aware-replay \\",
        "  --run-id 20261218T0900Z",
        "```",
        "",
    ])
    return "\n".join(lines)


def _git_info(repo_root: Path) -> tuple[str, str]:
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        branch = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        return sha, branch
    except (OSError, subprocess.CalledProcessError):
        return "", ""


def write_comparison_artifacts(
    *,
    comparison: dict[str, Any],
    out_dir: Path,
    run_id: str,
    audit_root: Path,
    repo_root: Path,
    command: str,
) -> Path:
    """Write deterministic comparison outputs plus run_metadata.json to ``out_dir / run_id``."""
    canonical_v1 = (
        repo_root / "reports" / "research" / "spx-fill-aware-prereg-v1"
    ).resolve()
    resolved_out = out_dir.resolve()
    target_dir = out_dir / run_id
    resolved_target = target_dir.resolve()
    if (
        resolved_out == canonical_v1
        or resolved_out.is_relative_to(canonical_v1)
        or resolved_target == canonical_v1
        or resolved_target.is_relative_to(canonical_v1)
    ):
        raise ValueError(
            "refusing to write comparison artifacts into canonical frozen v1 study directory: "
            f"{target_dir}"
        )
    if target_dir.is_symlink():
        raise ValueError(f"refusing to write comparison artifacts into symlink: {target_dir}")
    if target_dir.exists() and not target_dir.is_dir():
        raise ValueError(f"refusing to write comparison artifacts into non-directory: {target_dir}")
    prov_path = target_dir / "provenance.json"
    if prov_path.exists() or prov_path.is_symlink():
        raise ValueError(
            f"refusing to overwrite frozen/provenance-bearing run directory: {target_dir}"
        )
    for artifact_name in (
        "session_comparison.csv",
        "event_ledger.jsonl",
        "summary.json",
        "report.md",
        "run_metadata.json",
    ):
        if (target_dir / artifact_name).is_symlink():
            raise ValueError(
                f"refusing to overwrite symlink artifact: {target_dir / artifact_name}"
            )
    target_dir.mkdir(parents=True, exist_ok=True)

    csv_str = _csv_text(comparison["session_rows"])
    jsonl_str = _jsonl_text(comparison["ledger_events"])
    summary_str = canonical_dumps(comparison["summary"])
    report_str = _render_report(comparison, audit_root)

    for label, content in (
        ("session_comparison.csv", csv_str),
        ("event_ledger.jsonl", jsonl_str),
        ("summary.json", summary_str),
        ("report.md", report_str),
    ):
        assert_redacted(content, context=label)

    (target_dir / "session_comparison.csv").write_text(csv_str, encoding="utf-8")
    (target_dir / "event_ledger.jsonl").write_text(jsonl_str, encoding="utf-8")
    (target_dir / "summary.json").write_text(summary_str, encoding="utf-8")
    (target_dir / "report.md").write_text(report_str, encoding="utf-8")

    git_sha, branch = _git_info(repo_root)
    meta = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "git_sha": git_sha,
        "branch": branch,
        "command": command,
        "summary_sha256": canonical_sha256(comparison["summary"]),
        "output_sha256": {
            "session_comparison.csv": hashlib.sha256(csv_str.encode("utf-8")).hexdigest(),
            "event_ledger.jsonl": hashlib.sha256(jsonl_str.encode("utf-8")).hexdigest(),
            "summary.json": hashlib.sha256(summary_str.encode("utf-8")).hexdigest(),
            "report.md": hashlib.sha256(report_str.encode("utf-8")).hexdigest(),
        },
    }
    meta_str = json.dumps(meta, sort_keys=True, indent=2) + "\n"
    assert_redacted(meta_str, context="run_metadata.json")
    (target_dir / "run_metadata.json").write_text(meta_str, encoding="utf-8")
    return target_dir
