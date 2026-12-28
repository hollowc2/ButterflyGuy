#!/usr/bin/env python3
"""Daily ingestion for the frozen v3 SPX prospective study.

Pulls finalized five-second archives, exports new two-sided minute Schwab
chains from Helios, records official SPX closes, ingests causal RMS
observations via the frozen runner, and runs the frozen evaluator/report inside
a private non-symlink staging directory before publishing a single consistent
generation atomically.  Failed or interrupted runs preserve the prior valid
generation and never mutate canonical study files through symlinks.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import research_health as health  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
STUDY = REPO / "reports" / "research" / "spx-regime-adaptation-prospective-v3"
FROZEN_CHECKOUT = Path(
    os.getenv("SPX_FROZEN_CHECKOUT", "/tmp/spx-regime-v3-frozen")
)
FROZEN_STUDY = FROZEN_CHECKOUT / health.V3_STUDY_REL
FROZEN_RUNNER = FROZEN_STUDY / "frozen_runner.py"
ARCHIVE_DIR = REPO / "data" / "spx-subminute"
CACHE_ROOT = REPO / "data" / "research-prospective-minute"
DATASET_NAME = "spx_0dte_prospective"
DATASET_PATH = CACHE_ROOT / DATASET_NAME
OFFICIAL_CLOSES = STUDY / "official-closes.json"
INGESTION_LOG = STUDY / "daily-ingestion.jsonl"
REMOTE_HOST = "helios"
REMOTE_ARCHIVE_DIR = "/opt/butterflyguy/data/spx-subminute/"
DEFAULT_START = "2026-12-21"
DEDICATED_KEY = Path.home() / ".ssh" / "id_ed25519_spx_ingest"
ET = ZoneInfo("America/New_York")

GENERATIONS_DIR_NAME = ".generations"
CURRENT_LINK_NAME = "current"
GENERATION_MANIFEST_NAME = "GENERATION.json"

SYNC_ARTIFACTS = (
    "status.json",
    "report.md",
    "report.html",
    "coverage-ledger.csv",
    "candidate-journal.csv",
    "cash-journal.csv",
    "equity-journal.csv",
    "event-journal.csv",
    "feature-journal.csv",
    "order-fill-journal.csv",
    "session-journal.jsonl",
    "signal-journal.csv",
    "state-observations.csv",
    "state-observation-revisions.jsonl",
)
PUBLISHED_DIRS = ("results", "fixtures")

SANITIZE_ENV_PREFIXES = (
    "EXECUTION__",
    "STRATEGY__",
    "RISK__",
    "ACCOUNT_MONITOR__",
    "SCHWAB__",
    "COLLECTOR__",
    "POSITION_DATA__",
    "DATABASE__",
    "BUTTERFLY_",
)
SANITIZE_ENV_EXACT = frozenset(
    {
        "ALLOW_LIVE_TRADING",
        "CONFIG_PATH",
        "ENV_FILE",
        "DATABASE_URL",
    }
)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def log_event(payload: dict[str, Any]) -> None:
    INGESTION_LOG.parent.mkdir(parents=True, exist_ok=True)
    with INGESTION_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _dedicated_ssh_key() -> Path:
    override = os.getenv("SPX_INGEST_SSH_KEY")
    if override:
        return Path(override).expanduser()
    return DEDICATED_KEY


def _warn_if_ssh_key_missing(context: str) -> Path | None:
    key = _dedicated_ssh_key()
    if key.exists():
        return key
    warning = (
        f"WARNING ({context}): dedicated SSH key not found at {key}; "
        "falling back to default ssh client (non-interactive systemd runs may fail)"
    )
    print(warning, file=sys.stderr)
    with contextlib.suppress(OSError):
        log_event(
            {
                "event": "ssh_key_missing_warning",
                "at": now_utc().isoformat(),
                "context": context,
                "expected_key": str(key),
            }
        )
    return None


def _ssh_command() -> list[str]:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    key = _warn_if_ssh_key_missing("rsync")
    if key is not None:
        cmd.extend(["-i", str(key), "-o", "IdentitiesOnly=yes"])
    return cmd


def _ssh_wrapper_env(tmpdir: Path) -> dict[str, str]:
    """Prepend a wrapper so ssh-based exports use the dedicated key under systemd."""
    env = os.environ.copy()
    key = _warn_if_ssh_key_missing("minute_export")
    if key is None:
        return env
    real_ssh = shutil.which("ssh") or "/usr/bin/ssh"
    wrapper = tmpdir / "ssh"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(real_ssh)} -i {shlex.quote(str(key))} "
        '-o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    env["PATH"] = f"{tmpdir}{os.pathsep}{env.get('PATH', '')}"
    return env


def run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    capture: bool = False,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd or REPO),
        text=True,
        capture_output=capture,
        check=False,
        env=env,
        timeout=timeout,
    )


def sync_archives() -> tuple[int, list[str]]:
    if not ARCHIVE_DIR.exists():
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    remote = f"{REMOTE_HOST}:{REMOTE_ARCHIVE_DIR}"
    cmd = [
        "rsync",
        "-az",
        "--delay-updates",
        "--prune-empty-dirs",
        "--timeout=60",
        "--include=*.jsonl.zst",
        "--include=*.manifest.json",
        "--exclude=*",
        "-e",
        " ".join(shlex.quote(part) for part in _ssh_command()),
        remote,
        str(ARCHIVE_DIR) + "/",
    ]
    proc = run(cmd, capture=True, timeout=180)
    errors: list[str] = []
    if proc.returncode != 0:
        errors.append(f"rsync failed ({proc.returncode}): {proc.stderr.strip()}")
    synced = 0
    for zst in sorted(ARCHIVE_DIR.glob("*.jsonl.zst")):
        manifest_path = ARCHIVE_DIR / f"{zst.name.removesuffix('.jsonl.zst')}.manifest.json"
        if not manifest_path.exists():
            errors.append(f"missing manifest for {zst.name}")
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            expected = manifest.get("compressed_sha256")
            digest = hashlib.sha256()
            with zst.open("rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(block)
            if expected != digest.hexdigest():
                errors.append(f"archive hash mismatch for {zst.name}")
            else:
                synced += 1
        except Exception as exc:
            errors.append(f"manifest check failed for {zst.name}: {exc}")
    return synced, errors


def export_minute_dataset(start: dt.date, end: dt.date) -> list[str]:
    errors: list[str] = []
    base = [
        sys.executable,
        "-m",
        "butterfly_guy.research",
        "--dataset",
        DATASET_NAME,
        "--cache",
        str(CACHE_ROOT),
        "export",
        "--start",
        start.isoformat(),
        "--end",
        end.isoformat(),
        "--source",
        "docker",
    ]
    with tempfile.TemporaryDirectory(prefix="spx-prospective-ssh-") as tmp:
        env = _ssh_wrapper_env(Path(tmp))
        try:
            proc = run(base, capture=True, env=env, timeout=240)
        except Exception as exc:
            message = f"minute export failed to start: {exc}"
            errors.append(message)
            log_event(
                {
                    "event": "minute_export_failed",
                    "at": now_utc().isoformat(),
                    "detail": message,
                    "categories": health.categorize_errors([message]),
                }
            )
            return errors
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        errors.append(f"minute export failed ({proc.returncode}): {message}")
        log_event(
            {
                "event": "minute_export_failed",
                "at": now_utc().isoformat(),
                "detail": message[-4000:],
                "categories": health.categorize_errors([message]),
            }
        )
        return errors
    if proc.stdout.strip():
        log_event(
            {
                "event": "minute_export",
                "at": now_utc().isoformat(),
                "detail": proc.stdout.strip()[-2000:],
            }
        )
    return errors


def _sanitized_frozen_env() -> dict[str, str]:
    """Build a minimal sanitized environment for frozen subprocess execution."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in SANITIZE_ENV_EXACT and not k.startswith(SANITIZE_ENV_PREFIXES)
    }
    env["PYTHONPATH"] = str((FROZEN_CHECKOUT / "src").resolve())
    return env


