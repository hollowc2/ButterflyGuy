"""Regression tests for SPX prospective research integrity and recovery."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
STUDY = ROOT / "reports/research/spx-regime-adaptation-prospective-v3"
DEPLOY = ROOT / "deploy/spx-prospective"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

import ingest_daily as ingest  # noqa: E402
import research_health as health  # noqa: E402

from butterfly_guy.core.config import ProfitManagementSettings  # noqa: E402
from butterfly_guy.position.position_manager import PositionState  # noqa: E402
from butterfly_guy.position.state_machine import ProfitStateMachine  # noqa: E402
from butterfly_guy.research.exits import PeakTrailer  # noqa: E402
from butterfly_guy.research.fill_aware.position import (  # noqa: E402
    _PolicyProfitStateMachine,
)
from butterfly_guy.research.market import Fly, FlyPath  # noqa: E402


@pytest.fixture
def v3(monkeypatch):
    """Only the frozen study tests need this private, Git-ignored module."""
    if not (STUDY / "prospective.py").is_file():
        pytest.skip("requires the local SPX v3 prospective study")
    monkeypatch.syspath_prepend(str(STUDY))
    return importlib.import_module("prospective")


def _obs(date: str, z: float, close: float = 100.0) -> dict:
    return {
        "date": date,
        "observation_ts_utc": f"{date}T15:00:00+00:00",
        "spot": 100.0,
        "straddle": 2.0,
        "sigma": 2.5,
        "official_close": close,
        "official_close_available_date": date,
        "z": z,
        "source": "test",
        "source_sha256": "x",
    }


def _path(n: int = 10, credit: float = 1.0) -> FlyPath:
    return FlyPath(
        mark=np.full(n, 2.0),
        debit=np.full(n, 2.2),
        credit=np.full(n, credit),
        observed=np.ones(n, dtype=bool),
        missing=np.zeros(n, dtype=bool),
        crossed=np.zeros(n, dtype=bool),
    )


def _tiny_checkout(tmp_path: Path) -> Path:
    (tmp_path / "reports/research/spx-regime-adaptation-prospective-v3").mkdir(parents=True)
    (tmp_path / "configs").mkdir()
    (tmp_path / health.V3_CALENDAR_REL).parent.mkdir(parents=True, exist_ok=True)
    protocol = tmp_path / health.V3_STUDY_REL / "protocol.json"
    protocol.write_text('{"protocol_version":"spx-regime-adaptation-prospective-v3"}\n')
    prospective = tmp_path / health.V3_STUDY_REL / "prospective.py"
    prospective.write_text("FROZEN = True\n")
    config = tmp_path / "configs/config.yaml"
    config.write_text("strategy: frozen\n")
    calendar = tmp_path / health.V3_CALENDAR_REL
    calendar.write_text("date,event\n")
    manifest = {
        "protocol_version": health.V3_PROTOCOL_VERSION,
        "protocol_sha256": health.sha256_file(protocol),
        "prereg_sha256": None,
        "config_sha256": health.sha256_file(config),
        "calendar_sha256": health.sha256_file(calendar),
        "source_hashes": {
            str(prospective.relative_to(tmp_path)): health.sha256_file(prospective),
        },
    }
    (tmp_path / health.V3_STUDY_REL / "manifest.json").write_text(json.dumps(manifest))
    return tmp_path


def test_production_source_changes_leave_frozen_checkout_intact(tmp_path, monkeypatch):
    """Production commits to config.py after freeze leave a materialized frozen checkout intact."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, env=git_env)
    (repo / "src/butterfly_guy/core").mkdir(parents=True)
    (repo / "src/butterfly_guy/research/data").mkdir(parents=True)
    (repo / "configs").mkdir()
    (repo / "deploy/spx-prospective").mkdir(parents=True)
    (repo / health.V3_PREREG_REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / "src/butterfly_guy/core/config.py").write_text("FROZEN_V = 1\n", encoding="utf-8")
    (repo / "configs/config.yaml").write_text("strategy: frozen\n", encoding="utf-8")
    (repo / health.V3_CALENDAR_REL).write_text("date,event\n", encoding="utf-8")
    (repo / health.V3_PREREG_REL).write_text("# prereg\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "freeze"], check=True, env=git_env
    )
    frozen_commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    # Later production drift on main changes config.py.
    (repo / "src/butterfly_guy/core/config.py").write_text("FROZEN_V = 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "src/butterfly_guy/core/config.py"],
        check=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "prod drift"], check=True, env=git_env
    )

    study = repo / health.V3_STUDY_REL
    study.mkdir(parents=True)
    protocol = study / "protocol.json"
    protocol.write_text('{"protocol_version":"spx-regime-adaptation-prospective-v3"}\n')
    prospective = study / "prospective.py"
    prospective.write_text("FROZEN = True\n")
    runner = repo / health.FROZEN_RUNNER_REL
    runner.write_bytes((DEPLOY / "frozen_runner.py").read_bytes())

    frozen_cfg_blob = subprocess.run(
        ["git", "-C", str(repo), "show", f"{frozen_commit}:src/butterfly_guy/core/config.py"],
        capture_output=True,
        check=True,
    ).stdout
    manifest = {
        "protocol_version": health.V3_PROTOCOL_VERSION,
        "protocol_sha256": health.sha256_file(protocol),
        "prereg_sha256": health.sha256_file(repo / health.V3_PREREG_REL),
        "config_sha256": health.sha256_file(repo / "configs/config.yaml"),
        "calendar_sha256": health.sha256_file(repo / health.V3_CALENDAR_REL),
        "source_hashes": {
            "src/butterfly_guy/core/config.py": hashlib.sha256(frozen_cfg_blob).hexdigest(),
            f"{health.V3_STUDY_REL.as_posix()}/prospective.py": health.sha256_file(prospective),
        },
    }
    manifest_path = study / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))

    monkeypatch.setattr(health, "FROZEN_V3_COMMIT", frozen_commit)
    monkeypatch.setattr(health, "FROZEN_V3_MANIFEST_SHA256", health.sha256_file(manifest_path))
    monkeypatch.setattr(health, "FROZEN_V3_PROTOCOL_SHA256", health.sha256_file(protocol))
    monkeypatch.setattr(health, "FROZEN_RUNNER_SHA256", health.sha256_file(runner))

    checkout = tmp_path / "frozen-checkout"
    info = health.materialize_regime_checkout(repo, checkout)
    assert info["verify"]["ok"] is True
    relative = "src/butterfly_guy/core/config.py"
    assert health._git_head(checkout) == frozen_commit
    assert health._git_head(repo) != frozen_commit
    assert health.sha256_file(checkout / relative) == manifest["source_hashes"][relative]
    assert health.sha256_file(repo / relative) != manifest["source_hashes"][relative]


