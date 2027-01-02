"""Focused unit tests for SPX fill-aware operational & diagnostic tooling (C1, C2, C3).

All tests run completely offline using isolated temporary fixtures and mocked
subprocesses — zero network/SSH calls and zero writes to canonical study paths.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import zstandard

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy" / "spx-prospective"
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import research_health as health  # noqa: E402
import run_fill_aware as fa_runner  # noqa: E402
import score_fill_aware_session as scorer  # noqa: E402

from butterfly_guy.core.config import load_config  # noqa: E402
from butterfly_guy.research.fill_aware import cli as fa_cli  # noqa: E402
from butterfly_guy.research.fill_aware import evidence as fa_evidence  # noqa: E402


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sample_evidence_payload(
    *,
    date_str: str = "2026-12-31",
    exit_reason: str = "manual_close",
    entry_price: float = 3.75,
    exit_price: float = 20.50,
    lower: float = 7190.0,
    center: float = 7230.0,
    upper: float = 7270.0,
    direction: str = "PUT",
    wing_width: int | None = None,
    include_wing_width: bool = True,
    traded: bool = True,
    provisional: bool = False,
) -> dict[str, Any]:
    if not traded:
        return {
            "session": date_str,
            "orders": [],
            "intents": [],
            "transactions": [],
            "trades": [],
        }

    yymmdd = dt.date.fromisoformat(date_str).strftime("%y%m%d")
    cp = "P" if direction == "PUT" else "C"
    sym_lo = f"SPXW  {yymmdd}{cp}{int(lower * 1000):08d}"
    sym_mid = f"SPXW  {yymmdd}{cp}{int(center * 1000):08d}"
    sym_hi = f"SPXW  {yymmdd}{cp}{int(upper * 1000):08d}"
    gross_pts = round(exit_price - entry_price, 4)
    gross_usd = round(gross_pts * 100.0, 2)
    fees_usd = 9.76
    net_usd = round(gross_usd - fees_usd, 2)

    transactions: list[dict[str, Any]] = []
    if not provisional:
        transactions = [
            {
                "type": "TRADE",
                "status": "VALID",
                "time": f"{date_str}T15:00:28+00:00",
                "netAmount": round(-entry_price * 100.0 - 4.88, 2),
                "transferItems": [
                    {
                        "instrument": {"assetType": "CURRENCY"},
                        "feeType": "COMMISSION",
                        "cost": -2.60,
                    },
                    {
                        "instrument": {"assetType": "CURRENCY"},
                        "feeType": "INDEX_OPTION_FEE",
                        "cost": -2.28,
                    },
                    {
                        "instrument": {"assetType": "OPTION", "symbol": sym_lo},
                        "positionEffect": "OPENING",
                        "amount": 1.0,
                        "cost": -100.0,
                    },
                    {
                        "instrument": {"assetType": "OPTION", "symbol": sym_mid},
                        "positionEffect": "OPENING",
                        "amount": -2.0,
                        "cost": 725.0,
                    },
                    {
                        "instrument": {"assetType": "OPTION", "symbol": sym_hi},
                        "positionEffect": "OPENING",
                        "amount": 1.0,
                        "cost": -round(entry_price * 100.0 + 625.0, 2),
                    },
                ],
            },
            {
                "type": "TRADE",
                "status": "VALID",
                "time": f"{date_str}T17:47:32+00:00",
                "netAmount": round(exit_price * 100.0 - 4.88, 2),
                "transferItems": [
                    {
                        "instrument": {"assetType": "CURRENCY"},
                        "feeType": "COMMISSION",
                        "cost": -2.60,
                    },
                    {
                        "instrument": {"assetType": "CURRENCY"},
                        "feeType": "INDEX_OPTION_FEE",
                        "cost": -2.28,
                    },
                    {
                        "instrument": {"assetType": "OPTION", "symbol": sym_lo},
                        "positionEffect": "CLOSING",
                        "amount": -1.0,
                        "cost": 217.0,
                    },
                    {
                        "instrument": {"assetType": "OPTION", "symbol": sym_mid},
                        "positionEffect": "CLOSING",
                        "amount": 2.0,
                        "cost": -2650.0,
                    },
                    {
                        "instrument": {"assetType": "OPTION", "symbol": sym_hi},
                        "positionEffect": "CLOSING",
                        "amount": -1.0,
                        "cost": round(exit_price * 100.0 + 2433.0, 2),
                    },
                ],
            },
        ]

    trade: dict[str, Any] = {
        "id": 100017,
        "trade_date": date_str,
        "underlying": "SPX",
        "direction": direction,
        "lower_strike": f"{lower:.2f}",
        "center_strike": f"{center:.2f}",
        "upper_strike": f"{upper:.2f}",
        "lower_symbol": sym_lo,
        "center_symbol": sym_mid,
        "upper_symbol": sym_hi,
        "quantity": 1,
        "entry_price": f"{entry_price:.4f}",
        "entry_time": f"{date_str} 15:00:28+00:00",
        "exit_price": f"{exit_price:.4f}",
        "exit_time": f"{date_str} 17:47:32+00:00",
        "exit_reason": exit_reason,
        "pnl": f"{gross_pts:.4f}",
        "status": "CLOSED",
        "metadata": (
            {"settlement_provisional": True}
            if provisional
            else {
                "broker_cash_pnl": {
                    "gross_pnl_usd": gross_usd,
                    "actual_fees_usd": fees_usd,
                    "net_pnl_usd": net_usd,
                    "fee_status": "confirmed",
                }
            }
        ),
    }
    if include_wing_width:
        trade["wing_width"] = int(center - lower) if wing_width is None else wing_width

    return {
        "session": date_str,
        "orders": [],
        "intents": [],
        "transactions": transactions,
        "trades": [trade],
    }


def _sample_sim_result(
    *,
    date_str: str = "2026-12-31",
    scenario_id: str = "prereg_v1_mid_cross_deterministic",
    mode: str = "independent_simulation",
    traded: bool = True,
    outcome_status: str = "closed",
    entry_price: float | None = 3.75,
    exit_price: float | None = 4.15,
    exit_reason: str | None = "drawdown_afternoon",
    gross_pnl_usd: float | None = 40.0,
    fees_usd: float | None = 9.76,
    net_pnl_usd: float | None = 30.24,
    lower: float = 7190.0,
    center: float = 7230.0,
    upper: float = 7270.0,
    direction: str = "PUT",
) -> dict[str, Any]:
    return {
        "session_key": date_str,
        "mode": mode,
        "scenario_id": scenario_id,
        "traded": traded,
        "outcome_status": outcome_status,
        "fly": (
            {
                "direction": direction,
                "wing_width": int(center - lower),
                "lower_strike": lower,
                "center_strike": center,
                "upper_strike": upper,
                "quantity": 1,
            }
            if traded
            else None
        ),
        "entry_price": entry_price if traded else None,
        "entry_ts": f"{date_str}T15:00:07+00:00" if traded else None,
        "exit_price": exit_price if traded else None,
        "exit_ts": f"{date_str}T20:59:57+00:00" if (traded and exit_price is not None) else None,
        "exit_reason": exit_reason,
        "cash_ledger": {
            "gross_pnl_usd": gross_pnl_usd,
            "fees_usd": fees_usd,
            "net_pnl_usd": net_pnl_usd,
            "fee_status": "estimated" if net_pnl_usd is not None else "unavailable",
        },
    }


def _ensure_subminute_archive(sub_dir: Path, date_str: str) -> tuple[Path, Path]:
    sub_dir.mkdir(parents=True, exist_ok=True)
    archive_path = sub_dir / f"{date_str}.jsonl.zst"
    manifest_path = sub_dir / f"{date_str}.manifest.json"
    if not archive_path.exists():
        raw = b'{"session_key": "' + date_str.encode("utf-8") + b'"}\n'
        zst_bytes = zstandard.ZstdCompressor().compress(raw)
        archive_path.write_bytes(zst_bytes)
        manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "spx_subminute_v1",
                    "session_key": date_str,
                    "compressed_sha256": _sha256_bytes(zst_bytes),
                }
            ),
            encoding="utf-8",
        )
    elif not manifest_path.exists():
        manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "spx_subminute_v1",
                    "session_key": date_str,
                    "compressed_sha256": health.sha256_file(archive_path),
                }
            ),
            encoding="utf-8",
        )
    return archive_path, manifest_path


def _write_valid_frozen_run(
    out_dir: Path,
    *,
    date_str: str,
    policy: str,
    subminute_dir: Path | None = None,
    result_doc: dict[str, Any] | None = None,
    provenance_overrides: dict[str, Any] | None = None,
    metadata_overrides: dict[str, Any] | None = None,
    omit_provenance_keys: tuple[str, ...] = (),
) -> Path:
    run_id = f"{date_str}_{policy}"
    scenario_id = f"prereg_v1_{policy}"
    run_dir = out_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    res = result_doc or _sample_sim_result(
        date_str=date_str,
        scenario_id=scenario_id,
        entry_price=2.0,
        exit_price=0.75,
        exit_reason="drawdown_morning",
        gross_pnl_usd=-125.0,
        fees_usd=9.76,
        net_pnl_usd=-134.76,
    )
    result_bytes = (json.dumps(res, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (run_dir / "result.json").write_bytes(result_bytes)
    ledger_bytes = b'{"event": "init"}\n'
    (run_dir / "event_ledger.jsonl").write_bytes(ledger_bytes)

    meta: dict[str, Any] = {
        "run_id": run_id,
        "generated_at_utc": "2027-01-01T23:16:15+00:00",
        "command": (
            f"butterfly_guy.research fill-aware simulate --subminute-dir /tmp/sub "
            f"--date {date_str} --fill-policy {policy} --scenario-id {scenario_id} "
            f"--out /tmp/stage --run-id {run_id}"
        ),
        "session_profile": {"session_key": date_str},
    }
    if metadata_overrides:
        meta.update(metadata_overrides)
    meta_bytes = json.dumps(meta, indent=2).encode("utf-8")
    (run_dir / "run_metadata.json").write_bytes(meta_bytes)

    eff_sub = subminute_dir if subminute_dir is not None else out_dir.parent / "subminute"
    archive_path, manifest_path = _ensure_subminute_archive(eff_sub, date_str)

    prov: dict[str, Any] = {
        "schema_version": "fill_aware_frozen_provenance_v1",
        "executed_utc": "2027-01-01T23:16:16+00:00",
        "git_tag": health.FILL_AWARE_TAG,
        "git_commit": health.FILL_AWARE_COMMIT,
        "config_sha256": health.FILL_AWARE_CONFIG_SHA256,
        "profile_sha256": health.FILL_AWARE_PROFILE_SHA256,
        "engine_sha256": fa_runner.expected_frozen_engine_sha256(REPO_ROOT),
        "bundle_dir": "/tmp/spx-fill-aware-v1-bundle",
        "date": date_str,
        "fill_policy": policy,
        "scenario_id": scenario_id,
        "run_id": run_id,
        "input_archive_file": archive_path.name,
        "input_archive_sha256": health.sha256_file(archive_path),
        "input_manifest_sha256": health.sha256_file(manifest_path),
        "result_sha256": _sha256_bytes(result_bytes),
        "event_ledger_sha256": _sha256_bytes(ledger_bytes),
        "run_metadata_sha256": _sha256_bytes(meta_bytes),
    }
    for key in omit_provenance_keys:
        prov.pop(key, None)
    if provenance_overrides:
        prov.update(provenance_overrides)
    (run_dir / "provenance.json").write_text(json.dumps(prov, indent=2), encoding="utf-8")
    return run_dir


# ---------------------------------------------------------------------------
# Item C1: research_health.py manual_close & canonical policy tracking
# ---------------------------------------------------------------------------


def test_c1_manual_close_from_pilot_sessions_entries(tmp_path: Path) -> None:
    study = tmp_path / health.FILL_AWARE_STUDY_REL
    study.mkdir(parents=True)
    (study / "pilot-sessions.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {"date": "2026-12-28", "disposition": "automated"},
                    {"date": "2026-12-29", "disposition": "manual_close"},
                    {"date": "2026-12-30", "manual_close": True},
                ]
            }
        ),
        encoding="utf-8",
    )
    for d in ("2026-12-28", "2026-12-29", "2026-12-30"):
        (study / f"{d}-scorecard.md").write_text("# scorecard\n", encoding="utf-8")
        run_dir = study / f"{d}_touch_only"
        run_dir.mkdir()
        (run_dir / "result.json").write_text(
            json.dumps({"outcome_status": "closed", "exit_reason": "drawdown_morning"}),
            encoding="utf-8",
        )

    res = health.build_fill_aware_health(tmp_path, tag_commit=health.FILL_AWARE_COMMIT)
    assert res["known_pilot_sessions"] == ["2026-12-28", "2026-12-29", "2026-12-30"]
    assert res["scored_sessions"] == ["2026-12-28", "2026-12-29", "2026-12-30"]
    assert res["manual_close_sessions"] == ["2026-12-29", "2026-12-30"]
    assert res["missing_eligible_session_count"] == 0
    assert res["unresolved_sessions"] == 0
    assert res["frozen_integrity_ok"] is True


def test_c1_manual_close_from_evidence_redacted_json_and_resilience(tmp_path: Path) -> None:
    study = tmp_path / health.FILL_AWARE_STUDY_REL
    study.mkdir(parents=True)
    (study / "pilot-sessions.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {"date": "2026-12-28", "disposition": "automated"},
                    {"date": "2026-12-29", "disposition": "automated"},
                    {"date": "2026-12-30", "disposition": "automated"},
                    {"date": "2026-12-31", "disposition": "automated"},
                ]
            }
        ),
        encoding="utf-8",
    )
    for d in ("2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"):
        (study / f"{d}-scorecard.md").write_text("# scorecard\n", encoding="utf-8")

    # 2026-12-28: evidence has a trade from a DIFFERENT date with manual_close -> ignored.
    ev28 = study / "2026-12-28-evidence"
    ev28.mkdir()
    (ev28 / "evidence.redacted.json").write_text(
        json.dumps(
            {
                "trades": [
                    {
                        "trade_date": "2026-12-27",
                        "underlying": "SPX",
                        "exit_reason": "manual_close",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # 2026-12-29: matching SPX trade with exit_reason == "manual_close" -> detected.
    ev29 = study / "2026-12-29-evidence"
    ev29.mkdir()
    (ev29 / "evidence.redacted.json").write_text(
        json.dumps(_sample_evidence_payload(date_str="2026-12-29", exit_reason="manual_close")),
        encoding="utf-8",
    )

    # 2026-12-30: corrupt JSON -> gracefully ignored without raising.
    ev30 = study / "2026-12-30-evidence"
    ev30.mkdir()
    (ev30 / "evidence.redacted.json").write_text("{corrupt json", encoding="utf-8")

    # 2026-12-31: unresolved touch_only simulation + manual_close in evidence.
    ev31 = study / "2026-12-31-evidence"
    ev31.mkdir()
    (ev31 / "evidence.redacted.json").write_text(
        json.dumps(_sample_evidence_payload(date_str="2026-12-31", exit_reason="manual_close")),
        encoding="utf-8",
    )
    run31 = study / "2026-12-31_touch_only"
    run31.mkdir()
    (run31 / "result.json").write_text(
        json.dumps({"outcome_status": "unknown", "exit_reason": None}),
        encoding="utf-8",
    )

    res = health.build_fill_aware_health(tmp_path, tag_commit=health.FILL_AWARE_COMMIT)
    assert res["manual_close_sessions"] == ["2026-12-29", "2026-12-31"]
    assert res["unresolved_sessions"] == 1
    assert res["unresolved_session_dates"] == ["2026-12-31"]
    assert res["missing_eligible_session_count"] == 0


def test_c1_distinct_unresolved_ignores_diagnostic_and_preserves_under_scored_dates(
    tmp_path: Path,
) -> None:
    study = tmp_path / health.FILL_AWARE_STUDY_REL
    study.mkdir(parents=True)
    (study / "pilot-sessions.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {"date": "2026-12-30", "disposition": "automated"},
                    {"date": "2026-12-31", "disposition": "automated"},
                ]
            }
        ),
        encoding="utf-8",
    )

    # 2026-12-30: canonical runs are resolved, diagnostic run is unknown -> MUST BE IGNORED.
    for pol in ("touch_only", "mid_cross_deterministic"):
        d = study / f"2026-12-30_{pol}"
        d.mkdir()
        (d / "result.json").write_text(
            json.dumps({"outcome_status": "closed", "exit_reason": "drawdown_morning"}),
            encoding="utf-8",
        )
    diag = study / "2026-12-30_diagnostic"
    diag.mkdir()
    (diag / "result.json").write_text(
        json.dumps({"outcome_status": "unknown", "exit_reason": None}),
        encoding="utf-8",
    )

    # 2026-12-31: BOTH canonical policies unknown -> must count as 1 unresolved session, NOT 2!
    for pol in ("touch_only", "mid_cross_deterministic"):
        d = study / f"2026-12-31_{pol}"
        d.mkdir()
        (d / "result.json").write_text(
            json.dumps({"outcome_status": "unknown", "exit_reason": None}),
            encoding="utf-8",
        )
    ev31 = study / "2026-12-31-evidence"
    ev31.mkdir()
    (ev31 / "evidence.redacted.json").write_text(
        json.dumps(_sample_evidence_payload(date_str="2026-12-31", exit_reason="manual_close")),
        encoding="utf-8",
    )

    # Without scored_dates override:
    res = health.build_fill_aware_health(tmp_path, tag_commit=health.FILL_AWARE_COMMIT)
    assert res["unresolved_sessions"] == 1
    assert res["unresolved_session_dates"] == ["2026-12-31"]
    assert res["manual_close_sessions"] == ["2026-12-31"]

    # With scored_dates override: evidence manual_close & canonical unresolved remain reported.
    res_override = health.build_fill_aware_health(
        tmp_path,
        tag_commit=health.FILL_AWARE_COMMIT,
        scored_dates=["2026-12-30"],
    )
    assert res_override["scored_sessions"] == ["2026-12-30"]
    assert res_override["missing_eligible_sessions"] == ["2026-12-31"]
    assert res_override["manual_close_sessions"] == ["2026-12-31"]
    assert res_override["unresolved_sessions"] == 1
    assert res_override["unresolved_session_dates"] == ["2026-12-31"]


def test_c1_current_repo_fill_aware_health_matches_expected() -> None:
    pilot_file = REPO_ROOT / health.FILL_AWARE_STUDY_REL / "pilot-sessions.json"
    if not pilot_file.exists():
        pytest.skip("private pilot-sessions.json not present in checkout")
    res = health.build_fill_aware_health(REPO_ROOT, tag_commit=health.FILL_AWARE_COMMIT)
    assert res["manual_close_sessions"] == ["2026-12-29", "2026-12-31"]
    assert len(res["scored_sessions"]) == 7
    assert res["missing_eligible_session_count"] == 0
    assert res["unresolved_sessions"] == 1


# ---------------------------------------------------------------------------
# Item C2: score_fill_aware_session.py
# ---------------------------------------------------------------------------


def _make_remote_inspection_stdout(
    *,
    date_str: str = "2026-12-31",
    env_date: str | None = None,
    include_date: bool = True,
    release: str = "/opt/butterflyguy-releases/spx-live-20261231-0b6657e",
    activated: bool = True,
    stopped: bool = True,
    observe: str | None = "0",
    rehearsal: str | None = "0",
    include_evidence_dir: bool = True,
    evidence_dirs: list[str] | None = None,
    include_paired_report: bool = True,
    include_rel_files: tuple[str, ...] = ("pricing-report.txt", "closeout.log"),
    include_entry_journal: bool = True,
    entry_journal_path: str | None = None,
) -> str:
    lines = [
        f"RELEASE={release}",
        f"ACTIVATED={'1' if activated else '0'}",
        f"STOPPED={'1' if stopped else '0'}",
        "SESSION_ENV_START",
    ]
    if include_date:
        lines.append(f"DATE={date_str if env_date is None else env_date}")
    if observe is not None:
        lines.append(f"OBSERVE={observe}")
    if rehearsal is not None:
        lines.append(f"REHEARSAL={rehearsal}")
    lines.append("SESSION_ENV_END")

    ev_list = (
        evidence_dirs
        if evidence_dirs is not None
        else ([f"{release}/evidence-20261231T214500Z"] if include_evidence_dir else [])
    )
    for ev in ev_list:
        lines.append(f"EVIDENCE_DIR={ev}")
        if include_paired_report:
            lines.append(f"EVIDENCE_OPT_FILE={ev}/paired-report.md")
    for name in include_rel_files:
        lines.append(f"REL_FILE={name}")
    lines.append("RELEASE_END")
    if include_entry_journal:
        j_path = entry_journal_path or (
            f"/opt/butterflyguy/data/chains-live/SPX/entry/{date_str}.jsonl"
        )
        lines.append(f"ENTRY_JOURNAL={j_path}")
    return "\n".join(lines) + "\n"


def test_c2_sync_session_evidence_success_and_atomic_manifest(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str), indent=2).encode("utf-8")
    ev_sha = _sha256_bytes(ev_bytes)
    remote_files: dict[str, bytes] = {
        "evidence.redacted.json": ev_bytes,
        "manifest.json": json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": ev_sha}}
        ).encode("utf-8"),
        "paired-report.md": b"# paired report\n",
        "pricing-report.txt": b"entries: 14\n",
        "closeout.log": b"=== close-out done\n",
        f"{date_str}.jsonl": b'{"step": 0, "expiration": "2026-12-31"}\n',
    }
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "ssh":
            assert "--" in cmd
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_make_remote_inspection_stdout(date_str=date_str), stderr=""
            )
        if cmd[0] == "scp":
            assert "--" in cmd
            remote_spec = cmd[-2]
            local_dest = Path(cmd[-1])
            remote_name = Path(remote_spec.split(":", 1)[1]).name
            local_dest.write_bytes(remote_files[remote_name])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    out_dir = tmp_path / "study"
    info = scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fake_run)

    assert info["synced"] is True
    assert info["evidence_sha256"] == ev_sha
    assert info["missing_optional_files"] == []
    assert calls[0][0] == "ssh"
    assert sum(1 for c in calls if c[0] == "scp") == 6

    ev_dir = out_dir / f"{date_str}-evidence"
    assert (ev_dir / "evidence.redacted.json").read_bytes() == ev_bytes
    assert (ev_dir / f"entry-{date_str}.jsonl").is_file()
    retrieval = json.loads((ev_dir / "retrieval-manifest.json").read_text(encoding="utf-8"))
    assert retrieval["session"] == date_str
    assert retrieval["release"] == "/opt/butterflyguy-releases/spx-live-20261231-0b6657e"
    assert retrieval["missing_optional_files"] == []
    assert retrieval["files"]["evidence.redacted.json"] == ev_sha
    assert set(retrieval["files"]) == {
        "closeout.log",
        f"entry-{date_str}.jsonl",
        "evidence.redacted.json",
        "manifest.json",
        "paired-report.md",
        "pricing-report.txt",
    }
    assert not (out_dir / "pilot-sessions.json").exists()


@pytest.mark.parametrize(
    ("kwargs", "expected_msg"),
    [
        ({"activated": False}, "not ACTIVATED"),
        ({"stopped": False}, "missing STOPPED"),
        ({"include_date": False}, "missing required DATE"),
        ({"env_date": "2026-12-30"}, "DATE='2026-12-30' != '2026-12-31'"),
        ({"observe": "1"}, "OBSERVE=0"),
        ({"rehearsal": "1"}, "REHEARSAL=1"),
        ({"include_evidence_dir": False}, "no evidence-\\* directory"),
        ({"include_rel_files": ("pricing-report.txt",)}, "closeout.log"),
        ({"release": "/tmp/spx-live-20261231-evil"}, "outside expected root"),
        ({"release": "/opt/butterflyguy-releases/../etc/passwd"}, "outside expected root"),
        (
            {"evidence_dirs": ["/opt/butterflyguy-releases/other/evidence-1"]},
            "direct evidence-\\* child",
        ),
        (
            {"entry_journal_path": "/etc/passwd"},
            "unexpected remote entry journal path",
        ),
    ],
)
def test_c2_inspect_remote_release_rejects_invalid_states_and_paths(
    kwargs: dict[str, Any], expected_msg: str
) -> None:
    stdout = _make_remote_inspection_stdout(**kwargs)

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    with pytest.raises(RuntimeError, match=expected_msg):
        scorer.inspect_remote_release("billy@helios", "2026-12-31", run_cmd=fake_run)


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "-oProxyCommand=id",
        "billy@-helios",
        "billy@helios extra",
        "billy@helios:22",
        "billy@helios/path",
        "billy@helios\nwhoami",
    ],
)
def test_c2_rejects_invalid_ssh_host(bad_host: str) -> None:
    def fail_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess must never run for invalid host")

    with pytest.raises(ValueError, match="invalid SSH host"):
        scorer.inspect_remote_release(bad_host, "2026-12-31", run_cmd=fail_run)


def test_c2_inspect_accepts_omitted_observe_and_optional_missing_files(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
    ev_sha = _sha256_bytes(ev_bytes)
    stdout = _make_remote_inspection_stdout(
        date_str=date_str,
        observe=None,  # omitted OBSERVE defaults to "0" per common.sh
        rehearsal=None,  # omitted REHEARSAL defaults to "0" per common.sh
        include_paired_report=False,
        include_rel_files=("closeout.log",),  # pricing-report.txt absent
    )
    remote_files: dict[str, bytes] = {
        "evidence.redacted.json": ev_bytes,
        "manifest.json": json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": ev_sha}}
        ).encode("utf-8"),
        "closeout.log": b"done\n",
        f"{date_str}.jsonl": b'{"step": 0, "expiration": "2026-12-31"}\n',
    }

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        remote_name = Path(cmd[-2].split(":", 1)[1]).name
        Path(cmd[-1]).write_bytes(remote_files[remote_name])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out_dir = tmp_path / "study"
    info = scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fake_run)
    assert info["missing_optional_files"] == ["paired-report.md", "pricing-report.txt"]
    retrieval = json.loads(
        (out_dir / f"{date_str}-evidence" / "retrieval-manifest.json").read_text(encoding="utf-8")
    )
    assert retrieval["missing_optional_files"] == ["paired-report.md", "pricing-report.txt"]


def test_c2_sync_picks_newest_valid_export_among_multiple_evidence_dirs(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    release = "/opt/butterflyguy-releases/spx-live-20261231-0b6657e"
    older_ev = f"{release}/evidence-20261231T214000Z"
    newer_ev = f"{release}/evidence-20261231T214500Z"

    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
    ev_sha = _sha256_bytes(ev_bytes)
    stdout = _make_remote_inspection_stdout(
        date_str=date_str,
        release=release,
        evidence_dirs=[older_ev, newer_ev],
    )

    by_remote_path: dict[str, bytes] = {
        # Newer export has a broken SHA-256 -> must fall back to older valid export!
        f"{newer_ev}/evidence.redacted.json": b'{"session": "2026-12-31", "trades": []}',
        f"{newer_ev}/manifest.json": json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": "0" * 64}}
        ).encode("utf-8"),
        f"{older_ev}/evidence.redacted.json": ev_bytes,
        f"{older_ev}/manifest.json": json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": ev_sha}}
        ).encode("utf-8"),
        f"{older_ev}/paired-report.md": b"# older valid paired\n",
        f"{release}/closeout.log": b"ok\n",
        f"{release}/pricing-report.txt": b"ok\n",
        f"/opt/butterflyguy/data/chains-live/SPX/entry/{date_str}.jsonl": (
            b'{"step": 0, "expiration": "2026-12-31"}\n'
        ),
    }

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        remote_path = cmd[-2].split(":", 1)[1]
        Path(cmd[-1]).write_bytes(by_remote_path[remote_path])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out_dir = tmp_path / "study"
    info = scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fake_run)
    assert info["evidence_remote_dir"] == older_ev
    assert info["evidence_sha256"] == ev_sha


def test_c2_sync_rejects_sha256_mismatch_without_creating_output(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    remote_files: dict[str, bytes] = {
        "evidence.redacted.json": b'{"session": "2026-12-31", "trades": []}',
        "manifest.json": json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": "0" * 64}}
        ).encode("utf-8"),
        "paired-report.md": b"# paired\n",
        "pricing-report.txt": b"pricing\n",
        "closeout.log": b"done\n",
        f"{date_str}.jsonl": b'{"step": 0, "expiration": "2026-12-31"}\n',
    }

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_make_remote_inspection_stdout(date_str=date_str), stderr=""
            )
        remote_name = Path(cmd[-2].split(":", 1)[1]).name
        Path(cmd[-1]).write_bytes(remote_files[remote_name])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out_dir = tmp_path / "study"
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fake_run)
    assert not (out_dir / f"{date_str}-evidence").exists()


@pytest.mark.parametrize(
    ("manifest_session", "evidence_session", "journal_line", "expected_msg"),
    [
        ("2026-12-30", "2026-12-31", '{"expiration": "2026-12-31"}\n', "manifest.json session"),
        (
            "2026-12-31",
            "2026-12-30",
            '{"expiration": "2026-12-31"}\n',
            "evidence.redacted.json session",
        ),
        (
            "2026-12-31",
            "2026-12-31",
            '{"expiration": "2026-12-30"}\n',
            "entry journal.*date '2026-12-30' != '2026-12-31'",
        ),
    ],
)
def test_c2_sync_rejects_mismatched_session_in_bundle_artifacts(
    tmp_path: Path,
    manifest_session: str,
    evidence_session: str,
    journal_line: str,
    expected_msg: str,
) -> None:
    date_str = "2026-12-31"
    ev_doc = _sample_evidence_payload(date_str=date_str)
    ev_doc["session"] = evidence_session
    ev_bytes = json.dumps(ev_doc).encode("utf-8")
    ev_sha = _sha256_bytes(ev_bytes)
    remote_files: dict[str, bytes] = {
        "evidence.redacted.json": ev_bytes,
        "manifest.json": json.dumps(
            {"session": manifest_session, "files": {"evidence.redacted.json": ev_sha}}
        ).encode("utf-8"),
        "paired-report.md": b"# paired\n",
        "pricing-report.txt": b"pricing\n",
        "closeout.log": b"done\n",
        f"{date_str}.jsonl": journal_line.encode("utf-8"),
    }

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_make_remote_inspection_stdout(date_str=date_str), stderr=""
            )
        remote_name = Path(cmd[-2].split(":", 1)[1]).name
        Path(cmd[-1]).write_bytes(remote_files[remote_name])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out_dir = tmp_path / "study"
    with pytest.raises(RuntimeError, match=expected_msg):
        scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fake_run)
    assert not (out_dir / f"{date_str}-evidence").exists()


def test_c2_sync_versioned_publication_preserves_prior_and_protects_legacy_and_symlinks(
    tmp_path: Path,
) -> None:
    date_str = "2026-12-31"
    out_dir = tmp_path / "study"
    out_dir.mkdir()
    real_other = tmp_path / "other"
    real_other.mkdir()
    ev_link = out_dir / f"{date_str}-evidence"
    ev_link.symlink_to(real_other, target_is_directory=True)

    def fail_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must reject unsafe pointer before contacting remote")

    # 1. External symlink is rejected on both sync and local verification.
    with pytest.raises(RuntimeError, match="external symlink evidence directory"):
        scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fail_run)
    with pytest.raises(RuntimeError, match="external symlink evidence directory"):
        scorer.verify_local_evidence_bundle(ev_link, date_str)

    # 2. Pre-existing legacy real directory with supplemental files is NEVER clobbered/deleted.
    ev_link.unlink()
    legacy_dir = out_dir / f"{date_str}-evidence"
    legacy_dir.mkdir()
    (legacy_dir / "arming-result.json").write_text('{"armed": true}\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="legacy non-versioned evidence directory"):
        scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fail_run)
    assert legacy_dir.is_dir() and not legacy_dir.is_symlink()
    assert (legacy_dir / "arming-result.json").read_text(encoding="utf-8") == '{"armed": true}\n'

    # 3. Clean directory: first sync creates .evidence-versions/<date>/<v1> + relative symlink.
    (legacy_dir / "arming-result.json").unlink()
    legacy_dir.rmdir()

    def make_remote(tag: str) -> tuple[bytes, dict[str, bytes]]:
        ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
        ev_sha = _sha256_bytes(ev_bytes)
        files = {
            "evidence.redacted.json": ev_bytes,
            "manifest.json": json.dumps(
                {"session": date_str, "files": {"evidence.redacted.json": ev_sha}}
            ).encode("utf-8"),
            "paired-report.md": f"# paired {tag}\n".encode(),
            "pricing-report.txt": f"pricing {tag}\n".encode(),
            "closeout.log": f"closeout {tag}\n".encode(),
            f"{date_str}.jsonl": b'{"step": 0, "expiration": "2026-12-31"}\n',
        }
        return ev_bytes, files

    ev_bytes_v1, remote_v1 = make_remote("v1")
    ev_bytes_v2, remote_v2 = make_remote("v2")

    def fake_run_factory(files: dict[str, bytes]) -> Any:
        def _run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "ssh":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=_make_remote_inspection_stdout(date_str=date_str), stderr=""
                )
            remote_name = Path(cmd[-2].split(":", 1)[1]).name
            Path(cmd[-1]).write_bytes(files[remote_name])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        return _run

    info_v1 = scorer.sync_session_evidence(
        "billy@helios", date_str, out_dir, run_cmd=fake_run_factory(remote_v1)
    )
    v1_dir = Path(info_v1["version_dir"])
    assert ev_link.is_symlink()
    assert not os.path.isabs(os.readlink(ev_link))
    assert ev_link.resolve() == v1_dir.resolve()
    assert v1_dir.parent == (out_dir / ".evidence-versions" / date_str).resolve()
    assert (v1_dir / "paired-report.md").read_text(encoding="utf-8") == "# paired v1\n"

    # Reader resolves symlink ONCE before a concurrent switch -> consistent v1 snapshot!
    reader_v1_dir = scorer._resolve_evidence_dir_once(ev_link, date_str)
    assert reader_v1_dir == v1_dir.resolve()

    # Simulated failure in os.replace leaves symlink pointing cleanly to v1 and cleans tmp link.
    def fail_replace(src: Path | str, dst: Path | str) -> None:
        raise OSError("simulated atomic replace failure")

    with pytest.raises(OSError, match="simulated atomic replace failure"):
        scorer.sync_session_evidence(
            "billy@helios",
            date_str,
            out_dir,
            run_cmd=fake_run_factory(remote_v2),
            replace_fn=fail_replace,
        )
    assert ev_link.resolve() == v1_dir.resolve()
    assert not list(out_dir.glob(f".{date_str}-evidence.link-*"))

    # 4. Second sync creates <v2>, atomically switches symlink, AND retains <v1> intact!
    info_v2 = scorer.sync_session_evidence(
        "billy@helios", date_str, out_dir, run_cmd=fake_run_factory(remote_v2)
    )
    v2_dir = Path(info_v2["version_dir"])
    assert v2_dir != v1_dir
    assert ev_link.is_symlink()
    assert ev_link.resolve() == v2_dir.resolve()
    assert (ev_link / "paired-report.md").read_text(encoding="utf-8") == "# paired v2\n"
    assert (ev_link / "evidence.redacted.json").read_bytes() == ev_bytes_v2
    # v1 MUST remain intact (zero deletion of prior bundle) so existing readers never break.
    assert v1_dir.is_dir()
    assert (reader_v1_dir / "paired-report.md").read_text(encoding="utf-8") == "# paired v1\n"
    assert (reader_v1_dir / "evidence.redacted.json").read_bytes() == ev_bytes_v1


def test_c2_score_session_full_pipeline_and_temp_bundle_cleanup(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    out_dir = tmp_path / "study"
    parity_dir = tmp_path / "parity"
    sub_dir = tmp_path / "subminute"
    sub_dir.mkdir()
    ev_dir = out_dir / f"{date_str}-evidence"
    ev_dir.mkdir(parents=True)

    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
    (ev_dir / "evidence.redacted.json").write_bytes(ev_bytes)
    (ev_dir / "manifest.json").write_text(
        json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": _sha256_bytes(ev_bytes)}}
        ),
        encoding="utf-8",
    )
    (ev_dir / f"entry-{date_str}.jsonl").write_text(
        f'{{"step": 0, "expiration": "{date_str}"}}\n', encoding="utf-8"
    )

    observed_bundle_dirs: list[Path] = []
    policies_called: list[str] = []

    def fake_run_frozen(
        *,
        repo: Path,
        bundle_dir: Path,
        date: str,
        fill_policy: str,
        subminute_dir: Path,
        out_dir: Path,
    ) -> dict[str, Any]:
        observed_bundle_dirs.append(bundle_dir)
        policies_called.append(fill_policy)
        bundle_dir.mkdir(parents=True, exist_ok=True)
        run_dir = out_dir / f"{date}_{fill_policy}"
        run_dir.mkdir(parents=True, exist_ok=True)
        if fill_policy == "touch_only":
            res = _sample_sim_result(
                date_str=date,
                scenario_id="prereg_v1_touch_only",
                outcome_status="unknown",
                entry_price=4.0,
                exit_price=None,
                exit_reason=None,
                gross_pnl_usd=None,
                fees_usd=None,
                net_pnl_usd=None,
            )
        else:
            res = _sample_sim_result(
                date_str=date,
                scenario_id="prereg_v1_mid_cross_deterministic",
                outcome_status="closed",
                entry_price=3.75,
                exit_price=4.15,
                exit_reason="drawdown_afternoon",
                gross_pnl_usd=40.0,
                fees_usd=9.76,
                net_pnl_usd=30.24,
            )
        (run_dir / "result.json").write_text(json.dumps(res), encoding="utf-8")
        return {"ok": True}

    def fake_parity(
        entry_journal: Path, evidence: Path, config_path: Path, profile_path: Path
    ) -> dict[str, Any]:
        return {
            "session": date_str,
            "journal_rows": 1,
            "live_trades": [100017],
            "missing_journal_rows": 0,
            "verdicts": {"engine": "MATCH", "live_filter": "MATCH"},
            "steps": [],
        }

    summary = scorer.score_session(
        date_str=date_str,
        repo=REPO_ROOT,
        subminute_dir=sub_dir,
        out_dir=out_dir,
        parity_out_dir=parity_dir,
        bundle_dir=None,
        skip_sync=True,
        skip_existing=False,
        dry_run=False,
        run_frozen_fn=fake_run_frozen,
        entry_parity_fn=fake_parity,
    )

    assert policies_called == ["touch_only", "mid_cross_deterministic"]
    assert observed_bundle_dirs[0] == observed_bundle_dirs[1]
    assert not observed_bundle_dirs[0].parent.exists()

    assert summary["live"]["manual_close"] is True
    assert summary["live"]["net_pnl_usd"] == 1665.24
    assert summary["simulations"]["T"]["outcome_status"] == "unknown"
    assert summary["simulations"]["T"]["source"] == "executed"
    assert summary["simulations"]["M"]["net_pnl_usd"] == 30.24
    assert summary["comparisons"]["T"]["same_fly"] is True
    assert summary["comparisons"]["T"]["entry_price_error"] == 0.25
    assert summary["comparisons"]["T"]["net_pnl_error_usd"] is None
    assert summary["comparisons"]["T"]["unresolved"] is True
    assert summary["comparisons"]["M"]["same_fly"] is True
    assert summary["comparisons"]["M"]["entry_price_error"] == 0.0
    assert summary["comparisons"]["M"]["net_pnl_error_usd"] == -1635.0
    assert summary["entry_parity"]["status"] == "completed"
    assert summary["entry_parity"]["verdicts"] == {"engine": "MATCH", "live_filter": "MATCH"}
    assert (parity_dir / f"{date_str}.json").is_file()
    assert not (out_dir / "pilot-sessions.json").exists()


def test_c2_skip_existing_loads_verified_runs_and_rejects_unverified(tmp_path: Path) -> None:
    date_str = "2026-12-30"
    out_dir = tmp_path / "study"
    parity_dir = tmp_path / "parity"
    sub_dir = tmp_path / "subminute"
    ev_dir = out_dir / f"{date_str}-evidence"
    ev_dir.mkdir(parents=True)
    ev_bytes = json.dumps(
        _sample_evidence_payload(
            date_str=date_str, exit_reason="drawdown_morning", entry_price=2.15, exit_price=0.75
        )
    ).encode("utf-8")
    (ev_dir / "evidence.redacted.json").write_bytes(ev_bytes)
    (ev_dir / "manifest.json").write_text(
        json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": _sha256_bytes(ev_bytes)}}
        ),
        encoding="utf-8",
    )
    (ev_dir / f"entry-{date_str}.jsonl").write_text(
        f'{{"step": 0, "expiration": "{date_str}"}}\n', encoding="utf-8"
    )

    # Valid frozen runs with complete input/output/engine hashes succeed.
    _write_valid_frozen_run(
        out_dir, date_str=date_str, policy="touch_only", subminute_dir=sub_dir
    )
    _write_valid_frozen_run(
        out_dir, date_str=date_str, policy="mid_cross_deterministic", subminute_dir=sub_dir
    )

    def fail_if_called(**kwargs: Any) -> dict[str, Any]:
        raise AssertionError("run_frozen_fn should not be called when --skip-existing is set")

    def fake_parity(*args: Any) -> dict[str, Any]:
        return {
            "session": date_str,
            "journal_rows": 1,
            "live_trades": [100017],
            "missing_journal_rows": 0,
            "verdicts": {"engine": "MATCH", "live_filter": "MATCH"},
            "steps": [],
        }

    summary = scorer.score_session(
        date_str=date_str,
        repo=REPO_ROOT,
        subminute_dir=sub_dir,
        out_dir=out_dir,
        parity_out_dir=parity_dir,
        skip_sync=True,
        skip_existing=True,
        run_frozen_fn=fail_if_called,
        entry_parity_fn=fake_parity,
    )
    assert summary["simulations"]["T"]["source"] == "existing"
    assert summary["simulations"]["M"]["source"] == "existing"
    assert summary["live"]["manual_close"] is False


@pytest.mark.parametrize(
    ("mutation", "expected_msg"),
    [
        ("bare_result_only", "missing required artifact provenance.json"),
        ("legacy_no_io_hashes", "missing or invalid input_archive_file"),
        ("missing_result_sha256", "missing required result_sha256"),
        ("missing_ledger_sha256", "missing required event_ledger_sha256"),
        ("missing_meta_sha256", "missing required run_metadata_sha256"),
        ("arbitrary_engine_sha256", "engine_sha256 mismatch"),
        ("bad_commit", "provenance mismatch.*'git_commit'"),
        ("bad_tag", "provenance mismatch.*'git_tag'"),
        ("bad_config_sha", "provenance mismatch.*'config_sha256'"),
        ("bad_profile_sha", "provenance mismatch.*'profile_sha256'"),
        ("bad_date", "provenance mismatch.*'date'"),
        ("bad_policy", "provenance mismatch.*'fill_policy'"),
        ("bad_scenario", "provenance mismatch.*'scenario_id'"),
        ("official_close_override", "diagnostic official_close override"),
        ("official_close_flag_in_cmd", "diagnostic official close flag"),
        ("tampered_result_sha256", "result.json SHA-256 mismatch"),
        ("tampered_ledger_sha256", "event_ledger.jsonl SHA-256 mismatch"),
        ("tampered_meta_sha256", "run_metadata.json SHA-256 mismatch"),
        ("changed_archive_bytes", "input archive SHA-256 mismatch"),
        ("changed_manifest_bytes", "input manifest SHA-256 mismatch"),
        ("symlink_result", "symlink artifact"),
    ],
)
def test_c2_verify_reusable_frozen_run_rejects_tampering(
    tmp_path: Path, mutation: str, expected_msg: str
) -> None:
    date_str = "2026-12-30"
    policy = "touch_only"
    out_dir = tmp_path / "study"
    sub_dir = tmp_path / "subminute"

    if mutation == "bare_result_only":
        run_dir = out_dir / f"{date_str}_{policy}"
        run_dir.mkdir(parents=True)
        (run_dir / "result.json").write_text(
            json.dumps(_sample_sim_result(date_str=date_str, scenario_id=f"prereg_v1_{policy}")),
            encoding="utf-8",
        )
    elif mutation == "legacy_no_io_hashes":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            omit_provenance_keys=(
                "input_archive_file",
                "input_archive_sha256",
                "input_manifest_sha256",
                "result_sha256",
                "event_ledger_sha256",
                "run_metadata_sha256",
            ),
        )
    elif mutation == "missing_result_sha256":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            omit_provenance_keys=("result_sha256",),
        )
    elif mutation == "missing_ledger_sha256":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            omit_provenance_keys=("event_ledger_sha256",),
        )
    elif mutation == "missing_meta_sha256":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            omit_provenance_keys=("run_metadata_sha256",),
        )
    elif mutation == "arbitrary_engine_sha256":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"engine_sha256": "a" * 64},
        )
    elif mutation == "bad_commit":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"git_commit": "deadbeef"},
        )
    elif mutation == "bad_tag":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"git_tag": "prereg/v2"},
        )
    elif mutation == "bad_config_sha":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"config_sha256": "0" * 64},
        )
    elif mutation == "bad_profile_sha":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"profile_sha256": "0" * 64},
        )
    elif mutation == "bad_date":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"date": "2026-12-29"},
        )
    elif mutation == "bad_policy":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"fill_policy": "mid_cross_deterministic"},
        )
    elif mutation == "bad_scenario":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"scenario_id": "diagnostic_override"},
        )
    elif mutation == "official_close_override":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            metadata_overrides={"official_close_override": 7300.0},
        )
    elif mutation == "official_close_flag_in_cmd":
        run_dir = _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            metadata_overrides={
                "command": "butterfly_guy.research fill-aware simulate --official-close 7300"
            },
        )
    elif mutation == "tampered_result_sha256":
        run_dir = _write_valid_frozen_run(
            out_dir, date_str=date_str, policy=policy, subminute_dir=sub_dir
        )
        (run_dir / "result.json").write_text(
            json.dumps(
                _sample_sim_result(
                    date_str=date_str,
                    scenario_id=f"prereg_v1_{policy}",
                    net_pnl_usd=9999.0,
                )
            ),
            encoding="utf-8",
        )
    elif mutation == "tampered_ledger_sha256":
        run_dir = _write_valid_frozen_run(
            out_dir, date_str=date_str, policy=policy, subminute_dir=sub_dir
        )
        (run_dir / "event_ledger.jsonl").write_text('{"event": "tampered"}\n', encoding="utf-8")
    elif mutation == "tampered_meta_sha256":
        run_dir = _write_valid_frozen_run(
            out_dir, date_str=date_str, policy=policy, subminute_dir=sub_dir
        )
        (run_dir / "run_metadata.json").write_text('{"run_id": "tampered"}\n', encoding="utf-8")
    elif mutation == "changed_archive_bytes":
        run_dir = _write_valid_frozen_run(
            out_dir, date_str=date_str, policy=policy, subminute_dir=sub_dir
        )
        (sub_dir / f"{date_str}.jsonl.zst").write_bytes(b"replaced-archive-bytes")
    elif mutation == "changed_manifest_bytes":
        run_dir = _write_valid_frozen_run(
            out_dir, date_str=date_str, policy=policy, subminute_dir=sub_dir
        )
        (sub_dir / f"{date_str}.manifest.json").write_text('{"modified": true}\n', encoding="utf-8")
    elif mutation == "symlink_result":
        run_dir = _write_valid_frozen_run(
            out_dir, date_str=date_str, policy=policy, subminute_dir=sub_dir
        )
        other = tmp_path / "other_result.json"
        other.write_bytes((run_dir / "result.json").read_bytes())
        (run_dir / "result.json").unlink()
        (run_dir / "result.json").symlink_to(other)
    else:
        raise AssertionError(mutation)

    with pytest.raises(RuntimeError, match=expected_msg):
        scorer.verify_reusable_frozen_run(
            run_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            repo=REPO_ROOT,
        )


def test_c2_live_summary_and_comparisons_edge_cases(tmp_path: Path) -> None:
    date_str = "2026-12-30"

    # 1. Confirmed no-entry day (missing journal & empty journal both succeed cleanly).
    sub_dir = tmp_path / "subminute"
    for journal_mode in ("missing", "empty"):
        out_dir = tmp_path / f"no_entry_{journal_mode}"
        parity_dir = tmp_path / f"parity_{journal_mode}"
        ev_dir = out_dir / f"{date_str}-evidence"
        ev_dir.mkdir(parents=True)
        ev_bytes = json.dumps(
            _sample_evidence_payload(date_str=date_str, traded=False)
        ).encode("utf-8")
        (ev_dir / "evidence.redacted.json").write_bytes(ev_bytes)
        (ev_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "session": date_str,
                    "files": {"evidence.redacted.json": _sha256_bytes(ev_bytes)},
                }
            ),
            encoding="utf-8",
        )
        if journal_mode == "empty":
            (ev_dir / f"entry-{date_str}.jsonl").write_text("\n", encoding="utf-8")

        _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy="touch_only",
            subminute_dir=sub_dir,
            result_doc=_sample_sim_result(
                date_str=date_str,
                scenario_id="prereg_v1_touch_only",
                traded=False,
                outcome_status="unknown",
                exit_reason=None,
                gross_pnl_usd=None,
                fees_usd=None,
                net_pnl_usd=None,
            ),
        )
        _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy="mid_cross_deterministic",
            subminute_dir=sub_dir,
            result_doc=_sample_sim_result(
                date_str=date_str,
                scenario_id="prereg_v1_mid_cross_deterministic",
                traded=True,
                outcome_status="closed",
                net_pnl_usd=-134.76,
            ),
        )

        def fail_parity(*args: Any) -> Any:
            raise AssertionError("entry_parity.run must be skipped when journal is missing/empty")

        summary = scorer.score_session(
            date_str=date_str,
            repo=REPO_ROOT,
            subminute_dir=sub_dir,
            out_dir=out_dir,
            parity_out_dir=parity_dir,
            skip_sync=True,
            skip_existing=True,
            entry_parity_fn=fail_parity,
        )
        assert summary["live"]["traded"] is False
        assert summary["live"]["disposition"] == "confirmed_no_entry"
        assert summary["live"]["net_pnl_usd"] == 0.0
        # Unresolved sim with traded=False must NOT count as a trade_action_match!
        assert summary["comparisons"]["T"]["trade_action_match"] is None
        assert summary["comparisons"]["T"]["unresolved"] is True
        # Simulated fill vs confirmed live no-entry yields real signed P&L error.
        assert summary["comparisons"]["M"]["trade_action_match"] is False
        assert summary["comparisons"]["M"]["net_pnl_error_usd"] == -134.76
        expected_reason = "no_entry_journal" if journal_mode == "missing" else "empty_entry_journal"
        assert summary["entry_parity"] == {
            "status": "unavailable",
            "reason": expected_reason,
            "verdicts": None,
        }

    # 2. Multiple live trades on same day -> ValueError.
    multi_doc = _sample_evidence_payload(date_str=date_str)
    multi_doc["trades"].append({**multi_doc["trades"][0], "id": 100018})
    multi_path = tmp_path / "multi.json"
    multi_path.write_text(json.dumps(multi_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="expected at most 1 SPX live trade"):
        scorer.summarize_live_evidence(multi_path, date_str)

    # 3. Missing wing_width derived from symmetric strikes; asymmetric rejected.
    sym_doc = _sample_evidence_payload(
        date_str=date_str, lower=7190.0, center=7230.0, upper=7270.0, include_wing_width=False
    )
    sym_path = tmp_path / "sym.json"
    sym_path.write_text(json.dumps(sym_doc), encoding="utf-8")
    assert scorer.summarize_live_evidence(sym_path, date_str)["wing_width"] == 40

    asym_doc = _sample_evidence_payload(
        date_str=date_str, lower=7190.0, center=7230.0, upper=7280.0, include_wing_width=False
    )
    asym_path = tmp_path / "asym.json"
    asym_path.write_text(json.dumps(asym_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="symmetric wing_width"):
        scorer.summarize_live_evidence(asym_path, date_str)

    # 4. Provisional cash settlement preserves fee_status == "provisional".
    prov_doc = _sample_evidence_payload(
        date_str=date_str, exit_reason="cash_settled", provisional=True
    )
    prov_path = tmp_path / "prov.json"
    prov_path.write_text(json.dumps(prov_doc), encoding="utf-8")
    prov_summary = scorer.summarize_live_evidence(prov_path, date_str)
    assert prov_summary["fee_status"] == "provisional"
    assert prov_summary["actual_fees_usd"] is None
    assert prov_summary["net_pnl_usd"] is not None

    # 5. Traded session with missing or empty entry journal MUST raise.
    for bad_journal in ("missing", "empty"):
        out_dir = tmp_path / f"traded_{bad_journal}"
        parity_dir = tmp_path / f"parity_traded_{bad_journal}"
        ev_dir = out_dir / f"{date_str}-evidence"
        ev_dir.mkdir(parents=True)
        ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
        (ev_dir / "evidence.redacted.json").write_bytes(ev_bytes)
        (ev_dir / "manifest.json").write_text(
            json.dumps(
                {"session": date_str, "files": {"evidence.redacted.json": _sha256_bytes(ev_bytes)}}
            ),
            encoding="utf-8",
        )
        if bad_journal == "empty":
            (ev_dir / f"entry-{date_str}.jsonl").write_text("  \n", encoding="utf-8")
        for pol in ("touch_only", "mid_cross_deterministic"):
            _write_valid_frozen_run(out_dir, date_str=date_str, policy=pol, subminute_dir=sub_dir)
        exc_type = FileNotFoundError if bad_journal == "missing" else RuntimeError
        with pytest.raises(exc_type, match="entry journal"):
            scorer.score_session(
                date_str=date_str,
                repo=REPO_ROOT,
                subminute_dir=sub_dir,
                out_dir=out_dir,
                parity_out_dir=parity_dir,
                skip_sync=True,
                skip_existing=True,
            )


def test_c2_dry_run_makes_no_remote_calls_and_reports_verified_vs_unverified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    date_str = "2026-12-31"
    out_dir = tmp_path / "study"
    parity_dir = tmp_path / "parity"
    sub_dir = tmp_path / "subminute"
    _ensure_subminute_archive(sub_dir, date_str)

    # Create one verified run (T) and one bare unverified run (M).
    _write_valid_frozen_run(out_dir, date_str=date_str, policy="touch_only", subminute_dir=sub_dir)
    bare_m = out_dir / f"{date_str}_mid_cross_deterministic"
    bare_m.mkdir(parents=True)
    (bare_m / "result.json").write_text(
        json.dumps(_sample_sim_result(date_str=date_str)), encoding="utf-8"
    )

    def fail_remote(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("dry-run must never execute remote SSH/SCP or simulations")

    plan = scorer.score_session(
        date_str=date_str,
        repo=REPO_ROOT,
        subminute_dir=sub_dir,
        out_dir=out_dir,
        parity_out_dir=parity_dir,
        skip_sync=False,
        skip_existing=True,
        dry_run=True,
        run_cmd=fail_remote,
        run_frozen_fn=fail_remote,
        entry_parity_fn=fail_remote,
    )
    assert plan["dry_run"] is True
    assert plan["inputs"]["verified_existing_runs"] == {"T": True, "M": False}
    assert "M" in plan["inputs"]["unverified_existing_runs"]
    assert plan["planned_actions"]["load_existing_simulations"] == ["touch_only"]
    assert plan["planned_actions"]["run_simulations"] == ["mid_cross_deterministic"]
    assert not parity_dir.exists()

    rc = scorer.main(
        [
            "--date",
            date_str,
            "--repo",
            str(REPO_ROOT),
            "--subminute-dir",
            str(sub_dir),
            "--out",
            str(out_dir),
            "--parity-out-dir",
            str(parity_dir),
            "--dry-run",
        ]
    )
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["session"] == date_str
    assert parsed["dry_run"] is True


# ---------------------------------------------------------------------------
# Item C3: fill-aware simulate --official-close, --official-closes-json, & identity
# ---------------------------------------------------------------------------


def _make_eod_held_subminute_fixture(
    sub_dir: Path,
    *,
    date_str: str = "2026-12-31",
    manifest_official_close: float | None = None,
    compressed: bool = False,
) -> Path:
    """Create a minimal spx_subminute_v1 fixture that enters a 20W PUT fly and holds to EOD."""
    sub_dir.mkdir(parents=True, exist_ok=True)
    yymmdd = dt.date.fromisoformat(date_str).strftime("%y%m%d")

    def leg(strike: float, bid: float, ask: float, ev_ts: str) -> dict[str, Any]:
        return {
            "symbol": f"SPXW  {yymmdd}P{int(strike * 1000):08d}",
            "strike": strike,
            "option_type": "PUT",
            "bid": bid,
            "ask": ask,
            "mark": round((bid + ask) / 2.0, 4),
            "open_interest": 500,
            "volume": 50,
            "iv": 0.18,
            "event_ts": ev_ts,
        }

    def tick(
        ts: str,
        spot: float,
        lo_b: float,
        lo_a: float,
        mid_b: float,
        mid_a: float,
        hi_b: float,
        hi_a: float,
    ) -> dict[str, Any]:
        return {
            "session_key": date_str,
            "receipt_ts": ts,
            "scheduled_ts": ts,
            "transport": "gateway",
            "spot": spot,
            "vix": 15.0,
            "vix_event_ts": ts,
            "quotes": [
                leg(7265.0, lo_b, lo_a, ts),
                leg(7285.0, mid_b, mid_a, ts),
                leg(7305.0, hi_b, hi_a, ts),
            ],
        }

    ticks = [
        tick(f"{date_str}T15:00:05+00:00", 7300.0, 1.00, 1.05, 2.00, 2.05, 4.90, 4.95),
        tick(f"{date_str}T15:00:10+00:00", 7300.0, 0.95, 1.00, 2.05, 2.10, 4.90, 4.95),
        tick(f"{date_str}T20:59:55+00:00", 7290.0, 1.10, 1.20, 2.00, 2.10, 5.40, 5.50),
    ]
    raw_jsonl = ("\n".join(json.dumps(t) for t in ticks) + "\n").encode("utf-8")
    manifest: dict[str, Any] = {
        "schema_version": "spx_subminute_v1",
        "session_key": date_str,
        "daily_open": 7310.0,
        "official_close": manifest_official_close,
        "prev_close_bars": [["2026-12-30", 7330.0]],
        "market_close_et": "16:00:00",
    }
    if compressed:
        archive_path = sub_dir / f"{date_str}.jsonl.zst"
        zst_bytes = zstandard.ZstdCompressor().compress(raw_jsonl)
        archive_path.write_bytes(zst_bytes)
        manifest["compressed_sha256"] = _sha256_bytes(zst_bytes)
    else:
        archive_path = sub_dir / f"{date_str}.jsonl"
        archive_path.write_bytes(raw_jsonl)

    (sub_dir / f"{date_str}.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return archive_path


def _make_standalone_session_json(
    path: Path,
    *,
    date_str: str = "2026-12-31",
    official_close: float | None = None,
) -> Path:
    yymmdd = dt.date.fromisoformat(date_str).strftime("%y%m%d")

    def leg(strike: float, bid: float, ask: float) -> dict[str, Any]:
        return {
            "symbol": f"SPXW  {yymmdd}P{int(strike * 1000):08d}",
            "strike": strike,
            "option_type": "PUT",
            "bid": bid,
            "ask": ask,
            "mark": round((bid + ask) / 2.0, 4),
            "open_interest": 500,
            "volume": 50,
            "iv": 0.18,
        }

    bundle = {
        "session_key": date_str,
        "daily_open": 7310.0,
        "official_close": official_close,
        "prev_close_bars": [["2026-12-30", 7330.0]],
        "vix_prev_close": 15.0,
        "spot_series": [[f"{date_str}T15:00:05Z", 7300.0, "test"]],
        "vix_series": [[f"{date_str}T15:00:05Z", 15.0, "test"]],
        "chain_snapshots": [
            {
                "snapshot_ts": f"{date_str}T15:00:05Z",
                "receipt_ts": f"{date_str}T15:00:05Z",
                "event_ts": f"{date_str}T15:00:05Z",
                "spot_price": 7300.0,
                "vix_price": 15.0,
                "quotes": [
                    leg(7265.0, 1.00, 1.05),
                    leg(7285.0, 2.00, 2.05),
                    leg(7305.0, 4.90, 4.95),
                ],
            },
            {
                "snapshot_ts": f"{date_str}T15:00:10Z",
                "receipt_ts": f"{date_str}T15:00:10Z",
                "event_ts": f"{date_str}T15:00:10Z",
                "spot_price": 7300.0,
                "vix_price": 15.0,
                "quotes": [
                    leg(7265.0, 0.95, 1.00),
                    leg(7285.0, 2.05, 2.10),
                    leg(7305.0, 4.90, 4.95),
                ],
            },
            {
                "snapshot_ts": f"{date_str}T20:59:55Z",
                "receipt_ts": f"{date_str}T20:59:55Z",
                "event_ts": f"{date_str}T20:59:55Z",
                "spot_price": 7290.0,
                "vix_price": 15.0,
                "quotes": [
                    leg(7265.0, 1.10, 1.20),
                    leg(7285.0, 2.00, 2.10),
                    leg(7305.0, 5.40, 5.50),
                ],
            },
        ],
    }
    path.write_text(json.dumps(bundle), encoding="utf-8")
    return path


def test_c3_external_official_close_resolves_eod_held_position(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "subminute"
    out_dir = tmp_path / "runs"
    _make_eod_held_subminute_fixture(sub_dir, date_str=date_str, manifest_official_close=None)

    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(sub_dir),
            "--date",
            date_str,
            "--fill-policy",
            "touch_only",
            "--out",
            str(out_dir),
            "--run-id",
            "without_close",
        ]
    )
    assert rc == 0
    out_no_close = json.loads(capsys.readouterr().out)
    assert out_no_close["traded"] is True
    assert out_no_close["outcome_status"] == "unknown"
    assert out_no_close["exit_reason"] is None
    assert out_no_close["net_pnl_usd"] is None

    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(sub_dir),
            "--date",
            date_str,
            "--fill-policy",
            "touch_only",
            "--official-close",
            "7290.0",
            "--out",
            str(out_dir),
            "--run-id",
            "with_close",
        ]
    )
    assert rc == 0
    out_with_close = json.loads(capsys.readouterr().out)
    assert out_with_close["traded"] is True
    assert out_with_close["outcome_status"] == "settled"
    assert out_with_close["exit_reason"] == "cash_settled"
    assert out_with_close["exit_price"] == 15.0
    assert out_with_close["net_pnl_usd"] is not None
    run_meta = json.loads(
        (out_dir / "with_close" / "run_metadata.json").read_text(encoding="utf-8")
    )
    assert run_meta["official_close_override"] == 7290.0
    assert run_meta["official_close_source"] == "cli_official_close"


def test_c3_all_four_input_modes_and_subminute_file_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    date_str = "2026-12-31"
    out_dir = tmp_path / "runs"
    closes_file = tmp_path / "closes.json"
    closes_file.write_text(
        json.dumps({date_str: 7290.0, "2026-03-19": 6610.0}),
        encoding="utf-8",
    )

    # 1. --session-json (with populated native close replaced by --official-close)
    sess_json = _make_standalone_session_json(
        tmp_path / "sess.json", date_str=date_str, official_close=7280.0
    )
    rc = fa_cli.main(
        [
            "simulate",
            "--session-json",
            str(sess_json),
            "--fill-policy",
            "touch_only",
            "--official-close",
            "7295.0",
            "--out",
            str(out_dir),
            "--run-id",
            "mode_session_json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exit_price"] == 10.0

    # 2a. --subminute-dir plain .jsonl file (without --date)
    plain_dir = tmp_path / "sub_plain"
    plain_file = _make_eod_held_subminute_fixture(
        plain_dir, date_str=date_str, manifest_official_close=None, compressed=False
    )
    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(plain_file),
            "--fill-policy",
            "touch_only",
            "--official-closes-json",
            str(closes_file),
            "--out",
            str(out_dir),
            "--run-id",
            "mode_sub_plain_file",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exit_price"] == 15.0

    # 2b. --subminute-dir compressed .jsonl.zst file (without --date)
    zst_dir = tmp_path / "sub_zst"
    zst_file = _make_eod_held_subminute_fixture(
        zst_dir, date_str=date_str, manifest_official_close=None, compressed=True
    )
    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(zst_file),
            "--fill-policy",
            "touch_only",
            "--official-closes-json",
            str(closes_file),
            "--out",
            str(out_dir),
            "--run-id",
            "mode_sub_zst_file",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exit_price"] == 15.0

    # 3. --dataset-dir (mini_spx fixture)
    mini_dir = REPO_ROOT / "tests" / "fixtures" / "research" / "mini_spx"
    rc = fa_cli.main(
        [
            "simulate",
            "--dataset-dir",
            str(mini_dir),
            "--date",
            "2026-03-19",
            "--official-closes-json",
            str(closes_file),
            "--out",
            str(out_dir),
            "--run-id",
            "mode_dataset",
        ]
    )
    assert rc == 0
    out_ds = json.loads(capsys.readouterr().out)
    assert out_ds["session_key"] == "2026-03-19"
    ds_meta = json.loads(
        (out_dir / "mode_dataset" / "run_metadata.json").read_text(encoding="utf-8")
    )
    assert ds_meta["official_close_override"] == 6610.0

    # 4. --audit-root (mocked offline bundle loader)
    cfg = load_config(REPO_ROOT / "configs" / "config.yaml")
    sim_input = fa_evidence.load_standalone_session_json(sess_json, cfg)
    monkeypatch.setattr(
        fa_evidence,
        "load_pilot_audit_bundle",
        lambda audit_root, repo_root, config: {"simulation_inputs": {date_str: sim_input}},
    )
    rc = fa_cli.main(
        [
            "simulate",
            "--audit-root",
            str(tmp_path / "fake_audit"),
            "--date",
            date_str,
            "--fill-policy",
            "touch_only",
            "--official-closes-json",
            str(closes_file),
            "--out",
            str(out_dir),
            "--run-id",
            "mode_audit",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exit_price"] == 15.0


def test_c3_session_identity_conflicts_and_multiple_input_modes_rejected(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    out_dir = tmp_path / "runs"
    sess_json = _make_standalone_session_json(tmp_path / "sess.json", date_str=date_str)
    sub_dir = tmp_path / "sub"
    sub_file = _make_eod_held_subminute_fixture(sub_dir, date_str=date_str, compressed=True)

    # 1. Multiple input modes rejected.
    with pytest.raises(SystemExit, match="provide only one input mode"):
        fa_cli.main(
            [
                "simulate",
                "--session-json",
                str(sess_json),
                "--subminute-dir",
                str(sub_dir),
                "--date",
                date_str,
                "--out",
                str(out_dir),
            ]
        )

    # 2. Conflicting --date on --session-json rejected.
    with pytest.raises(SystemExit, match="conflicts with session JSON"):
        fa_cli.main(
            [
                "simulate",
                "--session-json",
                str(sess_json),
                "--date",
                "2026-12-30",
                "--out",
                str(out_dir),
            ]
        )

    # 3. Conflicting --date on file-mode --subminute-dir rejected in both evidence & CLI.
    cfg = load_config(REPO_ROOT / "configs" / "config.yaml")
    with pytest.raises(ValueError, match="filename date 2026-12-31 conflicts"):
        fa_evidence.load_subminute_session(sub_file, dt.date(2026, 12, 30), cfg)

    with pytest.raises(SystemExit, match="filename date 2026-12-31 conflicts"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(sub_file),
                "--date",
                "2026-12-30",
                "--out",
                str(out_dir),
            ]
        )

    # 4. Conflicting manifest session_key rejected in evidence.py.
    bad_manifest_dir = tmp_path / "bad_manifest"
    bad_file = _make_eod_held_subminute_fixture(bad_manifest_dir, date_str=date_str)
    manifest_p = bad_manifest_dir / f"{date_str}.manifest.json"
    m = json.loads(manifest_p.read_text(encoding="utf-8"))
    m["session_key"] = "2026-12-30"
    manifest_p.write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest session_key '2026-12-30' conflicts"):
        fa_evidence.load_subminute_session(bad_file, dt.date(2026, 12, 31), cfg)


@pytest.mark.parametrize(
    "payload",
    [
        {"2026-12-31": 7290.0},
        {
            "2026-12-31": {
                "official_close": 7290.0,
                "source": "canonical_spx_minute_export:spx_0dte_prospective/daily_bars.parquet",
            }
        },
        {"closes": {"2026-12-31": 7290.0}},
        {"closes": {"2026-12-31": {"official_close": 7290.0}}},
    ],
)
def test_c3_official_closes_json_schemas_resolve_eod_settlement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], payload: dict[str, Any]
) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "subminute"
    out_dir = tmp_path / "runs"
    _make_eod_held_subminute_fixture(sub_dir, date_str=date_str, manifest_official_close=None)
    closes_file = tmp_path / "official-closes.json"
    closes_file.write_text(json.dumps(payload), encoding="utf-8")

    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(sub_dir),
            "--date",
            date_str,
            "--fill-policy",
            "touch_only",
            "--official-closes-json",
            str(closes_file),
            "--out",
            str(out_dir),
            "--run-id",
            "from_json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["outcome_status"] == "settled"
    assert out["exit_reason"] == "cash_settled"
    assert out["exit_price"] == 15.0


def test_c3_works_with_repo_v3_official_closes_json() -> None:
    v3_closes = (
        REPO_ROOT
        / "reports"
        / "research"
        / "spx-regime-adaptation-prospective-v3"
        / "official-closes.json"
    )
    if not v3_closes.is_file():
        pytest.skip("private v3 official-closes.json not present in checkout")
    val = fa_cli._lookup_official_close_json(v3_closes, "2026-12-30")
    assert val == 7331.44


def test_c3_precedence_strict_json_conflict_and_invalid_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "subminute"
    out_dir = tmp_path / "runs"
    # Manifest has 7280 (intrinsic 15). JSON has 7285 (intrinsic 20). Explicit 7295 (intrinsic 10).
    _make_eod_held_subminute_fixture(sub_dir, date_str=date_str, manifest_official_close=7280.0)

    closes_with_date = tmp_path / "closes_with_date.json"
    closes_with_date.write_text(json.dumps({date_str: 7285.0}), encoding="utf-8")

    # 1. JSON replaces populated native manifest close.
    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(sub_dir),
            "--date",
            date_str,
            "--fill-policy",
            "touch_only",
            "--official-closes-json",
            str(closes_with_date),
            "--out",
            str(out_dir),
            "--run-id",
            "json_replaces_manifest",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exit_price"] == 20.0

    # 2. Explicit --official-close replaces populated native manifest close.
    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(sub_dir),
            "--date",
            date_str,
            "--fill-policy",
            "touch_only",
            "--official-close",
            "7295.0",
            "--out",
            str(out_dir),
            "--run-id",
            "explicit_replaces_manifest",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exit_price"] == 10.0

    # 3. Agreeing --official-close and --official-closes-json succeed cleanly.
    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(sub_dir),
            "--date",
            date_str,
            "--fill-policy",
            "touch_only",
            "--official-close",
            "7285.0",
            "--official-closes-json",
            str(closes_with_date),
            "--out",
            str(out_dir),
            "--run-id",
            "both_agree",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exit_price"] == 20.0

    # 4. Missing key or null in --official-closes-json raises SystemExit (no silent fallback).
    for bad_payload, msg in (
        ({"2026-12-30": 7331.44}, "has no entry for session"),
        ({date_str: None}, "is null"),
        ({date_str: {"official_close": None}}, "is null"),
        ({date_str: {"source": "only_source"}}, "missing 'official_close' or 'close'"),
    ):
        bad_json = tmp_path / "strict_missing.json"
        bad_json.write_text(json.dumps(bad_payload), encoding="utf-8")
        with pytest.raises(SystemExit, match=msg):
            fa_cli.main(
                [
                    "simulate",
                    "--subminute-dir",
                    str(sub_dir),
                    "--date",
                    date_str,
                    "--official-closes-json",
                    str(bad_json),
                    "--out",
                    str(out_dir),
                ]
            )

    # 5. Conflicting --official-close vs --official-closes-json rejected clearly.
    with pytest.raises(SystemExit, match="conflicting official close"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(sub_dir),
                "--date",
                date_str,
                "--official-close",
                "7295.0",
                "--official-closes-json",
                str(closes_with_date),
                "--out",
                str(out_dir),
            ]
        )

    # 6. Non-positive, non-finite, bool, and oversized int (OverflowError) rejected clearly.
    for bad_cli in ("0", "-100.5", "nan", "inf"):
        with pytest.raises(SystemExit, match="positive finite number"):
            fa_cli.main(
                [
                    "simulate",
                    "--subminute-dir",
                    str(sub_dir),
                    "--date",
                    date_str,
                    "--official-close",
                    bad_cli,
                    "--out",
                    str(out_dir),
                ]
            )

    for raw_json_val in ("-5.0", "true", "false", str(10**400)):
        bad_json = tmp_path / "bad_val.json"
        bad_json.write_text(f'{{"{date_str}": {raw_json_val}}}', encoding="utf-8")
        with pytest.raises(SystemExit, match="positive finite number"):
            fa_cli.main(
                [
                    "simulate",
                    "--subminute-dir",
                    str(sub_dir),
                    "--date",
                    date_str,
                    "--official-closes-json",
                    str(bad_json),
                    "--out",
                    str(out_dir),
                ]
            )


def test_c3_write_single_result_protects_provenance_and_symlinks(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "subminute"
    out_dir = tmp_path / "runs"
    _make_eod_held_subminute_fixture(sub_dir, date_str=date_str, manifest_official_close=None)

    # 1. Existing directory containing provenance.json must NOT be overwritten.
    frozen_dir = _write_valid_frozen_run(out_dir, date_str=date_str, policy="touch_only")
    orig_result = (frozen_dir / "result.json").read_bytes()
    with pytest.raises(SystemExit, match="provenance-bearing run directory"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(sub_dir),
                "--date",
                date_str,
                "--fill-policy",
                "touch_only",
                "--official-close",
                "7290.0",
                "--out",
                str(out_dir),
                "--run-id",
                f"{date_str}_touch_only",
            ]
        )
    assert (frozen_dir / "result.json").read_bytes() == orig_result

    # 2. Symlink target directory must NOT be written into.
    real_target = tmp_path / "real_target"
    real_target.mkdir()
    link_dir = out_dir / "symlink_run"
    link_dir.symlink_to(real_target, target_is_directory=True)
    with pytest.raises(SystemExit, match="symlink run directory"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(sub_dir),
                "--date",
                date_str,
                "--fill-policy",
                "touch_only",
                "--out",
                str(out_dir),
                "--run-id",
                "symlink_run",
            ]
        )
    assert not (real_target / "result.json").exists()


def test_c3_help_notes_replacement_and_frozen_tag_omission(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        fa_cli.main(["simulate", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--official-close" in help_text
    assert "--official-closes-json" in help_text
    assert "replaces any" in help_text
    assert "must agree" in help_text
    assert "prereg/spx-fill-aware-v1" in help_text


# ---------------------------------------------------------------------------
# P1 / P2 / P3 Hardening Tests
# ---------------------------------------------------------------------------


def test_p1_run_frozen_fill_aware_provenance_hashes_and_git_engine_sha256(
    tmp_path: Path,
) -> None:
    date_str = "2026-12-31"
    bundle_dir = tmp_path / "frozen-bundle"
    sub_dir = tmp_path / "subminute"
    out_dir = tmp_path / "runs"

    archive_path = _make_eod_held_subminute_fixture(
        sub_dir, date_str=date_str, manifest_official_close=None, compressed=True
    )
    manifest_path = sub_dir / f"{date_str}.manifest.json"

    expected_git_engine_sha = fa_runner.expected_frozen_engine_sha256(REPO_ROOT)
    assert len(expected_git_engine_sha) == 64

    res = fa_runner.run_frozen_fill_aware(
        repo=REPO_ROOT,
        bundle_dir=bundle_dir,
        date=date_str,
        fill_policy="touch_only",
        subminute_dir=sub_dir,
        out_dir=out_dir,
    )
    assert res["ok"] is True
    # Direct git tree computation MUST match the materialized bundle engine hash byte-for-byte.
    assert expected_git_engine_sha == fa_runner._engine_sha256(bundle_dir)

    run_dir = out_dir / f"{date_str}_touch_only"
    prov = json.loads((run_dir / "provenance.json").read_text(encoding="utf-8"))
    assert prov["engine_sha256"] == expected_git_engine_sha
    assert prov["input_archive_file"] == archive_path.name
    assert prov["input_archive_sha256"] == health.sha256_file(archive_path)
    assert prov["input_manifest_sha256"] == health.sha256_file(manifest_path)
    assert prov["result_sha256"] == health.sha256_file(run_dir / "result.json")
    assert prov["event_ledger_sha256"] == health.sha256_file(run_dir / "event_ledger.jsonl")
    assert prov["run_metadata_sha256"] == health.sha256_file(run_dir / "run_metadata.json")

    # End-to-end reuse verification passes on the freshly produced run.
    verified = scorer.verify_reusable_frozen_run(
        run_dir,
        date_str=date_str,
        policy="touch_only",
        subminute_dir=sub_dir,
        repo=REPO_ROOT,
    )
    assert verified["result"]["session_key"] == date_str

    # Mutating the input archive behind a scored run invalidates reuse.
    archive_path.write_bytes(archive_path.read_bytes() + b"\x00")
    with pytest.raises(RuntimeError, match="input archive SHA-256 mismatch"):
        scorer.verify_reusable_frozen_run(
            run_dir,
            date_str=date_str,
            policy="touch_only",
            subminute_dir=sub_dir,
            repo=REPO_ROOT,
        )


def test_p1_cli_refuses_writing_into_canonical_v1_study_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    date_str = "2026-12-31"
    fake_repo = tmp_path / "repo"
    canonical_v1 = fake_repo / "reports" / "research" / "spx-fill-aware-prereg-v1"
    legacy_run = canonical_v1 / f"{date_str}_touch_only"
    legacy_run.mkdir(parents=True)
    legacy_bytes = b'{"session_key": "2026-12-31", "legacy": true}\n'
    (legacy_run / "result.json").write_bytes(legacy_bytes)

    sub_dir = tmp_path / "subminute"
    _make_eod_held_subminute_fixture(sub_dir, date_str=date_str, manifest_official_close=None)
    monkeypatch.setattr(fa_cli, "REPO_ROOT", fake_repo)

    # 1. Direct write targeting a legacy provenance-free cohort run inside canonical v1 -> refused!
    with pytest.raises(SystemExit, match="canonical frozen v1 study directory"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(sub_dir),
                "--date",
                date_str,
                "--fill-policy",
                "touch_only",
                "--official-close",
                "7290.0",
                "--out",
                str(canonical_v1),
                "--run-id",
                f"{date_str}_touch_only",
            ]
        )
    assert (legacy_run / "result.json").read_bytes() == legacy_bytes

    # 2. Nested subdirectory inside canonical v1 -> refused!
    with pytest.raises(SystemExit, match="canonical frozen v1 study directory"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(sub_dir),
                "--date",
                date_str,
                "--fill-policy",
                "touch_only",
                "--out",
                str(canonical_v1 / "diagnostics"),
                "--run-id",
                "probe",
            ]
        )
    assert not (canonical_v1 / "diagnostics").exists()

    # 3. Parent --out with --run-id resolving onto canonical v1 -> refused!
    with pytest.raises(SystemExit, match="canonical frozen v1 study directory"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(sub_dir),
                "--date",
                date_str,
                "--fill-policy",
                "touch_only",
                "--out",
                str(fake_repo / "reports" / "research"),
                "--run-id",
                "spx-fill-aware-prereg-v1",
            ]
        )
    assert not (canonical_v1 / "result.json").exists()


def test_p1_skip_sync_verifies_retrieval_manifest_and_entry_journal_date(
    tmp_path: Path,
) -> None:
    date_str = "2026-12-31"
    out_dir = tmp_path / "study"
    ev_dir = out_dir / f"{date_str}-evidence"
    ev_dir.mkdir(parents=True)

    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
    manifest_bytes = json.dumps(
        {"session": date_str, "files": {"evidence.redacted.json": _sha256_bytes(ev_bytes)}}
    ).encode("utf-8")
    closeout_bytes = b"closeout ok\n"
    journal_bytes = f'{{"step": 0, "expiration": "{date_str}"}}\n'.encode()

    (ev_dir / "evidence.redacted.json").write_bytes(ev_bytes)
    (ev_dir / "manifest.json").write_bytes(manifest_bytes)
    (ev_dir / "closeout.log").write_bytes(closeout_bytes)
    (ev_dir / f"entry-{date_str}.jsonl").write_bytes(journal_bytes)

    rm = {
        "session": date_str,
        "files": {
            "evidence.redacted.json": _sha256_bytes(ev_bytes),
            "manifest.json": _sha256_bytes(manifest_bytes),
            "closeout.log": _sha256_bytes(closeout_bytes),
            f"entry-{date_str}.jsonl": _sha256_bytes(journal_bytes),
        },
    }
    (ev_dir / "retrieval-manifest.json").write_text(json.dumps(rm), encoding="utf-8")

    # 1. Valid bundle passes cleanly.
    verified = scorer.verify_local_evidence_bundle(ev_dir, date_str)
    assert verified["retrieval_manifest_verified"] is True
    assert verified["evidence_sha256"] == _sha256_bytes(ev_bytes)

    # 2. Tampering a file listed in retrieval-manifest.json -> rejected!
    (ev_dir / "closeout.log").write_bytes(b"TAMPERED closeout\n")
    with pytest.raises(
        RuntimeError, match="retrieval-manifest.json SHA-256 mismatch.*closeout.log"
    ):
        scorer.verify_local_evidence_bundle(ev_dir, date_str)
    (ev_dir / "closeout.log").write_bytes(closeout_bytes)

    # 3. Wrong session in retrieval-manifest.json -> rejected!
    (ev_dir / "retrieval-manifest.json").write_text(
        json.dumps({**rm, "session": "2026-12-30"}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="retrieval-manifest.json session"):
        scorer.verify_local_evidence_bundle(ev_dir, date_str)
    (ev_dir / "retrieval-manifest.json").write_text(json.dumps(rm), encoding="utf-8")

    # 4. Wrong-date entry journal (even with matching retrieval-manifest hash) -> rejected!
    bad_journal = b'{"step": 0, "expiration": "2026-12-30"}\n'
    (ev_dir / f"entry-{date_str}.jsonl").write_bytes(bad_journal)
    rm["files"][f"entry-{date_str}.jsonl"] = _sha256_bytes(bad_journal)
    (ev_dir / "retrieval-manifest.json").write_text(json.dumps(rm), encoding="utf-8")
    with pytest.raises(RuntimeError, match="entry journal.*date '2026-12-30' != '2026-12-31'"):
        scorer.verify_local_evidence_bundle(ev_dir, date_str)


def test_p2_empty_observe_accepted_and_optional_scp_failures_nonfatal(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
    ev_sha = _sha256_bytes(ev_bytes)
    stdout = _make_remote_inspection_stdout(
        date_str=date_str,
        observe="",  # empty OBSERVE="" treated as "0" per common.sh
        rehearsal="",  # empty REHEARSAL="" treated as "0" per common.sh
        include_paired_report=True,
        include_rel_files=("pricing-report.txt", "closeout.log"),
    )
    remote_files: dict[str, bytes] = {
        "evidence.redacted.json": ev_bytes,
        "manifest.json": json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": ev_sha}}
        ).encode("utf-8"),
        "closeout.log": b"done\n",
        f"{date_str}.jsonl": b'{"step": 0, "expiration": "2026-12-31"}\n',
    }

    def fake_run_optional_fail(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        remote_name = Path(cmd[-2].split(":", 1)[1]).name
        dest = Path(cmd[-1])
        if remote_name in ("paired-report.md", "pricing-report.txt"):
            # Simulate partial write before non-zero scp exit; sync must clean it up and continue.
            dest.write_bytes(b"partial-junk")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="scp: permission denied")
        dest.write_bytes(remote_files[remote_name])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out_dir = tmp_path / "study"
    info = scorer.sync_session_evidence(
        "billy@helios", date_str, out_dir, run_cmd=fake_run_optional_fail
    )
    assert info["synced"] is True
    assert info["missing_optional_files"] == ["paired-report.md", "pricing-report.txt"]
    assert set(info["optional_transfer_failures"]) == {"paired-report.md", "pricing-report.txt"}
    assert "permission denied" in info["optional_transfer_failures"]["pricing-report.txt"]

    vdir = Path(info["version_dir"])
    assert not (vdir / "paired-report.md").exists()
    assert not (vdir / "pricing-report.txt").exists()
    rm = json.loads((vdir / "retrieval-manifest.json").read_text(encoding="utf-8"))
    assert set(rm["optional_transfer_failures"]) == {"paired-report.md", "pricing-report.txt"}
    assert "paired-report.md" not in rm["files"]
    assert "pricing-report.txt" not in rm["files"]
    # Resulting bundle passes strict --skip-sync local verification!
    assert scorer.verify_local_evidence_bundle(out_dir / f"{date_str}-evidence", date_str)[
        "retrieval_manifest_verified"
    ]

    # Required file (closeout.log) failing SCP MUST still abort sync.
    def fake_run_required_fail(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        remote_name = Path(cmd[-2].split(":", 1)[1]).name
        if remote_name == "closeout.log":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="scp: lost connection")
        Path(cmd[-1]).write_bytes(remote_files.get(remote_name, b"ok\n"))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with pytest.raises(RuntimeError, match="read-only scp failed.*closeout.log"):
        scorer.sync_session_evidence(
            "billy@helios", date_str, tmp_path / "study_req_fail", run_cmd=fake_run_required_fail
        )


def test_p2_strict_trades_validation_never_silently_books_confirmed_no_entry(
    tmp_path: Path,
) -> None:
    date_str = "2026-12-31"

    # 1. Missing "trades" key -> ValueError (never confirmed_no_entry / $0.00).
    missing_trades = tmp_path / "missing_trades.json"
    missing_trades.write_text(json.dumps({"session": date_str, "orders": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing required 'trades' list"):
        scorer.summarize_live_evidence(missing_trades, date_str)

    # 2. Non-list "trades" -> ValueError.
    null_trades = tmp_path / "null_trades.json"
    null_trades.write_text(json.dumps({"session": date_str, "trades": None}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing required 'trades' list"):
        scorer.summarize_live_evidence(null_trades, date_str)

    # 3. Evidence containing ONLY a wrong-date SPX trade -> ValueError (never confirmed_no_entry!).
    wrong_date_doc = _sample_evidence_payload(date_str="2026-12-30")
    wrong_date_doc["session"] = date_str
    wrong_date_path = tmp_path / "wrong_date_trade.json"
    wrong_date_path.write_text(json.dumps(wrong_date_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="trade_date '2026-12-30' != expected '2026-12-31'"):
        scorer.summarize_live_evidence(wrong_date_path, date_str)

    # 4. SPX trade missing trade_date -> ValueError.
    no_td_doc = _sample_evidence_payload(date_str=date_str)
    del no_td_doc["trades"][0]["trade_date"]
    no_td_path = tmp_path / "no_td_trade.json"
    no_td_path.write_text(json.dumps(no_td_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="missing valid trade_date"):
        scorer.summarize_live_evidence(no_td_path, date_str)

    # 5. Non-dict element in "trades" -> ValueError.
    bad_elem = tmp_path / "bad_elem.json"
    bad_elem.write_text(json.dumps({"session": date_str, "trades": ["bad"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="not a JSON object"):
        scorer.summarize_live_evidence(bad_elem, date_str)


def test_p3_iso_basic_date_filename_loads_in_file_mode_and_checks_conflict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "sub_basic"
    orig_zst = _make_eod_held_subminute_fixture(
        sub_dir, date_str=date_str, manifest_official_close=7290.0, compressed=True
    )
    basic_zst = sub_dir / "20261231.jsonl.zst"
    orig_zst.rename(basic_zst)
    (sub_dir / f"{date_str}.manifest.json").rename(sub_dir / "20261231.manifest.json")

    cfg = load_config(REPO_ROOT / "configs" / "config.yaml")
    sim_input = fa_evidence.load_subminute_session(basic_zst, None, cfg)
    assert sim_input.session_key == date_str
    assert sim_input.official_close == 7290.0

    # CLI file mode without --date succeeds cleanly.
    out_dir = tmp_path / "runs"
    rc = fa_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(basic_zst),
            "--fill-policy",
            "touch_only",
            "--out",
            str(out_dir),
            "--run-id",
            "basic_date_run",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["session_key"] == date_str
    assert out["outcome_status"] == "settled"
    assert out["exit_price"] == 15.0

    # Conflicting --date 2026-12-30 is still rejected cleanly.
    with pytest.raises(ValueError, match="filename date 2026-12-31 conflicts"):
        fa_evidence.load_subminute_session(basic_zst, dt.date(2026, 12, 30), cfg)
    with pytest.raises(SystemExit, match="filename date 2026-12-31 conflicts"):
        fa_cli.main(
            [
                "simulate",
                "--subminute-dir",
                str(basic_zst),
                "--date",
                "2026-12-30",
                "--out",
                str(out_dir),
            ]
        )


def test_p1_compare_cli_and_writer_refuse_frozen_provenance_and_canonical_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from butterfly_guy.research.fill_aware import comparison as fa_comparison

    # 1. Direct write_comparison_artifacts refuses overwriting provenance-bearing run dir.
    frozen_dir = tmp_path / "out" / "2026-12-31_touch_only"
    frozen_dir.mkdir(parents=True)
    orig_ledger = '{"event": "original"}\n'
    orig_meta = '{"orig": true}\n'
    (frozen_dir / "provenance.json").write_text('{"git_tag": "prereg/spx-fill-aware-v1"}\n')
    (frozen_dir / "event_ledger.jsonl").write_text(orig_ledger, encoding="utf-8")
    (frozen_dir / "run_metadata.json").write_text(orig_meta, encoding="utf-8")

    dummy_comp: dict[str, Any] = {
        "session_rows": [],
        "ledger_events": [],
        "summary": {"disposition_counts": {}, "reconstruction_cash_totals": {}, "cohorts": []},
    }
    with pytest.raises(ValueError, match="provenance-bearing run directory"):
        fa_comparison.write_comparison_artifacts(
            comparison=dummy_comp,
            out_dir=tmp_path / "out",
            run_id="2026-12-31_touch_only",
            audit_root=tmp_path,
            repo_root=tmp_path,
            command="test",
        )
    assert (frozen_dir / "event_ledger.jsonl").read_text(encoding="utf-8") == orig_ledger
    assert (frozen_dir / "run_metadata.json").read_text(encoding="utf-8") == orig_meta

    # 2. Direct write_comparison_artifacts refuses canonical v1 study directory
    # (even when provenance-free).
    fake_repo = tmp_path / "repo"
    canonical_v1 = fake_repo / "reports" / "research" / "spx-fill-aware-prereg-v1"
    canonical_v1.mkdir(parents=True)
    with pytest.raises(ValueError, match="canonical frozen v1 study directory"):
        fa_comparison.write_comparison_artifacts(
            comparison=dummy_comp,
            out_dir=canonical_v1,
            run_id="2026-12-23_touch_only",
            audit_root=tmp_path,
            repo_root=fake_repo,
            command="test",
        )

    # 3. `compare` CLI rejects targeting a provenance-bearing run before even loading audit data.
    monkeypatch.setattr(fa_cli, "REPO_ROOT", fake_repo)
    with pytest.raises(SystemExit, match="provenance-bearing run directory"):
        fa_cli.main(
            [
                "compare",
                "--audit-root",
                str(tmp_path / "nonexistent_audit"),
                "--out",
                str(tmp_path / "out"),
                "--run-id",
                "2026-12-31_touch_only",
            ]
        )
    with pytest.raises(SystemExit, match="canonical frozen v1 study directory"):
        fa_cli.main(
            [
                "compare",
                "--audit-root",
                str(tmp_path / "nonexistent_audit"),
                "--out",
                str(canonical_v1),
                "--run-id",
                "2026-12-23_touch_only",
            ]
        )


def test_p1_frozen_runner_snapshots_inputs_preventing_toctou_desync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "sub_toctou"
    archive_path = _make_eod_held_subminute_fixture(
        sub_dir, date_str=date_str, manifest_official_close=None, compressed=True
    )
    manifest_path = sub_dir / f"{date_str}.manifest.json"
    orig_manifest_bytes = manifest_path.read_bytes()
    orig_manifest_sha = _sha256_bytes(orig_manifest_bytes)
    orig_archive_sha = _sha256_bytes(archive_path.read_bytes())

    real_subprocess_run = fa_runner.subprocess.run
    mutated = {"done": False}
    seen_submin_arg: list[str] = []

    def intercept_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        # Right before the frozen simulator launches, mutate the SOURCE manifest to add
        # official_close. Because run_fill_aware snapshots inputs into stage/_inputs first,
        # the simulator replays the snapshotted manifest (official_close=None -> unknown).
        if (
            isinstance(cmd, list)
            and len(cmd) >= 5
            and cmd[1:4] == ["-I", "-B", "-c"]
            and not mutated["done"]
        ):
            mutated["done"] = True
            seen_submin_arg.append(cmd[4])
            updated = json.loads(orig_manifest_bytes.decode("utf-8"))
            updated["official_close"] = 7290.0
            manifest_path.write_text(json.dumps(updated), encoding="utf-8")
        return real_subprocess_run(cmd, *args, **kwargs)

    monkeypatch.setattr(fa_runner.subprocess, "run", intercept_run)
    out_dir = tmp_path / "runs"
    bundle_dir = tmp_path / "bundle"
    res = fa_runner.run_frozen_fill_aware(
        repo=REPO_ROOT,
        bundle_dir=bundle_dir,
        date=date_str,
        fill_policy="touch_only",
        subminute_dir=sub_dir,
        out_dir=out_dir,
    )
    assert mutated["done"] is True
    assert "/inputs" in seen_submin_arg[0]
    prov = res["provenance"]
    assert prov["input_archive_sha256"] == orig_archive_sha
    assert prov["input_manifest_sha256"] == orig_manifest_sha

    # Result reflects the snapshotted manifest (official_close=None -> unknown),
    # NOT the mutated 7290.0.
    run_dir = out_dir / f"{date_str}_touch_only"
    sim_res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert sim_res["outcome_status"] == "unknown"

    # Reuse against the mutated sub_dir is rejected (manifest changed), while reuse against a dir
    # holding the original snapshotted bytes succeeds!
    with pytest.raises(RuntimeError, match="input manifest SHA-256 mismatch"):
        scorer.verify_reusable_frozen_run(
            run_dir,
            date_str=date_str,
            policy="touch_only",
            subminute_dir=sub_dir,
            expected_engine_sha256=fa_runner.expected_frozen_engine_sha256(REPO_ROOT),
        )
    manifest_path.write_bytes(orig_manifest_bytes)
    verified = scorer.verify_reusable_frozen_run(
        run_dir,
        date_str=date_str,
        policy="touch_only",
        subminute_dir=sub_dir,
        expected_engine_sha256=fa_runner.expected_frozen_engine_sha256(REPO_ROOT),
    )
    assert verified["result"]["outcome_status"] == "unknown"


def test_p1_score_session_uses_own_synced_version_dir_under_concurrent_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    date_str = "2026-12-30"
    out_dir = tmp_path / "study"
    parity_dir = tmp_path / "parity"
    sub_dir = tmp_path / "sub"
    _ensure_subminute_archive(sub_dir, date_str)
    eng_sha = fa_runner.expected_frozen_engine_sha256(REPO_ROOT)
    for policy in ("touch_only", "mid_cross_deterministic"):
        _write_valid_frozen_run(
            out_dir,
            date_str=date_str,
            policy=policy,
            subminute_dir=sub_dir,
            provenance_overrides={"engine_sha256": eng_sha},
        )

    # Create two distinct immutable versions v1 and v2; sync returns v1, then a concurrent sync
    # switches the shared `<date>-evidence` symlink to v2 immediately after sync returns!
    versions_root = out_dir / scorer.EVIDENCE_VERSIONS_DIRNAME / date_str
    v1_dir = versions_root / "v1"
    v2_dir = versions_root / "v2"
    v1_dir.mkdir(parents=True)
    v2_dir.mkdir(parents=True)

    ev_v1 = _sample_evidence_payload(
        date_str=date_str, entry_price=2.15, exit_price=0.0, exit_reason="cash_settled"
    )
    ev_v2 = _sample_evidence_payload(
        date_str=date_str, entry_price=3.55, exit_price=1.0, exit_reason="drawdown_morning"
    )
    ev_v1_bytes = json.dumps(ev_v1).encode("utf-8")
    ev_v2_bytes = json.dumps(ev_v2).encode("utf-8")
    (v1_dir / "evidence.redacted.json").write_bytes(ev_v1_bytes)
    (v1_dir / f"entry-{date_str}.jsonl").write_text(
        f'{{"step": 0, "expiration": "{date_str}", "ts": "{date_str}T15:00:05Z", "v": 1}}\n',
        encoding="utf-8",
    )
    (v2_dir / "evidence.redacted.json").write_bytes(ev_v2_bytes)
    (v2_dir / f"entry-{date_str}.jsonl").write_text(
        f'{{"step": 0, "expiration": "{date_str}", "ts": "{date_str}T15:00:05Z", "v": 2}}\n',
        encoding="utf-8",
    )

    shared_link = out_dir / f"{date_str}-evidence"
    os.symlink(f"{scorer.EVIDENCE_VERSIONS_DIRNAME}/{date_str}/v2", shared_link)

    def fake_sync(host: str, d: str, odir: Path, **kwargs: Any) -> dict[str, Any]:
        # Simulate that our sync published v1, and by the time it returns, a concurrent writer
        # has already switched `shared_link` to v2!
        return {
            "synced": True,
            "evidence_dir": str(shared_link),
            "version_id": "v1",
            "version_dir": str(v1_dir),
            "release": f"/opt/butterflyguy-releases/spx-live-{d.replace('-', '')}-abc1234",
            "evidence_remote_dir": (
                "/opt/butterflyguy-releases/spx-live-20261230-abc1234/evidence-1"
            ),
            "evidence_sha256": _sha256_bytes(ev_v1_bytes),
            "missing_optional_files": [],
            "optional_transfer_failures": {},
            "retrieval_manifest_path": str(v1_dir / "retrieval-manifest.json"),
        }

    monkeypatch.setattr(scorer, "sync_session_evidence", fake_sync)
    parity_seen_paths: list[tuple[Path, Path]] = []

    def fake_parity(jpath: Path, epath: Path, cfg: Path, prof: Path) -> dict[str, Any]:
        parity_seen_paths.append((jpath, epath))
        return {
            "session": date_str,
            "journal_rows": 1,
            "live_trades": [100016],
            "missing_journal_rows": 0,
            "verdicts": {"engine": "MATCH", "live_filter": "MATCH"},
            "steps": [],
        }

    summary = scorer.score_session(
        date_str=date_str,
        repo=REPO_ROOT,
        subminute_dir=sub_dir,
        out_dir=out_dir,
        parity_out_dir=parity_dir,
        skip_sync=False,
        skip_existing=True,
        entry_parity_fn=fake_parity,
    )
    # Parity and live summary BOTH read v1 (NOT v2 that the shared symlink now points to)!
    assert parity_seen_paths == [
        (v1_dir / f"entry-{date_str}.jsonl", v1_dir / "evidence.redacted.json")
    ]
    assert summary["live"]["entry_price"] == 2.15
    assert summary["sync"]["evidence_sha256"] == _sha256_bytes(ev_v1_bytes)
    assert summary["sync"]["resolved_evidence_dir"] == str(v1_dir)


def test_p2_skip_sync_requires_journal_hash_in_retrieval_manifest_and_checks_ts_date(
    tmp_path: Path,
) -> None:
    date_str = "2026-12-31"
    ev_dir = tmp_path / f"{date_str}-evidence"
    ev_dir.mkdir(parents=True)

    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
    manifest_bytes = json.dumps(
        {"session": date_str, "files": {"evidence.redacted.json": _sha256_bytes(ev_bytes)}}
    ).encode("utf-8")
    journal_name = f"entry-{date_str}.jsonl"
    good_journal = (
        f'{{"step": 0, "expiration": "{date_str}", "ts": "{date_str}T15:00:16Z"}}\n'.encode()
    )

    (ev_dir / "evidence.redacted.json").write_bytes(ev_bytes)
    (ev_dir / "manifest.json").write_bytes(manifest_bytes)
    (ev_dir / journal_name).write_bytes(good_journal)

    # 1. Retrieval manifest omits entry-<date>.jsonl -> must FAIL (not silently skip journal hash)!
    rm_no_journal = {
        "session": date_str,
        "files": {
            "evidence.redacted.json": _sha256_bytes(ev_bytes),
            "manifest.json": _sha256_bytes(manifest_bytes),
        },
    }
    (ev_dir / "retrieval-manifest.json").write_text(json.dumps(rm_no_journal), encoding="utf-8")
    with pytest.raises(RuntimeError, match=f"missing required hash for {journal_name}"):
        scorer.verify_local_evidence_bundle(ev_dir, date_str)

    # 2. Matching expiration with previous-day `ts` (even with valid manifest hash) -> FAIL.
    bad_ts_journal = (
        f'{{"step": 0, "expiration": "{date_str}", "ts": "2026-12-30T15:00:16Z"}}\n'.encode()
    )
    (ev_dir / journal_name).write_bytes(bad_ts_journal)
    rm_with_journal = {
        "session": date_str,
        "files": {
            "evidence.redacted.json": _sha256_bytes(ev_bytes),
            "manifest.json": _sha256_bytes(manifest_bytes),
            journal_name: _sha256_bytes(bad_ts_journal),
        },
    }
    (ev_dir / "retrieval-manifest.json").write_text(json.dumps(rm_with_journal), encoding="utf-8")
    with pytest.raises(RuntimeError, match="ts date '2026-12-30' != '2026-12-31'"):
        scorer.verify_local_evidence_bundle(ev_dir, date_str)

    # 3. Both expiration AND ts match date_str + hash in retrieval-manifest -> PASS!
    (ev_dir / journal_name).write_bytes(good_journal)
    rm_with_journal["files"][journal_name] = _sha256_bytes(good_journal)
    (ev_dir / "retrieval-manifest.json").write_text(json.dumps(rm_with_journal), encoding="utf-8")
    verified = scorer.verify_local_evidence_bundle(ev_dir, date_str)
    assert verified["retrieval_manifest_verified"] is True


def test_p2_optional_scp_timeout_is_nonfatal_and_cleans_up(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    ev_bytes = json.dumps(_sample_evidence_payload(date_str=date_str)).encode("utf-8")
    ev_sha = _sha256_bytes(ev_bytes)
    stdout = _make_remote_inspection_stdout(
        date_str=date_str,
        observe="0",
        rehearsal="0",
        include_paired_report=True,
        include_rel_files=("pricing-report.txt", "closeout.log"),
    )
    remote_files: dict[str, bytes] = {
        "evidence.redacted.json": ev_bytes,
        "manifest.json": json.dumps(
            {"session": date_str, "files": {"evidence.redacted.json": ev_sha}}
        ).encode("utf-8"),
        "closeout.log": b"done\n",
        f"{date_str}.jsonl": (
            f'{{"step": 0, "expiration": "{date_str}", "ts": "{date_str}T15:00:16Z"}}\n'.encode()
        ),
    }

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        assert cmd[0] == "scp"
        remote_spec = cmd[-2]
        dest = Path(cmd[-1])
        fname = remote_spec.rsplit("/", 1)[-1]
        if fname in ("paired-report.md", "pricing-report.txt"):
            dest.write_bytes(b"partial timeout bytes")
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)
        dest.write_bytes(remote_files[fname])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out_dir = tmp_path / "study"
    info = scorer.sync_session_evidence("billy@helios", date_str, out_dir, run_cmd=fake_run)
    assert info["synced"] is True
    assert sorted(info["missing_optional_files"]) == ["paired-report.md", "pricing-report.txt"]
    assert set(info["optional_transfer_failures"]) == {"paired-report.md", "pricing-report.txt"}
    vdir = Path(info["version_dir"])
    assert not (vdir / "paired-report.md").exists()
    assert not (vdir / "pricing-report.txt").exists()
    assert (vdir / "evidence.redacted.json").is_file()
    assert (vdir / "closeout.log").is_file()


def test_p2_frozen_runner_accepts_explicit_basic_date_archive_file(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "sub_file_mode"
    orig_zst = _make_eod_held_subminute_fixture(
        sub_dir, date_str=date_str, manifest_official_close=7290.0, compressed=True
    )
    basic_zst = sub_dir / "20261231.jsonl.zst"
    orig_zst.rename(basic_zst)
    basic_manifest = sub_dir / "20261231.manifest.json"
    (sub_dir / f"{date_str}.manifest.json").rename(basic_manifest)

    out_dir = tmp_path / "runs"
    bundle_dir = tmp_path / "bundle"
    res = fa_runner.run_frozen_fill_aware(
        repo=REPO_ROOT,
        bundle_dir=bundle_dir,
        date=date_str,
        fill_policy="touch_only",
        subminute_dir=basic_zst,
        out_dir=out_dir,
    )
    prov = res["provenance"]
    assert prov["input_archive_file"] == "20261231.jsonl.zst"
    assert prov["input_archive_sha256"] == _sha256_bytes(basic_zst.read_bytes())
    assert prov["input_manifest_sha256"] == _sha256_bytes(basic_manifest.read_bytes())
    run_dir = out_dir / f"{date_str}_touch_only"
    sim_res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert sim_res["session_key"] == date_str
    assert sim_res["outcome_status"] == "settled"
    assert sorted(p.name for p in run_dir.iterdir()) == [
        "event_ledger.jsonl",
        "provenance.json",
        "result.json",
        "run_metadata.json",
    ]


def test_p3_frozen_runner_isolates_input_snapshot_from_run_id_names(tmp_path: Path) -> None:
    date_str = "2026-12-31"
    sub_dir = tmp_path / "sub_collide"
    _make_eod_held_subminute_fixture(
        sub_dir, date_str=date_str, manifest_official_close=7290.0, compressed=True
    )
    out_dir = tmp_path / "runs"
    bundle_dir = tmp_path / "bundle"

    for tricky_run_id in ("_inputs", "inputs", "out"):
        res = fa_runner.run_frozen_fill_aware(
            repo=REPO_ROOT,
            bundle_dir=bundle_dir,
            date=date_str,
            fill_policy="touch_only",
            subminute_dir=sub_dir,
            out_dir=out_dir,
            run_id=tricky_run_id,
        )
        assert res["ok"] is True
        run_dir = out_dir / tricky_run_id
        published_names = sorted(p.name for p in run_dir.iterdir())
        assert published_names == [
            "event_ledger.jsonl",
            "provenance.json",
            "result.json",
            "run_metadata.json",
        ]