def _frozen_runner_path() -> Path:
    return FROZEN_STUDY / "frozen_runner.py"


def _run_frozen(
    args: list[str],
    *,
    work_dir: Path | None = None,
    end_date: dt.date | None = None,
) -> subprocess.CompletedProcess:
    runner = _frozen_runner_path()
    if not runner.exists() or runner.is_symlink():
        raise RuntimeError(f"frozen runner missing or symlink: {runner}")
    if (FROZEN_CHECKOUT / ".env").exists() or (FROZEN_CHECKOUT / ".env").is_symlink():
        raise RuntimeError(
            f"refusing frozen execution with .env present in {FROZEN_CHECKOUT}"
        )
    prefix: list[str] = []
    if work_dir is not None:
        prefix.extend(["--work-dir", str(work_dir)])
    if end_date is not None:
        prefix.extend(["--end-date", end_date.isoformat()])
    return run(
        [sys.executable, str(runner), *prefix, *args],
        cwd=FROZEN_CHECKOUT,
        capture=True,
        timeout=300,
        env=_sanitized_frozen_env(),
    )


def ingest_minute_observations(
    end: dt.date,
    *,
    work_dir: Path | None = None,
) -> tuple[int, list[str]]:
    """Extract and append causal state observations strictly via the frozen runner."""
    if not DATASET_PATH.exists():
        return 0, ["minute dataset not present after export"]
    verify_errors = verify_frozen()
    if verify_errors:
        return 0, verify_errors
    try:
        proc = _run_frozen(
            [
                "ingest-minute",
                "--minute-dataset",
                str(DATASET_PATH),
                "--end-date",
                end.isoformat(),
            ],
            work_dir=work_dir,
        )
    except Exception as exc:
        return 0, [f"frozen observation ingest failed to start: {exc}"]

    raw_stdout = proc.stdout.strip()
    if raw_stdout:
        try:
            payload = json.loads(raw_stdout.splitlines()[-1])
        except Exception as exc:
            return 0, [f"frozen observation ingest returned invalid json: {exc}"]
        notes = payload.get("provenance_notes") or []
        if notes:
            log_event(
                {
                    "event": "state_observation_provenance_unchanged_numeric",
                    "at": now_utc().isoformat(),
                    "notes": notes,
                }
            )
        errors = list(payload.get("errors") or [])
        if proc.returncode != 0 and not errors:
            errors.append(
                f"frozen observation ingest failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return int(payload.get("added") or 0), errors

    if proc.returncode != 0:
        detail = (proc.stderr or raw_stdout).strip()
        return 0, [f"frozen observation ingest failed ({proc.returncode}): {detail}"]
    return 0, []


def write_official_closes(
    start: dt.date,
    end: dt.date,
    *,
    target_path: Path | None = None,
) -> tuple[int, list[str]]:
    if not DATASET_PATH.exists():
        return 0, ["minute dataset not present for official closes"]
    try:
        import pandas as pd
    except Exception as exc:
        return 0, [f"pandas unavailable: {exc}"]
    bars_path = DATASET_PATH / "daily_bars.parquet"
    if not bars_path.exists():
        return 0, ["daily_bars.parquet missing from minute dataset"]
    try:
        frame = pd.read_parquet(bars_path)
    except Exception as exc:
        return 0, [f"cannot read daily_bars.parquet: {exc}"]
    if (
        "underlying" not in frame.columns
        or "date" not in frame.columns
        or "close" not in frame.columns
    ):
        return 0, ["daily_bars schema missing underlying/date/close"]
    frame = frame[frame["underlying"].astype(str).str.upper() == "SPX"].copy()
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    frame = frame[(frame["date"] >= start) & (frame["date"] <= end)]

    dest = target_path or OFFICIAL_CLOSES
    data: dict[str, Any] = {}
    if dest.exists():
        try:
            loaded = json.loads(dest.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return 0, ["existing official closes must be a JSON object"]
            data = loaded
        except (ValueError, OSError) as exc:
            return 0, [f"cannot read existing official closes: {exc}"]
    bars_sha = health.sha256_file(bars_path)
    count = 0
    for _, row in frame.iterrows():
        close = row.get("close")
        if close is None or not pd.notna(close):
            continue
        date_str = row["date"].isoformat()
        data[date_str] = {
            "official_close": float(close),
            "source": f"canonical_spx_minute_export:{DATASET_NAME}/daily_bars.parquet",
            "source_sha256": bars_sha,
        }
        count += 1
    health.write_json_atomic(dest, data)
    return count, []


def _atomic_copy(source: Path, target: Path) -> None:
    """Copy a file atomically using a unique sibling temp file + fsync + replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as dst_fh:
            tmp_path = Path(dst_fh.name)
            with source.open("rb") as src_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=1 << 20)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        shutil.copystat(source, tmp_path)
        os.replace(tmp_path, target)
        health._fsync_dir(target.parent)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise


def _assert_no_symlinks(root: Path) -> None:
    if root.is_symlink():
        raise RuntimeError(f"staging failure: directory must not be a symlink: {root}")
    for current, dirs, files in os.walk(root, followlinks=False):
        cur = Path(current)
        for name in (*dirs, *files):
            candidate = cur / name
            if candidate.is_symlink():
                raise RuntimeError(
                    f"staging failure: refusing symlink inside generation: {candidate}"
                )


def _hash_tree(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for current, _dirs, files in os.walk(root, followlinks=False):
        cur = Path(current)
        for name in sorted(files):
            if cur == root and name == GENERATION_MANIFEST_NAME:
                continue
            path = cur / name
            rel = path.relative_to(root).as_posix()
            hashes[rel] = health.sha256_file(path)
    return dict(sorted(hashes.items()))


def _current_generation_id(study: Path) -> str | None:
    link = study / CURRENT_LINK_NAME
    if (study / GENERATIONS_DIR_NAME).is_symlink():
        raise RuntimeError("publication failed: symlinked generation root")
    if not link.is_symlink():
        if link.exists():
            raise RuntimeError("publication failed: expected current to be a symlink")
        return None
    target = os.readlink(link)
    gen_id = Path(target).name
    if target != f"{GENERATIONS_DIR_NAME}/{gen_id}" or not gen_id.startswith(
        ("gen-", "bootstrap-")
    ):
        raise RuntimeError("publication failed: unexpected current target")
    return gen_id


def _verified_generation(study: Path, gen_id: str) -> Path:
    """Only seed or restore a complete, unmodified generation."""
    if Path(gen_id).name != gen_id or not gen_id.startswith(("gen-", "bootstrap-")):
        raise RuntimeError(f"invalid generation id: {gen_id}")
    root = study / GENERATIONS_DIR_NAME / gen_id
    _assert_no_symlinks(root)
    if not all((root / folder).is_dir() for folder in PUBLISHED_DIRS):
        raise RuntimeError(f"publication failed: missing results or fixtures in {gen_id}")
    manifest = health.read_json(root / GENERATION_MANIFEST_NAME)
    if manifest.get("generation_id") != gen_id or manifest.get("files") != _hash_tree(root):
        raise RuntimeError(f"generation hash mismatch for {gen_id}")
    return root


def _atomic_symlink_switch(link_path: Path, target: str) -> None:
    """Atomically replace link_path with a symlink pointing to target."""
    tmp_link = link_path.parent / f".{link_path.name}.next-{uuid.uuid4().hex[:8]}"
    try:
        os.symlink(target, tmp_link)
        os.replace(tmp_link, link_path)
        health._fsync_dir(link_path.parent)
    except Exception:
        if tmp_link.is_symlink() or tmp_link.exists():
            with contextlib.suppress(OSError):
                tmp_link.unlink()
        raise


def _copy_study_state_into(study: Path, dest: Path, *, artifacts: Iterable[str]) -> None:
    """Seed a private staging directory with regular-file copies (never symlinks)."""
    for name in (*artifacts, "official-closes.json"):
        src = study / name
        if src.is_symlink():
            raise RuntimeError(f"staging failure: unexpected symlink: {src}")
        if src.exists():
            _atomic_copy(src, dest / name)
    for folder in PUBLISHED_DIRS:
        src_dir = study / folder
        dst_dir = dest / folder
        if src_dir.is_symlink() or (src_dir.exists() and not src_dir.is_dir()):
            raise RuntimeError(f"staging failure: expected directory: {src_dir}")
        if src_dir.is_dir():
            _assert_no_symlinks(src_dir)
            shutil.copytree(src_dir, dst_dir, symlinks=True, dirs_exist_ok=True)
        else:
            dst_dir.mkdir(parents=True, exist_ok=True)


def _bootstrap_generation_layout(
    study: Path,
    *,
    artifacts: Iterable[str],
) -> str:
    """Migrate a flat legacy study directory once into atomic generation-switched layout."""
    existing_gen = _current_generation_id(study)
    if existing_gen is not None:
        # A crash can leave current installed before some consumer links.
        active = _verified_generation(study, existing_gen)
        _ensure_consumer_links(study, active, artifacts)
        return existing_gen

    gens_root = study / GENERATIONS_DIR_NAME
    gens_root.mkdir(parents=True, exist_ok=True)
    boot_id = f"bootstrap-{now_utc().strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    stage = gens_root / f".staging-{boot_id}"
    stage.mkdir(parents=True)
    final_dir = gens_root / boot_id
    try:
        _copy_study_state_into(study, stage, artifacts=artifacts)
        _assert_no_symlinks(stage)
        manifest = {
            "schema_version": "spx_prospective_generation_v1",
            "generation_id": boot_id,
            "parent_generation": None,
            "published_utc": now_utc().isoformat(),
            "bootstrap": True,
            "files": _hash_tree(stage),
        }
        health.write_json_atomic(stage / GENERATION_MANIFEST_NAME, manifest)
        os.rename(stage, final_dir)
        health._fsync_dir(gens_root)
    except Exception:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        raise

    _atomic_symlink_switch(study / CURRENT_LINK_NAME, f"{GENERATIONS_DIR_NAME}/{boot_id}")

    _ensure_consumer_links(study, final_dir, artifacts)
    return boot_id


def _ensure_consumer_links(study: Path, active: Path, artifacts: Iterable[str]) -> None:
    """Resume interrupted migration without replacing divergent legacy evidence."""
    for name in (*artifacts, "official-closes.json", *PUBLISHED_DIRS):
        consumer = study / name
        target = f"{CURRENT_LINK_NAME}/{name}"
        original = active / name
        if consumer.is_symlink():
            if os.readlink(consumer) != target:
                raise RuntimeError(f"publication failed: unexpected consumer link: {consumer}")
            continue
        if not consumer.exists():
            if original.exists():
                _atomic_symlink_switch(consumer, target)
            continue

        if not active.name.startswith("bootstrap-") or not original.exists():
            raise RuntimeError(f"publication failed: unexpected consumer: {consumer}")
        if name not in PUBLISHED_DIRS:
            if not consumer.is_file() or (
                health.sha256_file(consumer) != health.sha256_file(original)
            ):
                raise RuntimeError(f"publication failed: changed legacy file: {consumer}")
            _atomic_symlink_switch(consumer, target)
            continue

        _assert_no_symlinks(consumer)
        if not consumer.is_dir() or _hash_tree(consumer) != _hash_tree(original):
            raise RuntimeError(f"publication failed: changed legacy directory: {consumer}")
        # Keep the original even after success. A hard stop after rename is
        # recoverable because the next stage reads the verified generation.
        backup = study / f".legacy-{name}-{uuid.uuid4().hex}"
        os.rename(consumer, backup)
        try:
            _atomic_symlink_switch(consumer, target)
        except Exception:
            if not consumer.is_symlink() and not consumer.exists():
                os.rename(backup, consumer)
            raise


def stage_generation(
    study: Path,
    *,
    artifacts: Iterable[str] = SYNC_ARTIFACTS,
) -> tuple[Path, str]:
    """Create a fresh private non-symlink staging directory seeded from current study state."""
    active_id = _current_generation_id(study)
    source = _verified_generation(study, active_id) if active_id else study
    gens_root = study / GENERATIONS_DIR_NAME
    gens_root.mkdir(parents=True, exist_ok=True)
    gen_id = f"gen-{now_utc().strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    stage_dir = gens_root / f".staging-{gen_id}"
    stage_dir.mkdir(parents=True)
    try:
        _copy_study_state_into(source, stage_dir, artifacts=artifacts)
        _assert_no_symlinks(stage_dir)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    return stage_dir, gen_id


def publish_generation(
    study: Path,
    stage_dir: Path,
    gen_id: str,
    *,
    artifacts: Iterable[str] = SYNC_ARTIFACTS,
    required_artifacts: Iterable[str] = (),
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate an entire staged generation and switch all consumer paths atomically."""
    if not stage_dir.exists() or stage_dir.is_symlink():
        raise RuntimeError(f"publication failed: invalid staging dir {stage_dir}")
    _assert_no_symlinks(stage_dir)

    for req in required_artifacts:
        req_path = stage_dir / req
        if not req_path.exists():
            raise RuntimeError(f"publication failed: missing required artifact {req}")
        if req_path.suffix == ".json":
            try:
                health.read_json(req_path)
            except Exception as exc:
                raise RuntimeError(
                    f"publication failed: invalid JSON in {req}: {exc}"
                ) from exc

    results_dir = stage_dir / "results"
    if results_dir.exists():
        for res_path in sorted(results_dir.glob("*/*.json")):
            try:
                health.read_json(res_path)
            except Exception as exc:
                raise RuntimeError(
                    f"publication failed: corrupt result JSON {res_path.name}: {exc}"
                ) from exc

    if not all((stage_dir / folder).is_dir() for folder in PUBLISHED_DIRS):
        raise RuntimeError("publication failed: staging lacks results or fixtures")
    artifacts = tuple(artifacts)
    parent_gen = _bootstrap_generation_layout(study, artifacts=artifacts)

    # Ensure consumer symlinks exist for every artifact present in the new generation.
    for name in (*artifacts, "official-closes.json"):
        consumer = study / name
        expected_target = f"{CURRENT_LINK_NAME}/{name}"
        if (stage_dir / name).exists() and not (
            consumer.is_symlink() and os.readlink(consumer) == expected_target
        ):
            _atomic_symlink_switch(consumer, expected_target)

    manifest = {
        "schema_version": "spx_prospective_generation_v1",
        "generation_id": gen_id,
        "parent_generation": parent_gen,
        "published_utc": now_utc().isoformat(),
        "metadata": metadata or {},
        "files": _hash_tree(stage_dir),
    }
    health.write_json_atomic(stage_dir / GENERATION_MANIFEST_NAME, manifest)

    gens_root = study / GENERATIONS_DIR_NAME
    final_dir = gens_root / gen_id
    os.rename(stage_dir, final_dir)
    health._fsync_dir(gens_root)

    # Single consistent atomic switch for all consumer paths.
    _atomic_symlink_switch(study / CURRENT_LINK_NAME, f"{GENERATIONS_DIR_NAME}/{gen_id}")
    return manifest


def rollback_generation(study: Path, target_gen_id: str | None = None) -> dict[str, Any]:
    """Verify a prior published generation and atomically switch current back to it."""
    current_id = _current_generation_id(study)
    if current_id is None:
        raise RuntimeError("rollback failed: no active published generation")
    if target_gen_id is None:
        cur_manifest_path = (
            study / GENERATIONS_DIR_NAME / current_id / GENERATION_MANIFEST_NAME
        )
        cur_manifest = health.read_json(cur_manifest_path)
        target_gen_id = cur_manifest.get("parent_generation")
        if not target_gen_id:
            raise RuntimeError(
                f"rollback failed: generation {current_id} has no parent_generation"
            )

    target_dir = _verified_generation(study, target_gen_id)
    manifest = health.read_json(target_dir / GENERATION_MANIFEST_NAME)
    _ensure_consumer_links(study, study / GENERATIONS_DIR_NAME / current_id, SYNC_ARTIFACTS)
    _atomic_symlink_switch(study / CURRENT_LINK_NAME, f"{GENERATIONS_DIR_NAME}/{target_gen_id}")
    return manifest


def sync_frozen_artifacts() -> dict[str, Any]:
    """Stage artifacts from FROZEN_STUDY into a private generation and publish atomically."""
    stage_dir, gen_id = stage_generation(STUDY, artifacts=SYNC_ARTIFACTS)
    try:
        for name in SYNC_ARTIFACTS:
            source = FROZEN_STUDY / name
            if not source.exists():
                continue
            if source.is_symlink():
                raise RuntimeError(
                    f"publication failed: refusing symlink artifact in frozen study: {source}"
                )
            _atomic_copy(source, stage_dir / name)
        for folder in PUBLISHED_DIRS:
            source_dir = FROZEN_STUDY / folder
            if not source_dir.exists():
                continue
            if source_dir.is_symlink():
                raise RuntimeError(
                    f"publication failed: refusing symlink dir in frozen study: {source_dir}"
                )
            shutil.copytree(source_dir, stage_dir / folder, symlinks=False, dirs_exist_ok=True)
        return publish_generation(
            STUDY,
            stage_dir,
            gen_id,
            artifacts=SYNC_ARTIFACTS,
        )
    except Exception:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise


_LAST_VERIFY: dict[str, Any] | None = None


def verify_frozen() -> list[str]:
    """Materialize only on fresh path; reuse verified checkout; fail closed on tamper."""
    global _LAST_VERIFY
    if FROZEN_CHECKOUT.is_symlink():
        _LAST_VERIFY = {
            "ok": False,
            "head": None,
            "expected_head": health.FROZEN_V3_COMMIT,
            "mismatches": ["checkout_is_symlink"],
        }
        return ["frozen protocol integrity check failed: checkout_is_symlink"]

    if not FROZEN_CHECKOUT.exists():
        try:
            health.materialize_regime_checkout(REPO, FROZEN_CHECKOUT)
        except Exception as exc:
            _LAST_VERIFY = {
                "ok": False,
                "head": None,
                "expected_head": health.FROZEN_V3_COMMIT,
                "mismatches": [f"materialization_failed:{exc}"],
            }
            return [f"frozen checkout materialization failed: {exc}"]

    _LAST_VERIFY = health.verify_regime_frozen_checkout(
        FROZEN_CHECKOUT, canonical_study=STUDY
    )
    if not _LAST_VERIFY["ok"]:
        return [
            "frozen protocol integrity check failed: "
            + ", ".join(_LAST_VERIFY["mismatches"])
        ]
    return []


def run_evaluator(
    end: dt.date,
    *,
    stage_dir: Path | None = None,
    gen_id: str | None = None,
    publish: bool = True,
    metadata: dict[str, Any] | None = None,
) -> tuple[int, list[str]]:
    """Run frozen evaluator + report in a private staging dir; publish only after both succeed."""
    errors: list[str] = []
    verify_errors = verify_frozen()
    if verify_errors:
        return 1, verify_errors

    owns_stage = stage_dir is None
    if stage_dir is None or gen_id is None:
        stage_dir, gen_id = stage_generation(STUDY, artifacts=SYNC_ARTIFACTS)

    published = False
    try:
        steps = [
            ["run", "--all-new", "--minute-dataset", str(DATASET_PATH)],
            ["report"],
        ]
        last_rc = 0
        for args in steps:
            try:
                proc = _run_frozen(args, work_dir=stage_dir, end_date=end)
            except Exception as exc:
                errors.append(
                    f"frozen evaluator {' '.join(args)} failed to start: {exc}"
                )
                return 1, errors
            if proc.stdout.strip():
                print(proc.stdout.strip())
            last_rc = proc.returncode
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()
                errors.append(
                    f"frozen evaluator {' '.join(args)} failed ({proc.returncode}): {detail}"
                )
                return last_rc, errors

        if publish:
            publish_generation(
                STUDY,
                stage_dir,
                gen_id,
                artifacts=SYNC_ARTIFACTS,
                required_artifacts=("status.json", "report.md"),
                metadata={
                    "end_date": end.isoformat(),
                    "frozen_commit": health.FROZEN_V3_COMMIT,
                    "runner_sha256": health.FROZEN_RUNNER_SHA256,
                    **(metadata or {}),
                },
            )
            published = True
        return last_rc, errors
    except Exception as exc:
        errors.append(f"publication failed: {exc}")
        return 1, errors
    finally:
        if owns_stage and not published and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start-date", default=os.getenv("SPX_PROSPECTIVE_START_DATE", DEFAULT_START)
    )
    parser.add_argument("--end-date", default=None, help="ET session date; default today")
    parser.add_argument("--no-sync-archives", action="store_true")
    parser.add_argument("--no-export", action="store_true")
    parser.add_argument("--no-eval", action="store_true")
    parser.add_argument("--no-health", action="store_true")
    parser.add_argument(
        "--no-wait-lock",
        action="store_true",
        help="fail immediately on lock contention instead of waiting to serialize",
    )
    args = parser.parse_args(argv)
    started = now_utc()
    now_et = started.astimezone(ET)
    end = dt.date.fromisoformat(args.end_date) if args.end_date else now_et.date()
    if args.end_date is None:
        try:
            from butterfly_guy.core.time_utils import is_trading_day, market_close_time

            if is_trading_day(end) and now_et.time() < market_close_time(end):
                end -= dt.timedelta(days=1)
                while not is_trading_day(end):
                    end -= dt.timedelta(days=1)
        except Exception:
            pass
    start = dt.date.fromisoformat(args.start_date)
    if start > end:
        raise SystemExit(f"start date {start} is after end date {end}")

    lock_path = STUDY / ".ingest.lock"
    errors: list[str] = []
    input_errors: list[str] = []
    synced = 0
    observations_added = 0
    closes = 0
    eval_rc = 0
    published_generation: str | None = None

    with contextlib.ExitStack() as stack:
        acquired = False
        try:
            stack.enter_context(health.file_lock(lock_path, blocking=not args.no_wait_lock))
            acquired = True
            if not args.no_sync_archives:
                synced, archive_errors = sync_archives()
                errors.extend(archive_errors)
                input_errors.extend(archive_errors)
            if not args.no_export:
                export_errors = export_minute_dataset(start, end)
                errors.extend(export_errors)
                input_errors.extend(export_errors)

            needs_stage = (not args.no_export) or (not args.no_eval)
            if needs_stage and not input_errors:
                stage_dir, gen_id = stage_generation(STUDY, artifacts=SYNC_ARTIFACTS)
                published = False
                try:
                    if not args.no_export:
                        observations_added, obs_errors = ingest_minute_observations(
                            end, work_dir=stage_dir
                        )
                        errors.extend(obs_errors)
                        input_errors.extend(obs_errors)
                        closes, close_errors = write_official_closes(
                            start,
                            end,
                            target_path=stage_dir / "official-closes.json",
                        )
                        errors.extend(close_errors)
                        input_errors.extend(close_errors)
                    if not args.no_eval and not input_errors:
                        eval_rc, eval_errors = run_evaluator(
                            end,
                            stage_dir=stage_dir,
                            gen_id=gen_id,
                            publish=True,
                            metadata={
                                "degraded_inputs": bool(input_errors),
                                "input_errors": input_errors,
                            },
                        )
                        errors.extend(eval_errors)
                        if eval_rc == 0 and not eval_errors:
                            published = True
                            published_generation = gen_id
                    elif not errors:
                        publish_generation(
                            STUDY,
                            stage_dir,
                            gen_id,
                            artifacts=SYNC_ARTIFACTS,
                            metadata={
                                "end_date": end.isoformat(),
                                "eval_skipped": True,
                                "degraded_inputs": bool(input_errors),
                                "input_errors": input_errors,
                            },
                        )
                        published = True
                        published_generation = gen_id
                finally:
                    if not published and stage_dir.exists():
                        shutil.rmtree(stage_dir, ignore_errors=True)
        except Exception as exc:
            errors.append(f"unhandled ingestion error: {exc}")
            eval_rc = 1

        categories = health.categorize_errors(errors) if errors else []
        payload: dict[str, Any] = {
            "event": "ingestion_run",
            "started_utc": started.isoformat(),
            "ended_utc": now_utc().isoformat(),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "archives_verified": synced,
            "observations_added": observations_added,
            "official_close_dates": closes,
            "evaluator_rc": eval_rc,
            "degraded_inputs": bool(input_errors),
            "published_generation": published_generation,
            "errors": errors,
            "failure_categories": categories,
            "ok": not errors and eval_rc == 0,
        }
        if acquired and not args.no_health:
            try:
                health_payload = health.build_health(
                    REPO,
                    frozen_checkout=FROZEN_CHECKOUT,
                    end_date=end,
                    regime_verify=_LAST_VERIFY,
                    current_run=payload,
                )
                health.write_health(REPO, health_payload)
                payload["frozen_integrity_ok"] = bool(
                    health_payload["regime_v3"]["frozen_integrity_ok"]
                )
                payload["last_evaluated_session"] = health_payload["regime_v3"][
                    "last_evaluated_session"
                ]
                payload["pipeline_healthy"] = bool(
                    health_payload["regime_v3"]["pipeline_healthy"]
                )
            except Exception as exc:
                errors.append(f"health computation failed: {exc}")
                payload["errors"] = errors
                payload["failure_categories"] = health.categorize_errors(errors)
                payload["ok"] = False
        log_event(payload)
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