def test_frozen_source_modification_fails_closed(tmp_path, monkeypatch):
    checkout = _tiny_checkout(tmp_path)
    study = checkout / health.V3_STUDY_REL
    monkeypatch.setattr(
        health, "FROZEN_V3_MANIFEST_SHA256", health.sha256_file(study / "manifest.json")
    )
    monkeypatch.setattr(
        health, "FROZEN_V3_PROTOCOL_SHA256", health.sha256_file(study / "protocol.json")
    )
    assert health.verify_manifest_source_hashes(checkout) == []
    (checkout / health.V3_STUDY_REL / "prospective.py").write_text("TAMPERED = True\n")
    mismatches = health.verify_manifest_source_hashes(checkout)
    expected = (
        "source_sha256:reports/research/"
        "spx-regime-adaptation-prospective-v3/prospective.py"
    )
    assert expected in mismatches


@pytest.mark.research_data
def test_missing_archive_is_explicitly_unresolved(v3, tmp_path, monkeypatch):
    monkeypatch.setattr(v3, "REPO", tmp_path)
    monkeypatch.setattr(v3, "SUB_DIR", tmp_path / "archives")
    monkeypatch.setattr(v3, "STATE_PATH", tmp_path / "state-observations.csv")
    monkeypatch.setattr(v3, "OFFICIAL_CLOSES_PATH", tmp_path / "official-closes.json")
    (tmp_path / "archives").mkdir()
    (tmp_path / "state-observations.csv").write_text(
        "date,observation_ts_utc,spot,straddle,sigma,official_close,"
        "official_close_available_date,z,source,source_sha256\n"
    )
    (tmp_path / "official-closes.json").write_text("{}\n")
    info = health._archive_verification(tmp_path / "archives", dt.date(2026, 12, 24))
    assert info["verified"] is False
    assert info["reason"] == "absent_archive"
    result = v3.evaluate_session(dt.date(2026, 12, 25), fixture=True)
    assert result["coverage_status"] == "absent_archive"
    assert result["outcome_status"] == "absent_archive"
    assert result["exclusion_reason"] == "archive_missing"
    assert result["eligible"] is False


