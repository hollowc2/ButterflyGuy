"""Research-only CLI for SPX 0-DTE fill-aware offline replay."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import math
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


def _assert_writable_run_dir(
    out_dir: Path,
    run_id: str,
    *,
    artifact_names: tuple[str, ...] = ("result.json", "event_ledger.jsonl", "run_metadata.json"),
) -> Path:
    canonical_v1 = (
        REPO_ROOT / "reports" / "research" / "spx-fill-aware-prereg-v1"
    ).resolve()
    resolved_out = out_dir.resolve()
    target = out_dir / run_id
    resolved_target = target.resolve()
    if (
        resolved_out == canonical_v1
        or resolved_out.is_relative_to(canonical_v1)
        or resolved_target == canonical_v1
        or resolved_target.is_relative_to(canonical_v1)
    ):
        raise SystemExit(
            "refusing to write diagnostic/working-tree CLI output into canonical frozen v1 "
            "study directory; use a separate --out directory or "
            "deploy/spx-prospective/run_fill_aware.py"
        )
    if target.is_symlink():
        raise SystemExit(f"refusing to write into symlink run directory: {target}")
    if target.exists() and not target.is_dir():
        raise SystemExit(f"refusing to write into non-directory path: {target}")
    prov_path = target / "provenance.json"
    if prov_path.exists() or prov_path.is_symlink():
        raise SystemExit(
            f"refusing to overwrite frozen/provenance-bearing run directory: {target}"
        )
    for artifact_name in artifact_names:
        if (target / artifact_name).is_symlink():
            raise SystemExit(
                f"refusing to overwrite symlink artifact: {target / artifact_name}"
            )
    return target


def _write_single_result(
    *,
    result: SessionReplayResult,
    out_dir: Path,
    run_id: str,
    command: str,
    extra_metadata: dict[str, Any] | None = None,
) -> Path:
    target = _assert_writable_run_dir(out_dir, run_id)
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


def _parse_positive_close(value: Any, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SystemExit(f"{label} must be a positive finite number, got {value!r}")
    try:
        val = float(value)
    except OverflowError as exc:
        raise SystemExit(f"{label} must be a positive finite number, got {value!r}") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise SystemExit(f"{label} must be a positive finite number, got {value!r}")
    return val


def _lookup_official_close_json(path: Path, session_key: str) -> float:
    if not path.is_file():
        raise SystemExit(f"--official-closes-json not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"--official-closes-json is not valid JSON ({path}): {exc}") from exc
    if not isinstance(payload, dict):
        raise SystemExit(f"--official-closes-json must be a JSON object: {path}")

    mapping: Any = payload
    if "closes" in payload and isinstance(payload["closes"], dict) and session_key not in payload:
        mapping = payload["closes"]

    if session_key not in mapping:
        raise SystemExit(
            f"--official-closes-json ({path}) has no entry for session {session_key!r}"
        )
    entry = mapping[session_key]
    if entry is None:
        raise SystemExit(
            f"--official-closes-json[{session_key!r}] is null; expected a positive finite number"
        )
    if isinstance(entry, dict):
        if "official_close" in entry:
            raw = entry["official_close"]
            label = f"--official-closes-json[{session_key!r}].official_close"
        elif "close" in entry:
            raw = entry["close"]
            label = f"--official-closes-json[{session_key!r}].close"
        else:
            raise SystemExit(
                f"--official-closes-json[{session_key!r}] missing 'official_close' or 'close'"
            )
        if raw is None:
            raise SystemExit(f"{label} is null; expected a positive finite number")
        return _parse_positive_close(raw, label=label)
    return _parse_positive_close(entry, label=f"--official-closes-json[{session_key!r}]")


def _resolve_external_official_close(
    *,
    explicit_close: float | None,
    closes_json_path: str | None,
    session_key: str | None,
) -> tuple[float | None, str | None]:
    explicit_val: float | None = None
    if explicit_close is not None:
        explicit_val = _parse_positive_close(explicit_close, label="--official-close")

    json_val: float | None = None
    if closes_json_path is not None:
        if not session_key:
            raise SystemExit("--date YYYY-MM-DD is required with --official-closes-json")
        json_val = _lookup_official_close_json(Path(closes_json_path), session_key)

    if explicit_val is not None and json_val is not None:
        if abs(explicit_val - json_val) > 1e-6:
            raise SystemExit(
                f"conflicting official close values for {session_key}: "
                f"--official-close={explicit_val} vs --official-closes-json={json_val}"
            )
        return explicit_val, "cli_official_close"
    if explicit_val is not None:
        return explicit_val, "cli_official_close"
    if json_val is not None:
        return json_val, f"official_closes_json:{closes_json_path}"
    return None, None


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

    input_modes = [
        flag
        for flag, val in (
            ("--session-json", args.session_json),
            ("--subminute-dir", args.subminute_dir),
            ("--dataset-dir", args.dataset_dir),
            ("--audit-root", args.audit_root),
        )
        if val
    ]
    if len(input_modes) == 0:
        raise SystemExit(
            "provide one of --session-json, --subminute-dir, --dataset-dir, or --audit-root"
        )
    if len(input_modes) > 1:
        raise SystemExit(
            f"provide only one input mode, got: {', '.join(input_modes)}"
        )

    req_date: dt.date | None = None
    canonical_date: str | None = None
    if args.date is not None:
        try:
            req_date = dt.date.fromisoformat(args.date)
        except ValueError as exc:
            raise SystemExit(f"invalid --date (expected YYYY-MM-DD): {args.date!r}") from exc
        canonical_date = req_date.isoformat()

    profile_overrides = None
    if args.profile_overrides:
        if not args.subminute_dir:
            raise SystemExit("--profile-overrides is supported only with --subminute-dir")
        profile_overrides = json.loads(Path(args.profile_overrides).read_text(encoding="utf-8"))
        if not isinstance(profile_overrides, dict):
            raise SystemExit("--profile-overrides must be a JSON object")

    if args.session_json:
        sim_input = load_standalone_session_json(Path(args.session_json), config)
        if canonical_date is not None and canonical_date != sim_input.session_key:
            raise SystemExit(
                f"--date {canonical_date!r} conflicts with session JSON "
                f"session_key {sim_input.session_key!r}"
            )
    elif args.subminute_dir:
        sub_path = Path(args.subminute_dir)
        if sub_path.is_dir() and req_date is None:
            raise SystemExit("--date YYYY-MM-DD is required with --subminute-dir directory")
        try:
            sim_input = load_subminute_session(
                sub_path,
                req_date,
                config,
                profile_overrides=profile_overrides,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    elif args.dataset_dir:
        if req_date is None:
            raise SystemExit("--date YYYY-MM-DD is required with --dataset-dir")
        sim_input = load_research_dataset_session(
            Path(args.dataset_dir),
            req_date,
            config,
        )
    else:
        if canonical_date is None:
            raise SystemExit("--date YYYY-MM-DD is required with --audit-root in simulate")
        bundle = load_pilot_audit_bundle(Path(args.audit_root), REPO_ROOT, config)
        if canonical_date not in bundle["simulation_inputs"]:
            raise SystemExit(f"session {canonical_date} not found in audit bundle")
        sim_input = bundle["simulation_inputs"][canonical_date]

    ext_close, ext_close_source = _resolve_external_official_close(
        explicit_close=args.official_close,
        closes_json_path=args.official_closes_json,
        session_key=sim_input.session_key,
    )
    if ext_close is not None:
        sim_input = dataclasses.replace(sim_input, official_close=ext_close)

    res = run_independent_simulation(sim_input, config, scenario)
    extra_meta: dict[str, Any] = {"session_profile": sim_input.profile.__dict__}
    if ext_close is not None:
        extra_meta["official_close_override"] = ext_close
        extra_meta["official_close_source"] = ext_close_source
    out_path = _write_single_result(
        result=res,
        out_dir=Path(args.out),
        run_id=args.run_id or f"simulate_{res.session_key}_{scenario.scenario_id}",
        command=" ".join(shlex.quote(x) for x in sys.argv),
        extra_metadata=extra_meta,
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

    run_id = args.run_id or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%MZ")
    _assert_writable_run_dir(
        Path(args.out),
        run_id,
        artifact_names=(
            "session_comparison.csv",
            "event_ledger.jsonl",
            "summary.json",
            "report.md",
            "run_metadata.json",
        ),
    )
    config = load_config(Path(args.config))
    audit_root = Path(args.audit_root)
    comparison = build_pilot_comparison(
        audit_root=audit_root,
        repo_root=REPO_ROOT,
        config=config,
    )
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
    sim.add_argument(
        "--official-close",
        type=float,
        default=None,
        help=(
            "Explicit official SPX close price for EOD cash settlement; replaces any "
            "native/manifest close (if both --official-close and --official-closes-json "
            "are given, they must agree; diagnostic/v2 only; frozen "
            "prereg/spx-fill-aware-v1 runs omit this flag)."
        ),
    )
    sim.add_argument(
        "--official-closes-json",
        default=None,
        help=(
            "Path to JSON mapping session dates to official SPX closes (supports "
            "{date: float}, {date: {official_close: float}}, or {closes: {...}}); "
            "replaces any native/manifest close and requires a matching non-null entry "
            "(if both --official-close and --official-closes-json are given, they must "
            "agree; diagnostic/v2 only; frozen prereg/spx-fill-aware-v1 runs omit this flag)."
        ),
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
