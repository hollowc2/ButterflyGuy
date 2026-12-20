"""Research-only CLI for SPX 0-DTE fill-aware offline replay."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import logging
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import structlog

from butterfly_guy.research.fill_aware.models import (
    ScenarioConfig,
    SessionReplayResult,
    assert_redacted,
    canonical_dumps,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_CONFIG = REPO_ROOT / "configs" / "config.yaml"
DEFAULT_AUDIT_ROOT = (
    REPO_ROOT / "reports" / "research" / "spx-live-replay-audit" / "20261218T0500Z"
)


@contextlib.contextmanager
def _quiet_logs() -> Iterator[None]:
    saved = structlog.get_config()
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR),
    )
    try:
        yield
    finally:
        structlog.configure(**saved)


def _write_single_result(
    *,
    result: SessionReplayResult,
    out_dir: Path,
    run_id: str,
    command: str,
    extra_metadata: dict[str, Any] | None = None,
) -> Path:
    target = out_dir / run_id
    target.mkdir(parents=True, exist_ok=True)
    summary_payload = {
        "session_key": result.session_key,
        "mode": result.mode,
        "scenario_id": result.scenario_id,
        "category": result.category,
        "outcome_status": result.outcome_status,
        "traded": result.traded,
        "fly": result.fly,
        "entry_ts": result.entry_ts,
        "entry_price": result.entry_price,
        "exit_ts": result.exit_ts,
        "exit_price": result.exit_price,
        "exit_reason": result.exit_reason,
        "cash_ledger": result.cash_ledger,
        "entry_lifecycle": result.entry_lifecycle,
        "position_result": result.position_result,
        "discrepancies": result.discrepancies,
        "coverage_notes": result.coverage_notes,
        "metadata": result.metadata,
    }
    summary_str = canonical_dumps(summary_payload)
    events_str = "".join(
        canonical_dumps(ev.to_dict(), indent=None) + "\n" for ev in result.events
    )
    assert_redacted(summary_str, context="result.json")
    assert_redacted(events_str, context="event_ledger.jsonl")
    (target / "result.json").write_text(summary_str, encoding="utf-8")
    (target / "event_ledger.jsonl").write_text(events_str, encoding="utf-8")

    meta_payload = {
        "run_id": run_id,
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "command": command,
        **(extra_metadata or {}),
    }
    (target / "run_metadata.json").write_text(
        json.dumps(meta_payload, sort_keys=True, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    return target


def cmd_reconstruct(args: argparse.Namespace) -> int:
    with _quiet_logs():
        return _cmd_reconstruct_impl(args)


def _cmd_reconstruct_impl(args: argparse.Namespace) -> int:
    from butterfly_guy.core.config import load_config
    from butterfly_guy.research.fill_aware.engine import run_recorded_reconstruction
    from butterfly_guy.research.fill_aware.evidence import (
        load_dec01_fixture,
        load_pilot_audit_bundle,
    )

    config = load_config(Path(args.config))
    scenario = ScenarioConfig(
        scenario_id=f"reconstruct_{args.cadence}_{args.arming_policy}",
        arming_policy=args.arming_policy,
        monitor_cadence=args.cadence,
        apply_finding11_delay=bool(args.apply_finding11_delay),
    )

    if args.fixture_evidence:
        if not args.fixture_paths:
            raise SystemExit("--fixture-paths is required with --fixture-evidence")
        ev, parity = load_dec01_fixture(
            Path(args.fixture_evidence),
            Path(args.fixture_paths),
            Path(args.config),
        )
        res = run_recorded_reconstruction(
            ev,
            config,
            scenario,
            use_minute_stream=(args.cadence == "db_1m"),
        )
        out_path = _write_single_result(
            result=res,
            out_dir=Path(args.out),
            run_id=args.run_id or f"reconstruct_{res.session_key}",
            command=" ".join(shlex.quote(x) for x in sys.argv),
        )
        print(
            json.dumps(
                {
                    "session_key": res.session_key,
                    "outcome_status": res.outcome_status,
                    "exit_reason": res.exit_reason,
                    "computed_signal": res.metadata.get("computed_signal_reason"),
                    "computed_signal_ts": res.metadata.get("computed_signal_ts"),
                    "computed_peak": res.metadata.get("computed_peak"),
                    "net_pnl_usd": res.cash_ledger.net_pnl_usd,
                    "shortlist_parity_available": bool(parity),
                    "written": str(out_path),
                },
                indent=2,
            )
        )
        return 0

    audit_root = Path(args.audit_root)
    bundle = load_pilot_audit_bundle(audit_root, REPO_ROOT, config)
    recorded_map = bundle["recorded_evidence"]
    dates = [args.date] if args.date else sorted(recorded_map)
    results: list[dict[str, Any]] = []
    out_base = Path(args.out)
    run_id = args.run_id or "reconstruct_pilot"
    for d in dates:
        if d not in recorded_map:
            raise SystemExit(f"session {d} not found in audit bundle")
        res = run_recorded_reconstruction(
            recorded_map[d],
            config,
            scenario,
            use_minute_stream=(args.cadence == "db_1m"),
        )
        _write_single_result(
            result=res,
            out_dir=out_base / run_id,
            run_id=d,
            command=" ".join(shlex.quote(x) for x in sys.argv),
        )
        results.append(
            {
                "session_key": d,
                "outcome_status": res.outcome_status,
                "exit_reason": res.exit_reason,
                "computed_signal": res.metadata.get("computed_signal_reason"),
                "gross_usd": res.cash_ledger.gross_pnl_usd,
                "fees_usd": res.cash_ledger.fees_usd,
                "net_usd": res.cash_ledger.net_pnl_usd,
            }
        )
    print(json.dumps({"sessions": results, "out": str(out_base / run_id)}, indent=2))
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    with _quiet_logs():
        return _cmd_simulate_impl(args)


def _cmd_simulate_impl(args: argparse.Namespace) -> int:
    from butterfly_guy.core.config import load_config
    from butterfly_guy.research.fill_aware.engine import run_independent_simulation
    from butterfly_guy.research.fill_aware.evidence import (
        load_pilot_audit_bundle,
        load_research_dataset_session,
        load_standalone_session_json,
        load_subminute_session,
    )

    config = load_config(Path(args.config))
    scenario = ScenarioConfig(
        scenario_id=args.scenario_id,
        availability_policy=args.availability_policy,
        prev_close_policy=args.prev_close_policy,
        entry_policy_mode=args.entry_policy,
        enforce_live_debit_cap=not args.no_debit_cap,
        fill_policy=args.fill_policy,
        arming_policy=args.arming_policy,
        monitor_cadence=args.cadence,
        apply_finding11_delay=bool(args.apply_finding11_delay),
    )

    profile_overrides = None
    if args.profile_overrides:
        if not args.subminute_dir:
            raise SystemExit("--profile-overrides is supported only with --subminute-dir")
        profile_overrides = json.loads(Path(args.profile_overrides).read_text(encoding="utf-8"))
        if not isinstance(profile_overrides, dict):
            raise SystemExit("--profile-overrides must be a JSON object")

    if args.session_json:
        sim_input = load_standalone_session_json(Path(args.session_json), config)
    elif args.subminute_dir:
        sub_path = Path(args.subminute_dir)
        sub_date = dt.date.fromisoformat(args.date) if args.date else None
        if sub_path.is_dir() and sub_date is None:
            raise SystemExit("--date YYYY-MM-DD is required with --subminute-dir directory")
        sim_input = load_subminute_session(
            sub_path, sub_date, config, profile_overrides=profile_overrides
        )
    elif args.dataset_dir:
        if not args.date:
            raise SystemExit("--date YYYY-MM-DD is required with --dataset-dir")
        sim_input = load_research_dataset_session(
            Path(args.dataset_dir),
            dt.date.fromisoformat(args.date),
            config,
        )
    elif args.audit_root:
        if not args.date:
            raise SystemExit("--date YYYY-MM-DD is required with --audit-root in simulate")
        bundle = load_pilot_audit_bundle(Path(args.audit_root), REPO_ROOT, config)
        if args.date not in bundle["simulation_inputs"]:
            raise SystemExit(f"session {args.date} not found in audit bundle")
        sim_input = bundle["simulation_inputs"][args.date]
    else:
        raise SystemExit(
            "provide one of --session-json, --subminute-dir, --dataset-dir, or --audit-root"
        )

    res = run_independent_simulation(sim_input, config, scenario)
    out_path = _write_single_result(
        result=res,
        out_dir=Path(args.out),
        run_id=args.run_id or f"simulate_{res.session_key}_{scenario.scenario_id}",
        command=" ".join(shlex.quote(x) for x in sys.argv),
        extra_metadata={"session_profile": sim_input.profile.__dict__},
    )
    print(
        json.dumps(
            {
                "session_key": res.session_key,
                "scenario_id": res.scenario_id,
                "traded": res.traded,
                "outcome_status": res.outcome_status,
                "strikes": res.fly.strikes_label if res.fly else None,
                "direction": res.fly.direction if res.fly else None,
                "entry_price": res.entry_price,
                "exit_price": res.exit_price,
                "exit_reason": res.exit_reason,
                "net_pnl_usd": res.cash_ledger.net_pnl_usd,
                "written": str(out_path),
            },
            indent=2,
        )
    )
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    with _quiet_logs():
        return _cmd_compare_impl(args)


def _cmd_compare_impl(args: argparse.Namespace) -> int:
    from butterfly_guy.core.config import load_config
    from butterfly_guy.research.fill_aware.comparison import (
        build_pilot_comparison,
        write_comparison_artifacts,
    )

    config = load_config(Path(args.config))
    audit_root = Path(args.audit_root)
    comparison = build_pilot_comparison(
        audit_root=audit_root,
        repo_root=REPO_ROOT,
        config=config,
    )
    run_id = args.run_id or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%MZ")
    out_dir = write_comparison_artifacts(
        comparison=comparison,
        out_dir=Path(args.out),
        run_id=run_id,
        audit_root=audit_root,
        repo_root=REPO_ROOT,
        command=" ".join(shlex.quote(x) for x in sys.argv),
    )
    s = comparison["summary"]
    print(
        json.dumps(
            {
                "out_dir": str(out_dir),
                "disposition_counts": s["disposition_counts"],
                "reconstruction_cash_totals": s["reconstruction_cash_totals"],
                "cohorts": [
                    {
                        "cohort": c["cohort"],
                        "n": c["denominator"],
                        "live_minus_db_sum": c["live_minus_db"]["sum"],
                    }
                    for c in s["cohorts"]
                ],
            },
            indent=2,
        )
    )
    return 0


def _add_shared_scenario_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument(
        "--arming-policy",
        choices=("live_ge_breakeven", "strict_gt_entry", "live_restart_persisted_gt_entry"),
        default="live_ge_breakeven",
    )
    p.add_argument(
        "--cadence",
        choices=("raw", "downsample_1m_le", "downsample_1m_first", "db_1m"),
        default="raw",
    )
    p.add_argument("--apply-finding11-delay", action="store_true")
    p.add_argument("--run-id", default=None)


def _attach_subcommands(sub: argparse._SubParsersAction) -> None:
    rec = sub.add_parser("reconstruct", help="Mode 1: replay recorded contract/fill/quotes")
    _add_shared_scenario_args(rec)
    rec.add_argument("--fixture-evidence", default=None)
    rec.add_argument("--fixture-paths", default=None)
    rec.add_argument("--audit-root", default=str(DEFAULT_AUDIT_ROOT))
    rec.add_argument("--date", default=None, help="optional YYYY-MM-DD session filter")
    rec.add_argument(
        "--out", default=str(REPO_ROOT / "reports" / "research" / "spx-fill-aware-replay")
    )
    rec.set_defaults(func=cmd_reconstruct)

    sim = sub.add_parser("simulate", help="Mode 2: independent causal simulation")
    _add_shared_scenario_args(sim)
    sim.add_argument("--session-json", default=None)
    sim.add_argument(
        "--subminute-dir",
        default=None,
        help="spx_subminute_v1 directory (with --date) or .jsonl[.zst] file",
    )
    sim.add_argument(
        "--profile-overrides",
        default=None,
        help="JSON object of SessionProfile overrides (with --subminute-dir only)",
    )
    sim.add_argument("--dataset-dir", default=None)
    sim.add_argument("--audit-root", default=None)
    sim.add_argument("--date", default=None, help="YYYY-MM-DD")
    sim.add_argument("--scenario-id", default="sim_cli")
    sim.add_argument(
        "--availability-policy",
        choices=("wait_for_complete", "fixed_clock_causal", "recorded_snapshot_ts"),
        default="wait_for_complete",
    )
    sim.add_argument(
        "--prev-close-policy",
        choices=("trading_day_only", "latest_prior_row", "strict_prev_trading_day_reject"),
        default="trading_day_only",
    )
    sim.add_argument(
        "--entry-policy",
        choices=("session_profile", "ask", "mid_walk"),
        default="session_profile",
    )
    sim.add_argument(
        "--fill-policy",
        choices=("mid_cross_deterministic", "touch_only"),
        default="mid_cross_deterministic",
    )
    sim.add_argument("--no-debit-cap", action="store_true")
    sim.add_argument(
        "--out", default=str(REPO_ROOT / "reports" / "research" / "spx-fill-aware-replay")
    )
    sim.set_defaults(func=cmd_simulate)

    cmp_p = sub.add_parser(
        "compare", help="Compare DB replay, E0, Mode 1, and Mode 2 across 12 pilot sessions"
    )
    cmp_p.add_argument("--config", default=str(DEFAULT_CONFIG))
    cmp_p.add_argument("--audit-root", default=str(DEFAULT_AUDIT_ROOT))
    cmp_p.add_argument(
        "--out", default=str(REPO_ROOT / "reports" / "research" / "spx-fill-aware-replay")
    )
    cmp_p.add_argument("--run-id", default=None)
    cmp_p.set_defaults(func=cmd_compare)


def register_fill_aware_subparser(parent_sub: argparse._SubParsersAction) -> None:
    """Attach ``fill-aware`` subcommands onto the research CLI parser."""
    fa = parent_sub.add_parser(
        "fill-aware",
        help="offline fill-aware SPX 0-DTE replay (reconstruction and independent simulation)",
    )
    sub = fa.add_subparsers(dest="fill_aware_command", required=True)
    _attach_subcommands(sub)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m butterfly_guy.research.fill_aware")
    sub = p.add_subparsers(dest="command", required=True)
    _attach_subcommands(sub)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return int(args.func(args))