def test_corrupted_archive_is_rejected(tmp_path):
    archive = tmp_path / "2026-12-24.jsonl.zst"
    archive.write_bytes(b"corrupted bytes")
    manifest = {
        "schema_version": "spx_subminute_v1",
        "session_key": "2026-12-24",
        "compressed_sha256": "0" * 64,
        "truncated_lines_skipped": 0,
    }
    (tmp_path / "2026-12-24.manifest.json").write_text(json.dumps(manifest))
    info = health._archive_verification(tmp_path, dt.date(2026, 12, 24))
    assert info["verified"] is False
    assert info["reason"] == "compressed_sha256_mismatch"
    manifest["compressed_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest["truncated_lines_skipped"] = 1
    (tmp_path / "2026-12-24.manifest.json").write_text(json.dumps(manifest))
    info = health._archive_verification(tmp_path, dt.date(2026, 12, 24))
    assert info["verified"] is False
    assert info["reason"] == "truncated_lines"


@pytest.mark.research_data
def test_missing_official_close_remains_unresolved(v3, tmp_path, monkeypatch):
    closes = tmp_path / "official-closes.json"
    closes.write_text("{}\n")
    monkeypatch.setattr(v3, "OFFICIAL_CLOSES_PATH", closes)
    value, source = v3._official_close(dt.date(2026, 12, 24), {"official_close": None})
    assert value is None and source is None

    d = dt.date(2026, 12, 24)
    ts = v3.et_us(d, 12, 0) + np.arange(5) * 5_000_000
    session = SimpleNamespace(
        date=d,
        clock_ts=ts,
        market=SimpleNamespace(ts=ts),
        scheduled_close=dt.time(13, 0),
    )
    entry = {
        "fly": Fly("CALL", 7000, 7040, 7080),
        "ts_us": int(ts[0]),
        "index": 0,
        "debit": 1.0,
    }
    out = v3.run_exit(session, _path(5), entry, PeakTrailer(), "E0", None)
    assert out["status"] == "unresolved_exit"
    assert out["reason"] == "missing_official_close"


@pytest.mark.research_data
def test_duplicate_ingestion_adds_no_duplicate_observation(v3, tmp_path, monkeypatch):
    state = tmp_path / "state-observations.csv"
    state.write_text(
        "date,observation_ts_utc,spot,straddle,sigma,official_close,"
        "official_close_available_date,z,source,source_sha256\n"
    )
    revisions = tmp_path / "state-observation-revisions.jsonl"
    monkeypatch.setattr(v3, "STATE_PATH", state)
    monkeypatch.setattr(v3, "STATE_REVISION_LOG", revisions)
    record = _obs("2026-12-22", 0.4)
    v3.append_state_observation(record)
    v3.append_state_observation(record)
    rows = v3.load_state_observations()
    assert len(rows) == 1
    assert rows[0]["date"] == "2026-12-22"
    assert revisions.exists() is False


@pytest.mark.research_data
def test_out_of_order_ingestion_sorts_chronologically(v3, tmp_path, monkeypatch):
    state = tmp_path / "state-observations.csv"
    state.write_text(
        "date,observation_ts_utc,spot,straddle,sigma,official_close,"
        "official_close_available_date,z,source,source_sha256\n"
    )
    revisions = tmp_path / "state-observation-revisions.jsonl"
    monkeypatch.setattr(v3, "STATE_PATH", state)
    monkeypatch.setattr(v3, "STATE_REVISION_LOG", revisions)
    v3.append_state_observation(_obs("2026-12-22", 0.4))
    v3.append_state_observation(_obs("2026-12-21", 0.2))
    rows = v3.load_state_observations()
    assert [row["date"] for row in rows] == ["2026-12-21", "2026-12-22"]
    state_for_23 = v3.causal_state(rows, dt.date(2026, 12, 23))
    assert state_for_23["prior_observation_count"] == 2


@pytest.mark.research_data
def test_early_close_session_uses_1300_boundary(v3):
    d = dt.date(2026, 12, 24)
    close_time = v3.scheduled_close_for(d)
    assert close_time == dt.time(13, 0)
    ts = v3.et_us(d, 12, 0) + np.arange(0, 721) * 5_000_000
    close_us = v3.et_us(d, 13, 0)
    assert v3.clock_coverage(ts, close_us - 60_000_000, close_us) is True
    assert v3.clock_coverage(ts, v3.et_us(d, 15, 59), v3.et_us(d, 16, 0)) is False


def test_failed_remote_transfer_preserves_existing_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "_ssh_command", lambda: ["ssh"])
    monkeypatch.setattr(ingest, "INGESTION_LOG", tmp_path / "daily-ingestion.jsonl")
    monkeypatch.setattr(ingest, "ARCHIVE_DIR", tmp_path)
    archive = tmp_path / "2026-12-24.jsonl.zst"
    archive.write_bytes(b"captured evidence")
    manifest = {
        "schema_version": "spx_subminute_v1",
        "session_key": "2026-12-24",
        "compressed_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    (tmp_path / "2026-12-24.manifest.json").write_text(json.dumps(manifest))

    def failed_run(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args=[], returncode=255, stdout="", stderr="rsync failed: Permission denied"
        )

    monkeypatch.setattr(ingest, "run", failed_run)
    synced, errors = ingest.sync_archives()
    assert archive.read_bytes() == b"captured evidence"
    assert synced == 1
    assert any("rsync failed" in error for error in errors)


def test_missing_eligible_pilot_session_detected(tmp_path):
    study = tmp_path / health.FILL_AWARE_STUDY_REL
    study.mkdir(parents=True)
    (study / "pilot-sessions.json").write_text(
        json.dumps({"sessions": [{"date": "2026-12-21"}, {"date": "2026-12-22"}]})
    )
    (study / "2026-12-21-scorecard.md").write_text("# session 1\n")
    result = health.build_fill_aware_health(
        tmp_path,
        tag_commit=health.FILL_AWARE_COMMIT,
    )
    assert result["scored_sessions"] == ["2026-12-21"]
    assert result["missing_eligible_sessions"] == ["2026-12-22"]
    assert result["missing_eligible_session_count"] == 1


def test_manual_live_exit_kept_and_reported_separately(tmp_path):
    study = tmp_path / health.FILL_AWARE_STUDY_REL
    study.mkdir(parents=True)
    (study / "pilot-sessions.json").write_text(
        json.dumps({"sessions": [{"date": "2026-12-21"}, {"date": "2026-12-22"}]})
    )
    for date_str in ("2026-12-21", "2026-12-22"):
        (study / f"{date_str}-scorecard.md").write_text("# scorecard\n")
    manual_dir = study / "2026-12-22_touch_only"
    manual_dir.mkdir()
    (manual_dir / "result.json").write_text(
        json.dumps(
            {
                "outcome_status": "closed",
                "exit_reason": "manual_close",
                "metadata": {"manual_intervention": True},
            }
        )
    )
    result = health.build_fill_aware_health(tmp_path, tag_commit=health.FILL_AWARE_COMMIT)
    assert result["missing_eligible_sessions"] == []
    assert result["manual_close_sessions"] == ["2026-12-22"]
    assert result["unresolved_sessions"] == 0
    assert (
        health.classify_fill_aware_disposition(exit_reason="manual_close")
        == "manual_close_counted_separately"
    )
    assert (
        health.classify_fill_aware_disposition(exit_reason="drawdown_morning")
        == "automated_exit"
    )


@pytest.mark.research_data
def test_repeated_evaluation_produces_identical_results(v3, tmp_path, monkeypatch):
    monkeypatch.setattr(v3, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(v3, "FIXTURES_DIR", tmp_path / "fixtures")
    result = {
        "protocol_version": v3.PROTOCOL_VERSION,
        "date": "2026-12-24",
        "evidence_hash": "same-evidence",
        "evaluated_utc": "2026-12-24T21:00:00+00:00",
        "eligible": True,
        "in_cohort": True,
        "coverage_status": "archive_complete",
        "outcome_status": "confirmed_no_entry",
        "state": {"rms10": {"value": 0.2}, "rms20": {"value": 0.2}},
    }
    monkeypatch.setattr(v3, "evaluate_session", lambda *_a, **_k: dict(result))
    first = v3.run_dates([dt.date(2026, 12, 24)])
    second = v3.run_dates([dt.date(2026, 12, 24)])
    assert first == second
    files = list((tmp_path / "results/2026-12-24").glob("*.json"))
    assert len(files) == 1
    assert health.read_json(files[0])["outcome_status"] == "confirmed_no_entry"
    info = {"archive_sha256": "a", "manifest_sha256": "m", "official_close": 7000.0}
    obs = [_obs(f"2026-12-{i:02d}", 0.2) for i in range(1, 12)]
    state = v3.causal_state(obs, dt.date(2026, 12, 24))
    payload = v3.canonical_json(v3._evidence_payload(dt.date(2026, 12, 24), info, state))
    h1 = v3.sha256_bytes(payload.encode())
    h2 = v3.sha256_bytes(payload.encode())
    assert h1 == h2


def test_interrupted_ingestion_preserves_report_and_recovers(tmp_path, monkeypatch):
    study = tmp_path / "study"
    frozen = tmp_path / "frozen_study"
    (study / "results").mkdir(parents=True)
    (study / "fixtures").mkdir()
    frozen.mkdir(parents=True)
    (study / "status.json").write_text('{"valid": true}\n')
    (study / "report.md").write_text("valid report\n")
    monkeypatch.setattr(ingest, "STUDY", study)
    monkeypatch.setattr(ingest, "FROZEN_STUDY", frozen)
    monkeypatch.setattr(ingest, "FROZEN_CHECKOUT", tmp_path / "frozen_checkout")
    monkeypatch.setattr(ingest, "SYNC_ARTIFACTS", ("status.json", "report.md"))

    before_status = (study / "status.json").read_text()
    before_report = (study / "report.md").read_text()
    monkeypatch.setattr(ingest, "verify_frozen", lambda: ["frozen protocol integrity failure"])
    rc, errors = ingest.run_evaluator(dt.date(2026, 12, 27))
    assert rc == 1
    assert errors
    assert (study / "status.json").read_text() == before_status
    assert (study / "report.md").read_text() == before_report

    (frozen / "status.json").write_text('{"recovered": true}\n')
    (frozen / "report.md").write_text("recovered report\n")
    ingest.sync_frozen_artifacts()
    assert health.read_json(study / "status.json")["recovered"] is True
    assert (study / "report.md").read_text() == "recovered report\n"
    assert (study / "current").is_symlink()
    assert not (frozen / "status.json").is_symlink()
    assert not (frozen / "report.md").is_symlink()


def test_runtime_and_registered_arming_semantics_stay_distinct():
    settings = ProfitManagementSettings()
    position = PositionState(
        entry_price=1.0,
        current_value=1.0,
        peak_value=1.0,
        pnl=0.0,
        drawdown_from_peak=0.0,
        time_regime="morning",
        minutes_to_close=300.0,
        minutes_since_open=10.0,
    )
    runtime = ProfitStateMachine(settings)
    runtime._update_state(position)
    assert runtime._ever_in_profit is False  # runtime requires strict mark > entry

    registered_ge = _PolicyProfitStateMachine(settings, strict_gt_entry=False)
    registered_ge._update_state(position)
    assert registered_ge._ever_in_profit is True  # frozen live_ge_breakeven

    registered_gt = _PolicyProfitStateMachine(settings, strict_gt_entry=True)
    registered_gt._update_state(position)
    assert registered_gt._ever_in_profit is False
