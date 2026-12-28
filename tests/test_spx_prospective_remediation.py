"""Comprehensive isolated tests for SPX prospective pipeline remediation (F-01..F-22).

Every test operates strictly on disposable, unrelated temporary fixtures under
pytest's tmp_path.  No test reads or writes the canonical study outputs,
shared /tmp/spx-regime-v3-frozen path, or live services.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

DEPLOY_DIR = Path(__file__).resolve().parents[1] / "deploy" / "spx-prospective"
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import ingest_daily as ingest  # noqa: E402
import research_health as health  # noqa: E402
import run_fill_aware as fa_runner  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test Bot",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test Bot",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return proc.stdout.strip()


def _synthetic_prospective_source(*, fail_on_report: bool = False) -> str:
    report_block = (
        "        sys.stderr.write('simulated report failure\\n')\n"
        "        return 2\n"
        if fail_on_report
        else (
            "        RESULTS_DIR.mkdir(parents=True, exist_ok=True)\n"
            "        dates = sorted(p.name for p in RESULTS_DIR.iterdir() if p.is_dir())\n"
            "        status = {\n"
            "            'checked_utc': '2026-12-24T20:00:00+00:00',\n"
            "            'evaluated_dates': dates,\n"
            "            'eligible_sessions': len(dates),\n"
            "            'origin': butterfly_guy.__file__,\n"
            "        }\n"
            "        (STUDY_DIR / 'status.json').write_text(json.dumps(status, indent=2) + '\\n')\n"
            "        (STUDY_DIR / 'report.md').write_text(f'# Report dates={dates}\\n')\n"
            "        (STUDY_DIR / 'report.html').write_text(f'<html>{dates}</html>\\n')\n"
            "        (STUDY_DIR / 'session-journal.jsonl').write_text(\n"
            "            ''.join(json.dumps({'date': d}) + '\\n' for d in dates)\n"
            "        )\n"
            "        (STUDY_DIR / 'coverage-ledger.csv').write_text(\n"
            "            'date\\n' + '\\n'.join(dates) + '\\n'\n"
            "        )\n"
            "        return 0\n"
        )
    )
    return (
        "import argparse, csv, datetime as dt, json, re, sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "import butterfly_guy\n"
        "import butterfly_guy.core.config as cfg_mod\n"
        "REPO = Path(__file__).resolve().parents[3]\n"
        "STUDY_DIR = Path(__file__).resolve().parent\n"
        "SUB_DIR = REPO / 'data' / 'spx-subminute'\n"
        "RESULTS_DIR = STUDY_DIR / 'results'\n"
        "FIXTURES_DIR = STUDY_DIR / 'fixtures'\n"
        "PROTOCOL_PATH = STUDY_DIR / 'protocol.json'\n"
        "MANIFEST_PATH = STUDY_DIR / 'manifest.json'\n"
        "STATE_PATH = STUDY_DIR / 'state-observations.csv'\n"
        "STATE_REVISION_LOG = STUDY_DIR / 'state-observation-revisions.jsonl'\n"
        "OFFICIAL_CLOSES_PATH = STUDY_DIR / 'official-closes.json'\n"
        "CFG = cfg_mod.load_config()\n"
        "\n"
        "def available_archive_dates():\n"
        "    if not SUB_DIR.exists():\n"
        "        return []\n"
        "    out = []\n"
        "    for path in sorted(SUB_DIR.iterdir()):\n"
        "        m = re.match(r'^(\\d{4}-\\d{2}-\\d{2})\\.jsonl\\.zst$', path.name)\n"
        "        if m:\n"
        "            out.append(dt.date.fromisoformat(m.group(1)))\n"
        "    return out\n"
        "\n"
        "class Dataset:\n"
        "    def __init__(self, path):\n"
        "        self.path = Path(path)\n"
        "    def sessions(self):\n"
        "        data = json.loads((self.path / 'sessions.json').read_text())\n"
        "        class _Col:\n"
        "            def __init__(self, vals): self._vals = vals\n"
        "            def dropna(self): return self\n"
        "            def unique(self): return self._vals\n"
        "        class _Frame:\n"
        "            columns = ['date']\n"
        "            def __getitem__(self, key): return _Col([r['date'] for r in data])\n"
        "        return _Frame()\n"
        "\n"
        "def ensure_state_journal():\n"
        "    if not STATE_PATH.exists():\n"
        "        STATE_PATH.write_text(\n"
        "            'date,spot,straddle,sigma,official_close,z,source_sha256\\n'\n"
        "        )\n"
        "    return load_state_observations()\n"
        "\n"
        "def load_state_observations():\n"
        "    if not STATE_PATH.exists():\n"
        "        return []\n"
        "    with STATE_PATH.open(newline='') as fh:\n"
        "        return list(csv.DictReader(fh))\n"
        "\n"
        "def extract_minute_observation(dataset_path, d):\n"
        "    rows = json.loads((Path(dataset_path) / 'sessions.json').read_text())\n"
        "    for r in rows:\n"
        "        if r['date'] == d.isoformat():\n"
        "            return r\n"
        "    return None\n"
        "\n"
        "def append_state_observation(obs):\n"
        "    rows = ensure_state_journal()\n"
        "    by_date = {r['date']: r for r in rows}\n"
        "    if obs['date'] in by_date:\n"
        "        with STATE_REVISION_LOG.open('a') as fh:\n"
        "            fh.write(json.dumps({'date': obs['date']}) + '\\n')\n"
        "    by_date[obs['date']] = {k: str(v) for k, v in obs.items()}\n"
        "    keys = ['date', 'spot', 'straddle', 'sigma', 'official_close', 'z', 'source_sha256']\n"
        "    with STATE_PATH.open('w', newline='') as fh:\n"
        "        w = csv.DictWriter(fh, fieldnames=keys)\n"
        "        w.writeheader()\n"
        "        for k in sorted(by_date):\n"
        "            w.writerow({col: by_date[k].get(col, '') for col in keys})\n"
        "\n"
        "def main(argv=None):\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('cmd')\n"
        "    args, _ = p.parse_known_args(argv)\n"
        "    if args.cmd == 'verify':\n"
        "        print(json.dumps({\n"
        "            'butterfly_guy': butterfly_guy.__file__,\n"
        "            'config': cfg_mod.__file__,\n"
        "            'cfg': CFG,\n"
        "            'shim': SimpleNamespace.__name__,\n"
        "        }))\n"
        "        return 0\n"
        "    if args.cmd == 'run':\n"
        "        dates = available_archive_dates()\n"
        "        for d in dates:\n"
        "            out_dir = RESULTS_DIR / d.isoformat()\n"
        "            out_dir.mkdir(parents=True, exist_ok=True)\n"
        "            (out_dir / 'ev.json').write_text(json.dumps({\n"
        "                'date': d.isoformat(),\n"
        "                'eligible': True,\n"
        "                'in_cohort': True,\n"
        "                'outcome_status': 'closed_priced_trade',\n"
        "                'evaluated_utc': f'{d.isoformat()}T19:00:00+00:00',\n"
        "            }) + '\\n')\n"
        "        return 0\n"
        "    if args.cmd == 'report':\n"
        f"{report_block}"
        "    return 0\n"
    )


def _make_disposable_v3_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    include_study_runner: bool = False,
    include_deploy_runner: bool = True,
    fail_on_report: bool = False,
    archive_dates: tuple[str, ...] = ("2026-12-24",),
) -> dict[str, Path | str]:
    """Create a completely self-contained synthetic git repo + frozen v3 private inputs."""
    repo = tmp_path / "synthetic-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")

    pkg = repo / "src" / "butterfly_guy"
    (pkg / "core").mkdir(parents=True)
    (pkg / "research" / "data").mkdir(parents=True)
    (pkg / "__init__.py").write_text('MARKER = "FROZEN_SYNTHETIC"\n', encoding="utf-8")
    (pkg / "core" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core" / "config.py").write_text(
        'CONFIG_ORIGIN = "FROZEN_SYNTHETIC"\n'
        "def load_config(config_path=None, env_file='.env'):\n"
        "    import os\n"
        "    from pathlib import Path\n"
        "    dot = Path(env_file)\n"
        "    if dot.exists():\n"
        "        for line in dot.read_text().splitlines():\n"
        "            if '=' in line:\n"
        "                k, v = line.split('=', 1)\n"
        "                os.environ.setdefault(k.strip(), v.strip())\n"
        "    paper = os.getenv('EXECUTION__PAPER_TRADING', 'true').lower() != 'false'\n"
        "    allow_live = os.getenv('ALLOW_LIVE_TRADING', 'false').lower() == 'true'\n"
        "    return {'paper_trading': paper, 'allow_live_trading': allow_live}\n",
        encoding="utf-8",
    )
    (pkg / "research" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "research" / "dataset.py").write_text(
        "from dataclasses import dataclass\n"
        "@dataclass\n"
        "class SessionChain:\n"
        "    date: object = None\n"
        "    ts: object = None\n"
        "    strikes: object = None\n"
        "    spot: object = None\n"
        "    fields: object = None\n"
        "    underlying: str = 'SPX'\n"
        "    expiration: object = None\n"
        "    option_root: object = None\n"
        "    def column(self, strike):\n"
        "        return 0\n",
        encoding="utf-8",
    )
    (pkg / "research" / "data" / "market_events_v1.csv").write_text(
        "date,event\n2026-12-24,christmas_eve\n", encoding="utf-8"
    )
    (repo / "configs").mkdir()
    (repo / "configs" / "config.yaml").write_text(
        "execution:\n  paper_trading: true\n  allow_live_trading: false\n",
        encoding="utf-8",
    )
    prereg = repo / health.V3_PREREG_REL
    prereg.parent.mkdir(parents=True, exist_ok=True)
    prereg.write_text("# Synthetic prereg v3\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "synthetic frozen baseline")
    commit = _git(repo, "rev-parse", "HEAD")

    # Simulate later production drift on main.
    (pkg / "core" / "config.py").write_text(
        'CONFIG_ORIGIN = "MUTABLE_HEAD_DRIFT"\n', encoding="utf-8"
    )
    _git(repo, "add", "src/butterfly_guy/core/config.py")
    _git(repo, "commit", "-m", "mutable production drift")

    # Private study files.
    study = repo / health.V3_STUDY_REL
    study.mkdir(parents=True, exist_ok=True)
    (study / "results").mkdir(exist_ok=True)
    (study / "fixtures").mkdir(exist_ok=True)
    prospective = study / "prospective.py"
    prospective.write_text(
        _synthetic_prospective_source(fail_on_report=fail_on_report), encoding="utf-8"
    )
    protocol = study / "protocol.json"
    protocol.write_text(
        json.dumps(
            {
                "protocol_version": health.V3_PROTOCOL_VERSION,
                "cohort_start_date": "2026-12-24",
                "freeze_utc": "2026-12-23T19:16:19.600145+00:00",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Synthetic subminute archives.
    arch_dir = repo / "data" / "spx-subminute"
    arch_dir.mkdir(parents=True, exist_ok=True)
    for d in archive_dates:
        raw = f"archive-{d}\n".encode()
        (arch_dir / f"{d}.jsonl.zst").write_bytes(raw)
        (arch_dir / f"{d}.manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "spx_subminute_v1",
                    "session_key": d,
                    "compressed_sha256": hashlib.sha256(raw).hexdigest(),
                    "truncated_lines_skipped": 0,
                }
            ),
            encoding="utf-8",
        )

    source_hashes = {}
    for rel in (
        "configs/config.yaml",
        "src/butterfly_guy/__init__.py",
        "src/butterfly_guy/core/__init__.py",
        "src/butterfly_guy/core/config.py",
        "src/butterfly_guy/research/__init__.py",
        "src/butterfly_guy/research/dataset.py",
        "src/butterfly_guy/research/data/market_events_v1.csv",
    ):
        blob = subprocess.run(
            ["git", "-C", str(repo), "show", f"{commit}:{rel}"],
            capture_output=True,
            check=True,
        ).stdout
        source_hashes[rel] = hashlib.sha256(blob).hexdigest()
    source_hashes[f"{health.V3_STUDY_REL.as_posix()}/prospective.py"] = health.sha256_file(
        prospective
    )

    manifest = {
        "protocol_version": health.V3_PROTOCOL_VERSION,
        "protocol_sha256": health.sha256_file(protocol),
        "prereg_sha256": health.sha256_file(prereg),
        "config_sha256": source_hashes["configs/config.yaml"],
        "calendar_sha256": source_hashes["src/butterfly_guy/research/data/market_events_v1.csv"],
        "source_hashes": source_hashes,
    }
    manifest_path = study / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    runner_bytes = (DEPLOY_DIR / "frozen_runner.py").read_bytes()
    if include_study_runner:
        (study / "frozen_runner.py").write_bytes(runner_bytes)
    if include_deploy_runner:
        deploy_sub = repo / "deploy" / "spx-prospective"
        deploy_sub.mkdir(parents=True, exist_ok=True)
        (deploy_sub / "frozen_runner.py").write_bytes(runner_bytes)

    monkeypatch.setattr(health, "FROZEN_V3_COMMIT", commit)
    monkeypatch.setattr(health, "FROZEN_V3_MANIFEST_SHA256", health.sha256_file(manifest_path))
    monkeypatch.setattr(health, "FROZEN_V3_PROTOCOL_SHA256", health.sha256_file(protocol))
    monkeypatch.setattr(
        health, "FROZEN_RUNNER_SHA256", hashlib.sha256(runner_bytes).hexdigest()
    )
    return {"repo": repo, "study": study, "commit": commit}


def _make_disposable_fill_aware_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Path | str]:
    """Create a synthetic git repo with a frozen fill-aware tag and HEAD drift."""
    repo = tmp_path / "fa-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")

    pkg = repo / "src" / "butterfly_guy" / "research"
    (pkg / "fill_aware").mkdir(parents=True)
    (repo / "src" / "butterfly_guy" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import argparse, json, sys\n"
        "from pathlib import Path\n"
        "import butterfly_guy.research.fill_aware as fa\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('group')\n"
        "p.add_argument('sub')\n"
        "p.add_argument('--subminute-dir', required=True)\n"
        "p.add_argument('--date', required=True)\n"
        "p.add_argument('--profile-overrides', required=True)\n"
        "p.add_argument('--fill-policy', required=True)\n"
        "p.add_argument('--scenario-id', required=True)\n"
        "p.add_argument('--out', required=True)\n"
        "p.add_argument('--run-id', required=True)\n"
        "args = p.parse_args()\n"
        "target = Path(args.out) / args.run_id\n"
        "target.mkdir(parents=True, exist_ok=True)\n"
        "(target / 'result.json').write_text(json.dumps({\n"
        "    'date': args.date,\n"
        "    'fill_policy': args.fill_policy,\n"
        "    'engine_origin': fa.__file__,\n"
        "    'version': fa.ENGINE_TAG,\n"
        "}) + '\\n')\n"
        "(target / 'run_metadata.json').write_text(json.dumps({'run_id': args.run_id}) + '\\n')\n"
        "(target / 'event_ledger.jsonl').write_text('')\n"
        "print('simulated ok')\n",
        encoding="utf-8",
    )
    (pkg / "fill_aware" / "__init__.py").write_text(
        'ENGINE_TAG = "FROZEN_TAG_V1"\n', encoding="utf-8"
    )
    (repo / "configs").mkdir()
    (repo / "configs" / "config.yaml").write_text("fill_aware: frozen\n", encoding="utf-8")
    profile = repo / health.FILL_AWARE_PROFILE_REL
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text('{"entry_pricing": "mid_walk"}\n', encoding="utf-8")
    (repo / "docs/research/prereg/spx-fill-aware-v1.md").write_text("# prereg\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname="synthetic"\n', encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fill-aware frozen tag baseline")
    tag_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "prereg/spx-fill-aware-v1")

    # Drift HEAD fill_aware engine after tag.
    (pkg / "fill_aware" / "__init__.py").write_text(
        'ENGINE_TAG = "MUTABLE_HEAD_DRIFT"\n', encoding="utf-8"
    )
    _git(repo, "add", "src/butterfly_guy/research/fill_aware/__init__.py")
    _git(repo, "commit", "-m", "head drift")

    monkeypatch.setattr(health, "FILL_AWARE_COMMIT", tag_commit)
    monkeypatch.setattr(health, "FILL_AWARE_TAG", "prereg/spx-fill-aware-v1")
    monkeypatch.setattr(
        health, "FILL_AWARE_CONFIG_SHA256", health.sha256_file(repo / "configs/config.yaml")
    )
    monkeypatch.setattr(
        health, "FILL_AWARE_PROFILE_SHA256", health.sha256_file(profile)
    )
    return {"repo": repo, "tag_commit": tag_commit}


def _write_verified_archive(arch_dir: Path, date_str: str, *, corrupt: bool = False) -> None:
    arch_dir.mkdir(parents=True, exist_ok=True)
    payload = f"archive-{date_str}\n".encode()
    (arch_dir / f"{date_str}.jsonl.zst").write_bytes(payload)
    digest = "0" * 64 if corrupt else hashlib.sha256(payload).hexdigest()
    (arch_dir / f"{date_str}.manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "spx_subminute_v1",
                "session_key": date_str,
                "compressed_sha256": digest,
                "truncated_lines_skipped": 0,
                "finalized_at_utc": f"{date_str}T21:05:00+00:00",
            }
        ),
        encoding="utf-8",
    )


def _write_result(
    study: Path,
    date_str: str,
    *,
    eligible: bool = True,
    outcome_status: str = "closed_priced_trade",
    evaluated_utc: str | None = None,
    official_close: float | None = 7000.0,
    filename: str = "ev.json",
) -> Path:
    folder = study / "results" / date_str
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename
    path.write_text(
        json.dumps(
            {
                "date": date_str,
                "in_cohort": True,
                "eligible": eligible,
                "outcome_status": outcome_status,
                "evaluated_utc": evaluated_utc or f"{date_str}T21:10:00+00:00",
                "official_close": official_close,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# F-01 / F-02 / F-08 / F-11 / F-19: Safe materialization, tamper fail-closed,
# interruption handling, serialization, git cat-file validation, marker check
# ---------------------------------------------------------------------------


def test_f01_materialize_refuses_unrelated_unsafe_symlink_partial_and_preserves_prior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    study = fx["study"]
    assert isinstance(repo, Path) and isinstance(study, Path)

    # 1. Unrelated non-empty directory refused; sentinel preserved.
    unrelated = tmp_path / "unrelated-evidence"
    unrelated.mkdir()
    sentinel = unrelated / "precious.txt"
    sentinel.write_text("keep me\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="unowned|unrelated"):
        health.materialize_regime_checkout(repo, unrelated)
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"

    # 2. Empty pre-existing directory without marker refused.
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    with pytest.raises(RuntimeError, match="unowned|unrelated"):
        health.materialize_regime_checkout(repo, empty_dir)

    # 3. Symlink destination refused; target preserved.
    real_target = tmp_path / "real-target"
    real_target.mkdir()
    (real_target / "keep.txt").write_text("safe\n", encoding="utf-8")
    sym_dest = tmp_path / "symlink-dest"
    sym_dest.symlink_to(real_target, target_is_directory=True)
    with pytest.raises(RuntimeError, match="symlink"):
        health.materialize_regime_checkout(repo, sym_dest)
    assert (real_target / "keep.txt").read_text(encoding="utf-8") == "safe\n"

    # 4. Unsafe paths (repo itself, inside repo, root) refused.
    for unsafe in (Path("/"), repo, repo / "nested-dest"):
        with pytest.raises(RuntimeError, match="unsafe|overlapping"):
            health.materialize_regime_checkout(repo, unsafe)

    # 5. Partial/corrupted checkout (only configs/src) refused without deletion.
    partial = tmp_path / "partial-checkout"
    (partial / "src").mkdir(parents=True)
    (partial / "configs").mkdir(parents=True)
    (partial / "src" / "marker.txt").write_text("forensic evidence\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="unowned|partial|unrelated"):
        health.materialize_regime_checkout(repo, partial)
    assert (partial / "src" / "marker.txt").read_text(encoding="utf-8") == "forensic evidence\n"

    # 6. Fresh materialization succeeds, leaves zero mutable symlinks into canonical study,
    #    and preserves last good generation if a later allow_replace=True fails mid-build.
    dest = tmp_path / "frozen-dest"
    info = health.materialize_regime_checkout(repo, dest)
    assert info["reused"] is False
    assert info["verify"]["ok"] is True
    assert not (dest / health.V3_STUDY_REL / "results").exists()
    assert not (dest / health.V3_STUDY_REL / "status.json").exists()

    with mock.patch.object(health, "FROZEN_RUNNER_SHA256", "0" * 64):
        with pytest.raises(RuntimeError):
            health.materialize_regime_checkout(repo, dest, allow_replace=True)
    assert health.verify_regime_frozen_checkout(dest, canonical_study=study)["ok"]

    # 7. Interrupted fresh materialization leaves no half-built dest or lingering stage dir.
    fresh_interrupted = tmp_path / "interrupted-dest"
    with mock.patch.object(
        health, "_extract_git_paths", side_effect=KeyboardInterrupt("simulated ctrl-c")
    ):
        with pytest.raises(KeyboardInterrupt):
            health.materialize_regime_checkout(repo, fresh_interrupted)
    assert not fresh_interrupted.exists()
    assert not list(tmp_path.glob(".interrupted-dest.stage-*"))


def test_f02_verify_frozen_reuses_marker_checkout_and_fails_closed_on_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    study = fx["study"]
    assert isinstance(repo, Path) and isinstance(study, Path)
    dest = tmp_path / "frozen-dest"

    calls = 0
    real_mat = health.materialize_regime_checkout

    def spy_mat(r: Path, d: Path, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_mat(r, d, *args, **kwargs)

    monkeypatch.setattr(ingest, "REPO", repo)
    monkeypatch.setattr(ingest, "STUDY", study)
    monkeypatch.setattr(ingest, "FROZEN_CHECKOUT", dest)
    monkeypatch.setattr(ingest, "FROZEN_STUDY", dest / health.V3_STUDY_REL)
    monkeypatch.setattr(health, "materialize_regime_checkout", spy_mat)

    assert ingest.verify_frozen() == []
    assert ingest.verify_frozen() == []
    assert calls == 1

    # Direct reuse via materialize_regime_checkout also reuses without rebuilding.
    reused = real_mat(repo, dest)
    assert reused["reused"] is True

    # Tamper frozen source: verify_frozen and materialize_regime_checkout fail closed.
    tampered = dest / "src" / "butterfly_guy" / "core" / "config.py"
    tampered.write_text("# TAMPERED EVIDENCE\n", encoding="utf-8")
    errors = ingest.verify_frozen()
    assert errors and "source_sha256:src/butterfly_guy/core/config.py" in errors[0]
    assert "# TAMPERED EVIDENCE" in tampered.read_text(encoding="utf-8")
    assert calls == 1
    with pytest.raises(RuntimeError, match="refusing overwrite"):
        real_mat(repo, dest)
    assert "# TAMPERED EVIDENCE" in tampered.read_text(encoding="utf-8")


def test_f19_bogus_marker_manifest_sha256_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    study = fx["study"]
    assert isinstance(repo, Path) and isinstance(study, Path)
    dest = tmp_path / "frozen-marker"
    health.materialize_regime_checkout(repo, dest)

    marker_path = dest / health.FROZEN_SOURCE_MARKER
    marker = health.read_json(marker_path)
    marker["manifest_sha256"] = "deadbeef"
    marker_path.write_text(json.dumps(marker), encoding="utf-8")

    assert health._git_head(dest) is None
    verify = health.verify_regime_frozen_checkout(dest, canonical_study=study)
    assert verify["ok"] is False
    assert "marker_manifest_sha256" in verify["mismatches"]
    with pytest.raises(RuntimeError, match="marker_manifest_sha256"):
        health.materialize_regime_checkout(repo, dest)


def test_f11_extract_git_paths_fails_on_missing_blob_or_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    commit = fx["commit"]
    assert isinstance(repo, Path) and isinstance(commit, str)

    class _BadCatFile:
        def __init__(self, header: bytes, rc: int) -> None:
            import io

            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(header)
            self.stderr = io.BytesIO(b"fatal: bad object\n")
            self._rc = rc

        def wait(self) -> int:
            return self._rc

        def kill(self) -> None:
            pass

    real_popen = subprocess.Popen

    def make_popen(header: bytes, rc: int):
        def _fake_popen(cmd, *args, **kwargs):
            if "cat-file" in cmd:
                return _BadCatFile(header, rc)
            return real_popen(cmd, *args, **kwargs)

        return _fake_popen

    # Missing blob header must raise RuntimeError.
    with mock.patch.object(
        subprocess, "Popen", side_effect=make_popen(b"000000 missing\n", 0)
    ):
        with pytest.raises(RuntimeError, match="missing blob"):
            health._extract_git_paths(repo, commit, ["configs"], tmp_path / "out1")

    # Nonzero git cat-file exit status must raise RuntimeError.
    cfg_bytes = (repo / "configs/config.yaml").read_bytes()
    good_stream = f"abc123 blob {len(cfg_bytes)}\n".encode() + cfg_bytes + b"\n"
    with mock.patch.object(
        subprocess, "Popen", side_effect=make_popen(good_stream, 128)
    ):
        with pytest.raises(RuntimeError, match="git cat-file --batch failed"):
            health._extract_git_paths(repo, commit, ["configs/config.yaml"], tmp_path / "out2")


def test_f08_concurrent_materialization_serializes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    study = fx["study"]
    assert isinstance(repo, Path) and isinstance(study, Path)
    dest = tmp_path / "concurrent-frozen"

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(health.materialize_regime_checkout, repo, dest) for _ in range(4)]
        outcomes = [f.result() for f in futs]

    assert all(o["verify"]["ok"] for o in outcomes)
    assert sum(1 for o in outcomes if not o["reused"]) == 1
    assert sum(1 for o in outcomes if o["reused"]) == 3
    assert health.verify_regime_frozen_checkout(dest, canonical_study=study)["ok"]


# ---------------------------------------------------------------------------
# F-03 / F-07 / F-09 / F-10 / F-12 / F-20: Clean checkout, import origin,
# env/dotenv isolation, shim check, frozen ingest-minute, fill-aware wrapper
# ---------------------------------------------------------------------------


def test_f03_f07_f10_clean_checkout_import_origin_conflicting_env_and_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Versioned runner exists in deploy/spx-prospective/ and NOT needed in ignored study dir.
    assert (DEPLOY_DIR / "frozen_runner.py").exists()
    fx = _make_disposable_v3_repo(
        tmp_path, monkeypatch, include_study_runner=False, include_deploy_runner=True
    )
    repo = fx["repo"]
    assert isinstance(repo, Path)
    dest = tmp_path / "frozen-clean"
    info = health.materialize_regime_checkout(repo, dest)
    assert info["verify"]["ok"] is True

    # Build a competing fake butterfly_guy package to inject via conflicting PYTHONPATH.
    evil_src = tmp_path / "evil_src"
    (evil_src / "butterfly_guy").mkdir(parents=True)
    (evil_src / "butterfly_guy" / "__init__.py").write_text('EVIL = True\n', encoding="utf-8")

    # Also drop a hostile .env in caller's CWD to confirm frozen_runner ignores caller CWD .env.
    caller_cwd = tmp_path / "caller-cwd"
    caller_cwd.mkdir()
    (caller_cwd / ".env").write_text(
        "EXECUTION__PAPER_TRADING=false\nALLOW_LIVE_TRADING=true\n", encoding="utf-8"
    )

    runner = dest / health.V3_STUDY_REL / "frozen_runner.py"
    hostile_env = os.environ.copy()
    hostile_env.update(
        {
            "PYTHONPATH": str(evil_src),
            "EXECUTION__PAPER_TRADING": "false",
            "ALLOW_LIVE_TRADING": "true",
            "STRATEGY__RR_MIN": "99.0",
            "DATABASE__PORT": "15432",
        }
    )
    proc = subprocess.run(
        [sys.executable, str(runner), "self-check"],
        cwd=str(caller_cwd),
        env=hostile_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    frozen_src = (dest / "src").resolve()
    assert payload["ok"] is True
    assert Path(payload["origins"]["butterfly_guy"]).resolve().is_relative_to(frozen_src)
    assert Path(payload["origins"]["butterfly_guy.core.config"]).resolve().is_relative_to(
        frozen_src
    )
    assert payload["effective_config"]["paper_trading"] is True
    assert payload["effective_config"]["allow_live_trading"] is False
    assert payload["shim_class"] == "SessionChain"
    assert payload["shim_fields"] == [
        "date",
        "ts",
        "strikes",
        "spot",
        "fields",
        "underlying",
        "expiration",
        "option_root",
    ]
    assert "EXECUTION__PAPER_TRADING" in payload["sanitized_env_keys"]
    assert "ALLOW_LIVE_TRADING" in payload["sanitized_env_keys"]

    # Missing required private input fails closed cleanly without touching destination.
    (repo / health.V3_STUDY_REL / "prospective.py").unlink()
    missing_dest = tmp_path / "missing-dep-dest"
    with pytest.raises(RuntimeError, match="prospective.py"):
        health.materialize_regime_checkout(repo, missing_dest)
    assert not missing_dest.exists()

    # Placing a .env inside the frozen checkout itself must fail closed.
    (dest / ".env").write_text("ALLOW_LIVE_TRADING=true\n", encoding="utf-8")
    proc_dotenv = subprocess.run(
        [sys.executable, str(runner), "self-check"],
        cwd=str(dest),
        env=hostile_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc_dotenv.returncode != 0
    assert ".env" in proc_dotenv.stderr
    verify_dotenv = health.verify_regime_frozen_checkout(dest)
    assert verify_dotenv["ok"] is False
    assert "unexpected_dotenv_in_frozen_checkout" in verify_dotenv["mismatches"]


def test_f09_f20_ingest_minute_runs_via_frozen_subprocess_and_logs_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    study = fx["study"]
    assert isinstance(repo, Path) and isinstance(study, Path)
    dest = tmp_path / "frozen-ingest"
    health.materialize_regime_checkout(repo, dest)

    dataset_dir = tmp_path / "minute-ds"
    dataset_dir.mkdir()
    (dataset_dir / "sessions.json").write_text(
        json.dumps(
            [
                {
                    "date": "2026-12-23",
                    "spot": 7000.0,
                    "straddle": 20.0,
                    "sigma": 25.0,
                    "official_close": 7010.0,
                    "z": 0.4,
                    "source_sha256": "sha_v1",
                }
            ]
        ),
        encoding="utf-8",
    )

    work_dir = tmp_path / "private-stage"
    work_dir.mkdir()
    log_path = study / "daily-ingestion.jsonl"
    monkeypatch.setattr(ingest, "REPO", repo)
    monkeypatch.setattr(ingest, "STUDY", study)
    monkeypatch.setattr(ingest, "FROZEN_CHECKOUT", dest)
    monkeypatch.setattr(ingest, "FROZEN_STUDY", dest / health.V3_STUDY_REL)
    monkeypatch.setattr(ingest, "DATASET_PATH", dataset_dir)
    monkeypatch.setattr(ingest, "INGESTION_LOG", log_path)

    # First ingest adds row into work_dir (never mutating canonical STUDY).
    added, errors = ingest.ingest_minute_observations(dt.date(2026, 12, 24), work_dir=work_dir)
    assert errors == []
    assert added == 1
    assert (work_dir / "state-observations.csv").exists()
    assert not (study / "state-observations.csv").exists()

    # Second ingest with identical numeric values but changed source_sha256 (F-20):
    # no false revision created, provenance note logged to daily-ingestion.jsonl.
    (dataset_dir / "sessions.json").write_text(
        json.dumps(
            [
                {
                    "date": "2026-12-23",
                    "spot": 7000.0,
                    "straddle": 20.0,
                    "sigma": 25.0,
                    "official_close": 7010.0,
                    "z": 0.4,
                    "source_sha256": "sha_v2",
                }
            ]
        ),
        encoding="utf-8",
    )
    added2, errors2 = ingest.ingest_minute_observations(dt.date(2026, 12, 24), work_dir=work_dir)
    assert errors2 == []
    assert added2 == 0
    assert not (work_dir / "state-observation-revisions.jsonl").exists()
    log_entries = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
    assert any(
        e.get("event") == "state_observation_provenance_unchanged_numeric"
        and e["notes"][0]["new_source_sha256"] == "sha_v2"
        for e in log_entries
    )


def test_f12_fill_aware_wrapper_verifies_tag_isolates_imports_and_records_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_fill_aware_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    tag_commit = fx["tag_commit"]
    assert isinstance(repo, Path) and isinstance(tag_commit, str)

    bundle = tmp_path / "fa-bundle"
    out_dir = tmp_path / "fa-out"
    sub_dir = tmp_path / "subminute"
    sub_dir.mkdir()

    # Run even with conflicting PYTHONPATH pointing to mutable HEAD repo.
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))
    res = fa_runner.run_frozen_fill_aware(
        repo=repo,
        bundle_dir=bundle,
        date="2026-12-22",
        fill_policy="touch_only",
        subminute_dir=sub_dir,
        out_dir=out_dir,
    )
    assert res["ok"] is True
    sim_result = health.read_json(out_dir / "2026-12-22_touch_only" / "result.json")
    assert sim_result["version"] == "FROZEN_TAG_V1"
    assert Path(sim_result["engine_origin"]).resolve().is_relative_to((bundle / "src").resolve())

    prov = health.read_json(out_dir / "2026-12-22_touch_only" / "provenance.json")
    assert prov["git_commit"] == tag_commit
    assert prov["git_tag"] == "prereg/spx-fill-aware-v1"
    assert prov["config_sha256"] == health.FILL_AWARE_CONFIG_SHA256
    assert prov["profile_sha256"] == health.FILL_AWARE_PROFILE_SHA256
    assert len(prov["engine_sha256"]) == 64

    # Tampering bundle must fail closed before execution.
    (bundle / "src/butterfly_guy/research/fill_aware/__init__.py").write_text(
        'ENGINE_TAG = "TAMPERED"\n', encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="source_sha256"):
        fa_runner.run_frozen_fill_aware(
            repo=repo,
            bundle_dir=bundle,
            date="2026-12-22",
            fill_policy="touch_only",
            subminute_dir=sub_dir,
            out_dir=out_dir,
        )


# ---------------------------------------------------------------------------
# F-06 / F-13 / F-14: Staged generation publication, single consistent switch,
# demonstrable rollback, no symlink writes, failure between run and report,
# --end-date cutoff, concurrent ingest_daily invocations
# ---------------------------------------------------------------------------


def test_f06_f13_f14_staged_publication_rollback_no_symlink_writes_and_run_report_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(
        tmp_path, monkeypatch, archive_dates=("2026-12-24", "2026-12-28")
    )
    repo = fx["repo"]
    study = fx["study"]
    assert isinstance(repo, Path) and isinstance(study, Path)
    dest = tmp_path / "frozen-pub"

    # Seed initial legacy study files (Gen 0).
    (study / "status.json").write_text('{"gen": 0, "evaluated_dates": []}\n', encoding="utf-8")
    (study / "report.md").write_text("# Report gen 0\n", encoding="utf-8")
    (study / "session-journal.jsonl").write_text("", encoding="utf-8")

    monkeypatch.setattr(ingest, "REPO", repo)
    monkeypatch.setattr(ingest, "STUDY", study)
    monkeypatch.setattr(ingest, "FROZEN_CHECKOUT", dest)
    monkeypatch.setattr(ingest, "FROZEN_STUDY", dest / health.V3_STUDY_REL)
    monkeypatch.setattr(ingest, "DATASET_PATH", tmp_path / "unused-ds")
    monkeypatch.setattr(ingest, "INGESTION_LOG", study / "daily-ingestion.jsonl")

    # 1. Run with --end-date 2026-12-24 (F-13): must evaluate ONLY 2026-12-24, NOT 2026-12-28.
    rc1, errs1 = ingest.run_evaluator(dt.date(2026, 12, 24))
    assert rc1 == 0 and errs1 == []
    gen1_id = ingest._current_generation_id(study)
    assert gen1_id is not None
    # Real consumer paths all see Gen 1 consistently.
    assert health.read_json(study / "status.json")["evaluated_dates"] == ["2026-12-24"]
    assert "2026-12-24" in (study / "report.md").read_text(encoding="utf-8")
    assert "2026-12-28" not in (study / "report.md").read_text(encoding="utf-8")
    assert (study / "results" / "2026-12-24" / "ev.json").exists()
    assert not (study / "results" / "2026-12-28").exists()
    assert '"2026-12-24"' in (study / "session-journal.jsonl").read_text(encoding="utf-8")

    # 2. Run with --end-date 2026-12-28 publishes Gen 2 atomically.
    rc2, errs2 = ingest.run_evaluator(dt.date(2026, 12, 28))
    assert rc2 == 0 and errs2 == []
    gen2_id = ingest._current_generation_id(study)
    assert gen2_id != gen1_id
    assert health.read_json(study / "status.json")["evaluated_dates"] == [
        "2026-12-24",
        "2026-12-28",
    ]
    assert (study / "results" / "2026-12-28" / "ev.json").exists()

    # 3. Demonstrable single-switch rollback back to Gen 1 reverts ALL consumer paths!
    rolled = ingest.rollback_generation(study)
    assert rolled["generation_id"] == gen1_id
    assert ingest._current_generation_id(study) == gen1_id
    assert health.read_json(study / "status.json")["evaluated_dates"] == ["2026-12-24"]
    assert "2026-12-28" not in (study / "report.md").read_text(encoding="utf-8")
    assert not (study / "results" / "2026-12-28").exists()

    # 4. Simulate failure BETWEEN `run` and `report`: `run` writes 2026-12-28 into staging,
    #    then `report` fails -> canonical STUDY remains 100% untouched at Gen 1!
    real_run_frozen = ingest._run_frozen

    def fail_report_step(args: list[str], **kwargs):
        if args and args[0] == "report":
            return subprocess.CompletedProcess(
                args=args, returncode=2, stdout="", stderr="simulated report crash"
            )
        return real_run_frozen(args, **kwargs)

    with mock.patch.object(ingest, "_run_frozen", side_effect=fail_report_step):
        rc_fail, errs_fail = ingest.run_evaluator(dt.date(2026, 12, 28))
    assert rc_fail == 2
    assert any("report" in e for e in errs_fail)
    assert ingest._current_generation_id(study) == gen1_id
    assert health.read_json(study / "status.json")["evaluated_dates"] == ["2026-12-24"]
    assert not (study / "results" / "2026-12-28").exists()
    assert not list((study / ".generations").glob(".staging-*"))

    # 5. Prevent writes through symlinks into canonical results: frozen_runner must refuse
    #    any work-dir containing a symlink.
    bad_work = tmp_path / "symlinked-work"
    bad_work.mkdir()
    (bad_work / "results").symlink_to(study / "results", target_is_directory=True)
    proc_sym = subprocess.run(
        [
            sys.executable,
            str(dest / health.V3_STUDY_REL / "frozen_runner.py"),
            "--work-dir",
            str(bad_work),
            "run",
        ],
        cwd=str(dest),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc_sym.returncode != 0
    assert "symlink" in proc_sym.stderr.lower()

    # 6. Rollback fails closed if a file in the target generation was tampered.
    tamper_target = study / ".generations" / gen2_id / "report.md"
    tamper_target.write_text("# TAMPERED GEN 2\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="hash mismatch"):
        ingest.rollback_generation(study, target_gen_id=gen2_id)
    assert ingest._current_generation_id(study) == gen1_id


def test_f08_concurrent_ingest_daily_lock_contention_and_serialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _make_disposable_v3_repo(tmp_path, monkeypatch)
    repo = fx["repo"]
    study = fx["study"]
    assert isinstance(repo, Path) and isinstance(study, Path)
    dest = tmp_path / "frozen-lock"

    monkeypatch.setattr(ingest, "REPO", repo)
    monkeypatch.setattr(ingest, "STUDY", study)
    monkeypatch.setattr(ingest, "FROZEN_CHECKOUT", dest)
    monkeypatch.setattr(ingest, "FROZEN_STUDY", dest / health.V3_STUDY_REL)
    monkeypatch.setattr(ingest, "DATASET_PATH", tmp_path / "unused-ds")
    monkeypatch.setattr(ingest, "INGESTION_LOG", study / "daily-ingestion.jsonl")

    # 1. --no-wait-lock fails cleanly with lock_contention when lock is held.
    lock_path = study / ".ingest.lock"
    with health.file_lock(lock_path, blocking=True):
        rc = ingest.main(
            [
                "--end-date",
                "2026-12-24",
                "--no-sync-archives",
                "--no-export",
                "--no-health",
                "--no-wait-lock",
            ]
        )
    assert rc == 1
    events = [
        json.loads(line)
        for line in (study / "daily-ingestion.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert "lock_contention" in events[-1]["failure_categories"]

    # 2. Blocking lock serializes two overlapping writers cleanly without corruption.
    order: list[str] = []
    started_first = threading.Event()

    def worker_one() -> None:
        with health.file_lock(lock_path, blocking=True):
            order.append("w1-enter")
            started_first.set()
            time.sleep(0.15)
            order.append("w1-exit")

    def worker_two() -> None:
        started_first.wait(timeout=5.0)
        with health.file_lock(lock_path, blocking=True):
            order.append("w2-enter")
            order.append("w2-exit")

    t1 = threading.Thread(target=worker_one)
    t2 = threading.Thread(target=worker_two)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert order == ["w1-enter", "w1-exit", "w2-enter", "w2-exit"]


# ---------------------------------------------------------------------------
# F-04 / F-05 / F-15 / F-16 / F-22: Independent 6-dimension accounting,
# holidays, half days, EDT/EST, missing/late closes, stale reports,
# corrupt JSONs, categorize_errors, SSH key config
# ---------------------------------------------------------------------------


def test_f04_f05_independent_session_accounting_and_fresh_timestamp_not_healthy(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "acct-repo"
    study = repo / health.V3_STUDY_REL
    study.mkdir(parents=True)
    # Cohort 2026-12-21..2026-12-28 -> Dec 21, 22, 23, 24, 28 (Dec 25 holiday, 26-27 wknd)
    (study / "protocol.json").write_text(
        json.dumps({"cohort_start_date": "2026-12-21"}), encoding="utf-8"
    )
    now_ref = dt.datetime(2026, 12, 28, 22, 30, tzinfo=dt.UTC)  # 17:30 ET (90m after Dec 28 close)
    # Report has a BRAND-NEW generation timestamp (now_ref), yet sessions are missing/unresolved!
    (study / "status.json").write_text(
        json.dumps({"checked_utc": now_ref.isoformat(), "eligible_sessions": 1}),
        encoding="utf-8",
    )
    (study / "official-closes.json").write_text(
        json.dumps({"2026-12-21": 7000.0, "2026-12-22": 7010.0}), encoding="utf-8"
    )
    arch_dir = repo / "data" / "spx-subminute"
    # Dec 21: received + verified + evaluated + resolved + official close
    _write_verified_archive(arch_dir, "2026-12-21")
    _write_result(study, "2026-12-21", outcome_status="closed_priced_trade", official_close=7000.0)
    # Dec 22: received + verified + evaluated + UNRESOLVED
    _write_verified_archive(arch_dir, "2026-12-22")
    _write_result(study, "2026-12-22", outcome_status="unresolved_exit", official_close=7010.0)
    # Dec 23: received + verified + NOT evaluated
    _write_verified_archive(arch_dir, "2026-12-23")
    # Dec 24: received + CORRUPT archive (not verified, not evaluated)
    _write_verified_archive(arch_dir, "2026-12-24", corrupt=True)
    # Dec 28: absent archive (not received, not verified, not evaluated, overdue)

    rh = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=now_ref,
        verify={
            "ok": True,
            "head": health.FROZEN_V3_COMMIT,
            "expected_head": health.FROZEN_V3_COMMIT,
            "mismatches": [],
        },
    )
    # Holiday 2026-12-25 and weekend 2026-12-26..27 are excluded from expected!
    assert rh["expected_sessions"] == [
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
        "2026-12-28",
    ]
    assert rh["received_archive_sessions"] == [
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
    ]
    assert rh["verified_archive_sessions"] == ["2026-12-21", "2026-12-22", "2026-12-23"]
    assert rh["evaluated_session_dates"] == ["2026-12-21", "2026-12-22"]
    assert rh["unevaluated_verified_sessions"] == ["2026-12-23"]
    assert rh["missing_eligible_sessions"] == ["2026-12-23", "2026-12-24", "2026-12-28"]
    assert rh["unresolved_session_dates"] == ["2026-12-22"]
    assert rh["overdue_session_dates"] == ["2026-12-23", "2026-12-24", "2026-12-28"]
    # Fresh generation timestamp alone CANNOT make missing sessions healthy or report_fresh!
    assert rh["report_timestamp_fresh"] is True
    assert rh["report_fresh"] is False
    assert rh["pipeline_healthy"] is False

    prom = health.prometheus_metrics({"regime_v3": rh, "fill_aware_v1": {}})
    assert 'butterfly_spx_research_missing_eligible_sessions_total{study="regime_v3"} 3' in prom
    assert 'butterfly_spx_research_overdue_sessions_total{study="regime_v3"} 3' in prom
    assert 'butterfly_spx_research_report_fresh{study="regime_v3"} 0' in prom
    assert 'butterfly_spx_research_pipeline_healthy{study="regime_v3"} 0' in prom


def test_f05_f15_holidays_half_days_edt_late_close_stale_report_and_corrupt_json(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "cal-repo"
    study = repo / health.V3_STUDY_REL
    study.mkdir(parents=True)
    ok_verify = {
        "ok": True,
        "head": health.FROZEN_V3_COMMIT,
        "expected_head": health.FROZEN_V3_COMMIT,
        "mismatches": [],
    }

    # 1. Half day 2026-12-24 closes at 13:00 ET (18:00 UTC).
    (study / "protocol.json").write_text(
        json.dumps({"cohort_start_date": "2026-12-24"}), encoding="utf-8"
    )
    (study / "status.json").write_text(
        json.dumps({"checked_utc": "2026-12-24T17:00:00+00:00"}), encoding="utf-8"
    )
    # At 17:30 UTC (12:30 ET, before 13:00 ET early close): Dec 24 not yet completed/expected.
    rh_before_close = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 24, 17, 30, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert rh_before_close["expected_sessions"] == []
    assert rh_before_close["overdue_session_dates"] == []

    # At 18:30 UTC (13:30 ET, 30m after early close, within 60m grace): expected, not yet overdue.
    rh_in_grace = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 24, 18, 30, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert rh_in_grace["expected_sessions"] == ["2026-12-24"]
    assert rh_in_grace["overdue_session_dates"] == []

    # At 19:30 UTC (14:30 ET, 90m after early close): overdue!
    rh_past_grace = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 24, 19, 30, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert rh_past_grace["overdue_session_dates"] == ["2026-12-24"]

    # On Christmas 2026-12-25 (market holiday): only 2026-12-24 is expected, never Dec 25!
    rh_holiday = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 25, 22, 0, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert rh_holiday["expected_sessions"] == ["2026-12-24"]

    # 2. Missing official close -> late official close arrives after initial evaluation.
    _write_verified_archive(repo / "data/spx-subminute", "2026-12-24")
    _write_result(
        study,
        "2026-12-24",
        evaluated_utc="2026-12-24T19:00:00+00:00",
        official_close=None,
    )
    (study / "status.json").write_text(
        json.dumps({"checked_utc": "2026-12-25T20:00:00+00:00", "eligible_sessions": 1}),
        encoding="utf-8",
    )
    rh_missing_close = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 25, 20, 0, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert rh_missing_close["missing_official_closes"] == ["2026-12-24"]
    assert rh_missing_close["overdue_official_closes"] == ["2026-12-24"]
    assert rh_missing_close["settlement_evidence_ok"] is False
    assert rh_missing_close["pipeline_healthy"] is False

    # Late official close lands in official-closes.json while result still has official_close=None:
    (study / "official-closes.json").write_text(
        json.dumps({"2026-12-24": {"official_close": 7450.5, "source": "late_bar"}}),
        encoding="utf-8",
    )
    rh_late_close = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 25, 20, 0, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert rh_late_close["missing_official_closes"] == []
    assert rh_late_close["late_official_close_pending_reeval"] == ["2026-12-24"]
    assert rh_late_close["overdue_session_dates"] == ["2026-12-24"]
    assert rh_late_close["report_fresh"] is False

    # 3. Stale report detection (>72h old AND older than expected close).
    (study / "status.json").write_text(
        json.dumps({"checked_utc": "2026-12-23T21:00:00+00:00", "eligible_sessions": 1}),
        encoding="utf-8",
    )
    _write_result(
        study,
        "2026-12-24",
        evaluated_utc="2026-12-24T19:00:00+00:00",
        official_close=7450.5,
    )
    rh_stale = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 25, 20, 0, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert rh_stale["report_fresh"] is False
    assert rh_stale["report_timestamp_fresh"] is False

    # 4. Corrupt result JSON is surfaced (never silently dropped) and marks pipeline unhealthy.
    (study / "status.json").write_text(
        json.dumps({"checked_utc": "2026-12-25T20:00:00+00:00", "eligible_sessions": 1}),
        encoding="utf-8",
    )
    (study / "results" / "2026-12-24" / "corrupt.json").write_text("{bad json", encoding="utf-8")
    rh_corrupt = health.build_regime_health(
        repo,
        frozen_checkout=repo,
        now_utc_dt=dt.datetime(2026, 12, 25, 20, 0, tzinfo=dt.UTC),
        verify=ok_verify,
    )
    assert "2026-12-24/corrupt.json" in rh_corrupt["corrupt_result_files"]
    assert rh_corrupt["report_fresh"] is False
    assert rh_corrupt["pipeline_healthy"] is False

    # 5. EDT summer DST timezone boundary (2026-07-06 closes 16:00 EDT = 20:00 UTC, NOT 21:00 UTC).
    assert health.session_close_utc(dt.date(2026, 7, 6)) == dt.datetime(
        2026, 7, 6, 20, 0, tzinfo=dt.UTC
    )
    assert health.latest_completed_trading_date(
        dt.datetime(2026, 7, 6, 20, 15, tzinfo=dt.UTC)
    ) == dt.date(2026, 7, 6)
    # ISO timestamp comparison with differing offsets (Z vs -05:00) parses accurately.
    iso_dir = tmp_path / "iso-results"
    (iso_dir / "2026-12-24").mkdir(parents=True)
    (iso_dir / "2026-12-24" / "a.json").write_text(
        json.dumps(
            {
                "date": "2026-12-24",
                "evaluated_utc": "2026-12-24T19:00:00+00:00",
                "tag": "earlier",
            }
        ),
        encoding="utf-8",
    )
    (iso_dir / "2026-12-24" / "b.json").write_text(
        json.dumps(
            {
                "date": "2026-12-24",
                "evaluated_utc": "2026-12-24T15:00:00-05:00",
                "tag": "later_utc_20",
            }
        ),
        encoding="utf-8",
    )
    loaded, corrupt = health._load_results_with_errors(iso_dir)
    assert corrupt == []
    assert loaded["2026-12-24"]["tag"] == "later_utc_20"


def test_f16_categorize_errors_materialization_and_multi_cause() -> None:
    assert health.categorize_errors(["frozen checkout materialization failed: boom"]) == [
        "frozen_integrity"
    ]
    assert health.categorize_errors(["rsync failed (255): Permission denied"]) == [
        "auth_failure",
        "remote_transfer",
    ]
    assert health.categorize_errors(["could not acquire lock (already running): x"]) == [
        "lock_contention"
    ]


def test_f22_ssh_key_env_override_and_missing_key_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = tmp_path / "ingest.jsonl"
    monkeypatch.setattr(ingest, "INGESTION_LOG", log_path)

    # 1. Explicit env override pointing to existing key uses it without warning.
    custom_key = tmp_path / "custom_id_ed25519"
    custom_key.write_text("dummy\n", encoding="utf-8")
    monkeypatch.setenv("SPX_INGEST_SSH_KEY", str(custom_key))
    cmd = ingest._ssh_command()
    assert "-i" in cmd and str(custom_key) in cmd
    assert capsys.readouterr().err == ""

    # 2. Missing key emits explicit warning on stderr + event log.
    missing_key = tmp_path / "does_not_exist_key"
    monkeypatch.setenv("SPX_INGEST_SSH_KEY", str(missing_key))
    cmd2 = ingest._ssh_command()
    assert "-i" not in cmd2
    assert "WARNING" in capsys.readouterr().err
    events = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
    assert events[-1]["event"] == "ssh_key_missing_warning"


@pytest.mark.parametrize("interrupt_at", ["current", "report.md", "results", "fixtures"])
@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_retry_interrupted_bootstrap(tmp_path, monkeypatch, interrupt_at, failure):
    study = tmp_path / "study"
    study.mkdir()
    for folder in ingest.PUBLISHED_DIRS:
        (study / folder).mkdir()
        (study / folder / "original").write_text("keep")
    (study / "report.md").write_text("first")
    switch = ingest._atomic_symlink_switch

    def interrupted(link, target):
        if link.name == interrupt_at:
            raise failure("interrupt migration")
        switch(link, target)

    with monkeypatch.context() as patch:
        patch.setattr(ingest, "_atomic_symlink_switch", interrupted)
        with pytest.raises(failure, match="interrupt migration"):
            ingest._bootstrap_generation_layout(study, artifacts=("report.md",))

    stage, gen = ingest.stage_generation(study)
    (stage / "report.md").write_text("second")
    for folder in ingest.PUBLISHED_DIRS:
        assert (stage / folder / "original").read_text() == "keep"
        (stage / folder / "new").write_text("second")
    ingest.publish_generation(study, stage, gen)
    for name in ("report.md", *ingest.PUBLISHED_DIRS):
        assert (study / name).samefile(study / "current" / name)
    assert (study / "report.md").read_text() == "second"
    for folder in ingest.PUBLISHED_DIRS:
        assert (study / folder / "new").read_text() == "second"
    ingest.rollback_generation(study)
    assert (study / "report.md").read_text() == "first"
    for folder in ingest.PUBLISHED_DIRS:
        assert (study / folder / "original").read_text() == "keep"
        assert not (study / folder / "new").exists()


def test_publication_refuses_changed_legacy_directory(tmp_path):
    study = tmp_path / "study"
    (study / "results").mkdir(parents=True)
    ingest._bootstrap_generation_layout(study, artifacts=())
    previous = ingest._current_generation_id(study)
    (study / "results").unlink()
    (study / "results").mkdir()
    (study / "results" / "unexpected").write_text("preserve")
    with pytest.raises(RuntimeError, match="results"):
        stage, gen = ingest.stage_generation(study)
        ingest.publish_generation(study, stage, gen)
    assert ingest._current_generation_id(study) == previous
    assert (study / "results" / "unexpected").read_text() == "preserve"


@pytest.mark.parametrize("tamper", ["root", "current", "manifest", "new_file", "consumer"])
def test_generation_retry_refuses_tampered_layout(tmp_path, tamper):
    study = tmp_path / "study"
    study.mkdir()
    (study / "report.md").write_text("old")
    stage, gen = ingest.stage_generation(study)
    ingest.publish_generation(study, stage, gen)
    active = study / "current"
    original = active.resolve()
    if tamper == "root":
        root = study / ".generations"
        root.rename(tmp_path / "other")
        root.symlink_to(tmp_path / "other")
    elif tamper == "current":
        active.unlink()
        active.symlink_to(original)
    elif tamper == "manifest":
        (active / "GENERATION.json").write_text("{}")
    elif tamper == "new_file":
        (active / "results" / "unexpected").write_text("keep")
    else:
        (study / "report.md").unlink()
        (study / "report.md").symlink_to(tmp_path / "outside")
    with pytest.raises(RuntimeError):
        stage, gen = ingest.stage_generation(study)
        ingest.publish_generation(study, stage, gen)
    assert (active / "report.md").read_text() == "old"
    assert not (tmp_path / "outside").exists()


def test_frozen_run_preserves_existing_evidence(tmp_path, monkeypatch):
    repo = _make_disposable_fill_aware_repo(tmp_path, monkeypatch)["repo"]
    out = tmp_path / "out"
    bundle = tmp_path / "bundle"

    def simulate(run_id):
        return fa_runner.run_frozen_fill_aware(
            repo=repo, bundle_dir=bundle, date="2026-12-22", fill_policy="touch_only",
            subminute_dir=tmp_path, out_dir=out, run_id=run_id,
        )

    simulate("original")
    original = out / "original" / "result.json"
    original.write_text("preserve this")
    (out / "alias").symlink_to(out / "original")
    (out / "dangling").symlink_to(tmp_path / "absent")
    for run_id in ("original", "alias", "dangling", "../escape", str(tmp_path / "outside"), ""):
        with pytest.raises((ValueError, FileExistsError)):
            simulate(run_id)
    assert original.read_text() == "preserve this"
    assert simulate("another")["ok"]
    with mock.patch.object(health, "write_json_atomic", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            simulate("incomplete")
    assert not (out / "incomplete").exists()


@pytest.mark.parametrize("change", ["cli", "extra", "symlink"])
def test_frozen_run_checks_all_sources(tmp_path, monkeypatch, change):
    repo = _make_disposable_fill_aware_repo(tmp_path, monkeypatch)["repo"]
    bundle = tmp_path / "bundle"
    health.materialize_fill_aware_bundle(repo, bundle)
    pkg = bundle / "src/butterfly_guy/research"
    if change == "cli":
        (pkg / "__main__.py").write_text("raise SystemExit(0)")
    elif change == "extra":
        (pkg / "extra.py").write_text("pass")
    else:
        pkg.rename(tmp_path / "outside")
        pkg.symlink_to(tmp_path / "outside")
    assert not health.verify_fill_aware_bundle(repo, bundle)["ok"]


@pytest.mark.parametrize("failure", [
    "sync_archives", "export_minute_dataset", "ingest_minute_observations", "write_official_closes",
])
def test_input_failure_blocks_publication(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(ingest, "STUDY", tmp_path)
    log = tmp_path / "daily-ingestion.jsonl"
    monkeypatch.setattr(ingest, "INGESTION_LOG", log)
    (tmp_path / "report.md").write_text("prior report")
    for name in ("sync_archives", "export_minute_dataset", "ingest_minute_observations",
                 "write_official_closes"):
        errors = ["input failure"] if name == failure else []
        result = errors if name == "export_minute_dataset" else (0, errors)
        monkeypatch.setattr(ingest, name, mock.Mock(return_value=result))
    evaluate = mock.Mock(return_value=(0, []))
    monkeypatch.setattr(ingest, "run_evaluator", evaluate)
    assert ingest.main(["--end-date", "2026-12-24", "--no-health"]) == 1
    evaluate.assert_not_called()
    event = json.loads(log.read_text().splitlines()[-1])
    assert event["degraded_inputs"] and event["published_generation"] is None
    assert (tmp_path / "report.md").read_text() == "prior report"


def test_ingestion_lock_covers_health_and_log(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "STUDY", tmp_path)
    writes = []

    def check_lock(*args):
        with pytest.raises(RuntimeError, match="already running"):
            with health.file_lock(tmp_path / ".ingest.lock", blocking=False):
                pass
        writes.append(len(args))

    monkeypatch.setattr(health, "build_health", lambda *a, **kw: {"regime_v3": {
        "frozen_integrity_ok": True, "last_evaluated_session": None, "pipeline_healthy": True,
    }})
    monkeypatch.setattr(health, "write_health", check_lock)
    monkeypatch.setattr(ingest, "log_event", check_lock)
    assert ingest.main(["--end-date", "2026-12-24", "--no-sync-archives",
                        "--no-export", "--no-eval"]) == 0
    assert writes == [2, 1]
