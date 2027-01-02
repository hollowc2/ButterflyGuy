#!/usr/bin/env python3
# ruff: noqa: E501
"""Integrity checks, coverage reconciliation, and observability for SPX research.

No trading code imports this module.  It reads the frozen study manifests and
recorded artifacts, fails closed on any frozen-source mismatch, safely stages
and verifies immutable execution checkouts without destructive deletion, and
reports independent session accounting and operational health.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

FROZEN_V3_COMMIT = "0434745bb51128a559f2db4ffb093b447b2c1abd"
FROZEN_V3_MANIFEST_SHA256 = (
    "f59114218e5843cbe6a6040e3638839cf8e56838dfcb89e871c539f98e42f860"
)
FROZEN_V3_PROTOCOL_SHA256 = (
    "07184f9e91466cc245f18881c4ca9ff6b90ea62992c3ef788d94d359635c0242"
)
FROZEN_SOURCE_MARKER = "FROZEN_SOURCE.json"
FROZEN_SOURCE_OWNER = "butterfly_guy.spx_prospective.v3"
FILL_AWARE_SOURCE_MARKER = "FILL_AWARE_SOURCE.json"
FILL_AWARE_SOURCE_OWNER = "butterfly_guy.spx_prospective.fill_aware_v1"

V3_ARTIFACTS = (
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
FILL_AWARE_COMMIT = "97da4bc656f4b8848ca8cea34d045c227e6fe65d"
FILL_AWARE_TAG = "prereg/spx-fill-aware-v1"
FROZEN_RUNNER_REL = Path("deploy/spx-prospective/frozen_runner.py")
FROZEN_RUNNER_SHA256 = (
    "8b6b1ce324d378e98062b0a6d566c6e73b4f8f5994c3fadbcf925788722af4a2"
)

V3_PROTOCOL_VERSION = "spx-regime-adaptation-prospective-v3"
V3_STUDY_REL = Path("reports/research/spx-regime-adaptation-prospective-v3")
V3_PREREG_REL = Path("docs/research/prereg/spx-regime-adaptation-prospective-v3.md")
V3_CALENDAR_REL = Path("src/butterfly_guy/research/data/market_events_v1.csv")
FILL_AWARE_STUDY_REL = Path("reports/research/spx-fill-aware-prereg-v1")
FILL_AWARE_PROFILE_REL = Path("docs/research/prereg/spx-fill-aware-v1-profile.json")
FILL_AWARE_CONFIG_SHA256 = (
    "97f6bbdd1bc7e90fab7dc8788194fd70bd03360fb1a3155b3aeed691703b4694"
)
FILL_AWARE_PROFILE_SHA256 = (
    "225d2262c24d7b0600b2e9b33f84884ab763a3221bf4ee31650f01116927520d"
)

DEFAULT_SESSION_GRACE_MINUTES = 60.0
DEFAULT_OFFICIAL_CLOSE_GRACE_HOURS = 18.0
DEFAULT_REPORT_MAX_AGE_HOURS = 72.0

FAILURE_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "frozen_integrity",
        (
            "frozen protocol integrity",
            "materialization failed",
            "frozen checkout",
            "source_sha256",
            "missing_manifest",
            "invalid_frozen_marker",
            "tamper",
            "import-origin violation",
            "effective config violation",
        ),
    ),
    ("auth_failure", ("Permission denied", "sign_and_send_pubkey", "agent refused")),
    ("remote_transfer", ("rsync failed", "connection unexpectedly closed")),
    ("minute_export", ("minute export", "PostgresSource", "DockerExecSource", "show timezone")),
    ("archive_hash_mismatch", ("hash mismatch",)),
    ("missing_manifest", ("missing manifest",)),
    ("lock_contention", ("lock contention", "already running", "could not acquire lock")),
    ("publication_failure", ("publication failed", "staging failed", "rollback")),
    ("evaluator_failure", ("prospective.py", "frozen evaluator", "Traceback")),
    ("official_close", ("official close",)),
)


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def parse_iso_utc(value: str | None) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.UTC)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_text_atomic(path: Path, text: str) -> None:
    """Write UTF-8 text atomically using a unique sibling temp file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise


def write_json_atomic(path: Path, payload: Any) -> None:
    write_text_atomic(path, json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n")


@contextlib.contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Acquire an advisory exclusive flock on lock_path."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            fcntl.flock(fh.fileno(), flags)
        except BlockingIOError as exc:
            raise RuntimeError(f"could not acquire lock (already running): {lock_path}") from exc
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def categorize_errors(errors: Iterable[str]) -> list[str]:
    """Return every failure category matching any error string (never dropping secondary causes)."""
    categories: set[str] = set()
    for error in errors:
        text = str(error)
        matched = False
        for category, needles in FAILURE_CATEGORIES:
            if any(needle in text for needle in needles):
                categories.add(category)
                matched = True
        if not matched:
            categories.add("unknown")
    return sorted(categories)


def _read_frozen_marker(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    marker_path = path / FROZEN_SOURCE_MARKER
    if not marker_path.exists() and not marker_path.is_symlink():
        return None, []
    if marker_path.is_symlink() or not marker_path.is_file():
        return None, ["invalid_frozen_marker:not_regular_file"]
    try:
        data = read_json(marker_path)
    except Exception:
        return None, ["invalid_frozen_marker:corrupt_json"]
    if not isinstance(data, dict):
        return None, ["invalid_frozen_marker:not_object"]
    mismatches: list[str] = []
    if data.get("commit") != FROZEN_V3_COMMIT:
        mismatches.append(f"marker_commit:{data.get('commit')}!={FROZEN_V3_COMMIT}")
    if data.get("manifest_sha256") != FROZEN_V3_MANIFEST_SHA256:
        mismatches.append("marker_manifest_sha256")
    if "protocol_sha256" in data and data.get("protocol_sha256") != FROZEN_V3_PROTOCOL_SHA256:
        mismatches.append("marker_protocol_sha256")
    if "runner_sha256" in data and data.get("runner_sha256") != FROZEN_RUNNER_SHA256:
        mismatches.append("marker_runner_sha256")
    if "owner" in data and data.get("owner") != FROZEN_SOURCE_OWNER:
        mismatches.append("marker_owner")
    return data, mismatches


def _git_head(path: Path) -> str | None:
    if not (path / ".git").exists():
        marker, marker_mismatches = _read_frozen_marker(path)
        if marker is None or marker_mismatches:
            return None
        commit = marker.get("commit")
        return str(commit) if commit else None
    proc = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def verify_manifest_source_hashes(checkout: Path) -> list[str]:
    """Verify every frozen manifest hash against an immutable checkout."""
    manifest_path = checkout / V3_STUDY_REL / "manifest.json"
    if not manifest_path.exists():
        return ["missing_manifest"]
    if sha256_file(manifest_path) != FROZEN_V3_MANIFEST_SHA256:
        return ["manifest_sha256"]
    manifest = read_json(manifest_path)
    mismatches: list[str] = []
    if manifest.get("protocol_version") != V3_PROTOCOL_VERSION:
        mismatches.append("protocol_version")
    protocol_path = checkout / V3_STUDY_REL / "protocol.json"
    if not protocol_path.exists() or sha256_file(protocol_path) != manifest.get("protocol_sha256"):
        mismatches.append("protocol_sha256")
    elif manifest.get("protocol_sha256") != FROZEN_V3_PROTOCOL_SHA256:
        mismatches.append("pinned_protocol_sha256")
    prereg_path = checkout / V3_PREREG_REL
    if manifest.get("prereg_sha256") is not None and (
        not prereg_path.exists()
        or sha256_file(prereg_path) != manifest.get("prereg_sha256")
    ):
        mismatches.append("prereg_sha256")
    config_path = checkout / "configs/config.yaml"
    if not config_path.exists() or sha256_file(config_path) != manifest.get("config_sha256"):
        mismatches.append("config_sha256")
    calendar_path = checkout / V3_CALENDAR_REL
    if (
        not calendar_path.exists()
        or sha256_file(calendar_path) != manifest.get("calendar_sha256")
    ):
        mismatches.append("calendar_sha256")
    items = sorted((manifest.get("source_hashes") or {}).items())

    def check(item: tuple[str, str]) -> str | None:
        relative, expected = item
        path = checkout / relative
        if not path.exists():
            return f"missing_source:{relative}"
        if sha256_file(path) != expected:
            return f"source_sha256:{relative}"
        return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        mismatches.extend(m for m in pool.map(check, items) if m)
    return mismatches


def verify_regime_frozen_checkout(
    checkout: Path,
    *,
    canonical_study: Path | None = None,
) -> dict[str, Any]:
    """Fail-closed verification of the v3 frozen execution checkout."""
    mismatches: list[str] = []
    if checkout.is_symlink():
        return {
            "ok": False,
            "head": None,
            "expected_head": FROZEN_V3_COMMIT,
            "mismatches": ["checkout_is_symlink"],
        }
    if not checkout.exists() or not checkout.is_dir():
        return {
            "ok": False,
            "head": None,
            "expected_head": FROZEN_V3_COMMIT,
            "mismatches": ["missing_checkout_dir"],
        }
    if (checkout / ".env").exists() or (checkout / ".env").is_symlink():
        mismatches.append("unexpected_dotenv_in_frozen_checkout")

    if not (checkout / ".git").exists():
        _marker, marker_mismatches = _read_frozen_marker(checkout)
        mismatches.extend(marker_mismatches)

    head = _git_head(checkout)
    if head is None:
        mismatches.append("missing_git_checkout")
    elif head != FROZEN_V3_COMMIT:
        mismatches.append(f"checkout_head:{head}!={FROZEN_V3_COMMIT}")

    runner = checkout / V3_STUDY_REL / "frozen_runner.py"
    if not runner.exists() or runner.is_symlink():
        mismatches.append("missing_frozen_runner")
    elif sha256_file(runner) != FROZEN_RUNNER_SHA256:
        mismatches.append("frozen_runner_sha256")

    mismatches.extend(verify_manifest_source_hashes(checkout))
    if canonical_study is not None:
        for name, rel in (
            ("manifest.json", "manifest.json"),
            ("protocol.json", "protocol.json"),
            ("prospective.py", "prospective.py"),
        ):
            canonical = canonical_study / name
            frozen = checkout / V3_STUDY_REL / rel
            if not canonical.exists() or not frozen.exists():
                mismatches.append(f"missing_canonical:{name}")
            elif sha256_file(canonical) != sha256_file(frozen):
                mismatches.append(f"canonical_differs:{name}")
    return {
        "ok": not mismatches,
        "head": head,
        "expected_head": FROZEN_V3_COMMIT,
        "mismatches": mismatches,
    }


def _git_blob_bytes(repo: Path, spec: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", spec],
        capture_output=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def verify_fill_aware_frozen(repo: Path) -> dict[str, Any]:
    """Verify the registered fill-aware v1 tag, profile, and config at that commit."""
    mismatches: list[str] = []
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{FILL_AWARE_TAG}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    tag_commit = proc.stdout.strip() if proc.returncode == 0 else None
    if tag_commit != FILL_AWARE_COMMIT:
        mismatches.append(f"tag_commit:{tag_commit}!={FILL_AWARE_COMMIT}")
    config = _git_blob_bytes(repo, f"{FILL_AWARE_COMMIT}:configs/config.yaml")
    if config is None or hashlib.sha256(config).hexdigest() != FILL_AWARE_CONFIG_SHA256:
        mismatches.append("config_sha256")
    profile = _git_blob_bytes(repo, f"{FILL_AWARE_COMMIT}:{FILL_AWARE_PROFILE_REL.as_posix()}")
    if profile is None or hashlib.sha256(profile).hexdigest() != FILL_AWARE_PROFILE_SHA256:
        mismatches.append("profile_sha256")
    return {
        "ok": not mismatches,
        "tag_commit": tag_commit,
        "expected_commit": FILL_AWARE_COMMIT,
        "mismatches": mismatches,
    }


def _extract_git_paths(repo: Path, commit: str, paths: list[str], dest: Path) -> int:
    listing_proc = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", commit, "--", *paths],
        capture_output=True,
        text=True,
        check=False,
    )
    if listing_proc.returncode != 0:
        raise RuntimeError(
            f"git ls-tree failed ({listing_proc.returncode}): {listing_proc.stderr.strip()}"
        )
    entries: list[tuple[str, str, str]] = []
    for line in listing_proc.stdout.splitlines():
        meta, relative = line.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind == "blob":
            entries.append((mode, sha, relative))
    if not entries:
        raise RuntimeError(f"git ls-tree returned no blobs for {commit}:{paths}")

    proc = subprocess.Popen(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(repo),
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        # Drain each response before sending the next request to avoid pipe deadlock.
        for mode, sha, relative in entries:
            proc.stdin.write((sha + "\n").encode("ascii"))
            proc.stdin.flush()
            raw_header = proc.stdout.readline()
            if not raw_header:
                raise RuntimeError(f"git cat-file truncated before blob {sha} ({relative})")
            header = raw_header.decode("utf-8", errors="replace").strip().split()
            if len(header) < 2 or header[1] == "missing":
                raise RuntimeError(f"git cat-file missing blob {sha} ({relative})")
            if len(header) != 3 or header[1] != "blob":
                raise RuntimeError(
                    f"git cat-file unexpected header for {sha} ({relative}): {header!r}"
                )
            try:
                size = int(header[2])
            except ValueError as exc:
                raise RuntimeError(
                    f"git cat-file invalid size for {sha} ({relative}): {header!r}"
                ) from exc
            data = proc.stdout.read(size)
            if len(data) != size:
                raise RuntimeError(
                    f"git cat-file short read for {sha} ({relative}): {len(data)} != {size}"
                )
            trailing = proc.stdout.read(1)
            if trailing != b"\n":
                raise RuntimeError(
                    f"git cat-file malformed trailer for {sha} ({relative})"
                )
            target = dest / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if mode == "100755":
                target.chmod(0o755)
        proc.stdin.close()
        stderr_bytes = proc.stderr.read()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(
                f"git cat-file --batch failed ({rc}): "
                f"{stderr_bytes.decode('utf-8', errors='replace').strip()}"
            )
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait()
        raise
    return len(entries)


def _validate_dest_path_safety(repo: Path, dest: Path) -> None:
    """Refuse root, system, home, repo-overlapping, symlink, or non-directory paths."""
    if not str(dest).strip():
        raise RuntimeError("refusing empty destination path")
    if dest.is_symlink():
        raise RuntimeError(f"refusing symlink destination: {dest}")
    if dest.exists() and not dest.is_dir():
        raise RuntimeError(f"refusing non-directory destination: {dest}")

    # Walk existing parent components to reject symlinked target leaf or unsafe ancestors.
    repo_resolved = repo.resolve()
    dest_abs = dest.parent.resolve() / dest.name
    unsafe_roots = {
        Path("/"),
        Path("/tmp").resolve(),
        Path("/var").resolve(),
        Path("/home").resolve(),
        Path.home().resolve(),
        repo_resolved,
    }
    if dest_abs in unsafe_roots:
        raise RuntimeError(f"refusing unsafe destination path: {dest_abs}")
    if repo_resolved in dest_abs.parents or dest_abs in repo_resolved.parents:
        raise RuntimeError(
            f"refusing destination overlapping repository tree: {dest_abs} vs {repo_resolved}"
        )


def _safe_remove_owned_stage(stage: Path, expected_parent: Path) -> None:
    """Delete ONLY a freshly created temporary staging/backup sibling we own."""
    if not stage.exists() and not stage.is_symlink():
        return
    if stage.is_symlink():
        raise RuntimeError(f"refusing to delete symlink stage: {stage}")
    if stage.parent.resolve() != expected_parent.resolve():
        raise RuntimeError(f"refusing to delete stage outside parent: {stage}")
    if not (stage.name.startswith(".") and (".stage-" in stage.name or ".prev-" in stage.name)):
        raise RuntimeError(f"refusing to delete non-staging directory: {stage}")
    shutil.rmtree(stage)


def _resolve_runner_source(repo: Path) -> Path:
    """Locate the versioned frozen_runner.py executable (strictly matching pinned SHA-256)."""
    versioned = repo / FROZEN_RUNNER_REL
    if versioned.exists() and not versioned.is_symlink():
        return versioned
    raise RuntimeError(
        f"versioned frozen runner missing at {versioned}; "
        "clean checkouts require deploy/spx-prospective/frozen_runner.py"
    )


def _validate_canonical_v3_inputs(repo: Path) -> tuple[dict[str, Any], Path]:
    """Validate every canonical input hash BEFORE touching any destination directory."""
    commit_check = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{FROZEN_V3_COMMIT}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if commit_check.returncode != 0 or commit_check.stdout.strip() != FROZEN_V3_COMMIT:
        raise RuntimeError(f"frozen commit {FROZEN_V3_COMMIT} not found in repo {repo}")

    canonical_study = repo / V3_STUDY_REL
    manifest_source = canonical_study / "manifest.json"
    if not manifest_source.exists() or sha256_file(manifest_source) != FROZEN_V3_MANIFEST_SHA256:
        raise RuntimeError("canonical v3 manifest hash does not match frozen pin")
    manifest = read_json(manifest_source)
    if manifest.get("protocol_version") != V3_PROTOCOL_VERSION:
        raise RuntimeError("canonical v3 manifest protocol_version mismatch")

    protocol_source = canonical_study / "protocol.json"
    if (
        not protocol_source.exists()
        or sha256_file(protocol_source) != FROZEN_V3_PROTOCOL_SHA256
        or manifest.get("protocol_sha256") != FROZEN_V3_PROTOCOL_SHA256
    ):
        raise RuntimeError("canonical v3 protocol hash mismatch")

    prospective_rel = f"{V3_STUDY_REL.as_posix()}/prospective.py"
    expected_prospective = (manifest.get("source_hashes") or {}).get(prospective_rel)
    prospective_source = canonical_study / "prospective.py"
    if (
        not expected_prospective
        or not prospective_source.exists()
        or sha256_file(prospective_source) != expected_prospective
    ):
        raise RuntimeError("canonical v3 prospective.py hash mismatch")

    prereg_source = repo / V3_PREREG_REL
    if manifest.get("prereg_sha256") is not None and (
        not prereg_source.exists() or sha256_file(prereg_source) != manifest.get("prereg_sha256")
    ):
        raise RuntimeError("canonical v3 preregistration hash mismatch")

    runner_source = _resolve_runner_source(repo)
    if sha256_file(runner_source) != FROZEN_RUNNER_SHA256:
        raise RuntimeError("versioned frozen runner hash mismatch")

    return manifest, runner_source


def materialize_regime_checkout(
    repo: Path,
    dest: Path,
    *,
    allow_replace: bool = False,
) -> dict[str, Any]:
    """Safely materialize or reuse an immutable v3 execution checkout on local storage.

    Guarantees:
    - Validates destination path safety and all canonical input hashes BEFORE creating
      any staging directory or touching dest.
    - Refuses unsafe paths, symlinks, unrelated directories, and partial/corrupted
      checkouts (failing closed without deleting or overwriting evidence).
    - Reuses an existing verified FROZEN_SOURCE.json checkout when allow_replace=False.
    - Stages into a fresh owned sibling directory on the same filesystem, verifies the
      entire staged tree, and activates atomically while preserving the last good
      generation on failure.
    - Serializes concurrent writers via a sibling flock.
    - Never links mutable canonical outputs/results/journals into the frozen checkout.
    """
    _validate_dest_path_safety(repo, dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dest.parent / f".{dest.name}.lock"
    canonical_study = repo / V3_STUDY_REL

    with file_lock(lock_path, blocking=True):
        # Re-check destination state under lock before touching anything.
        if dest.is_symlink():
            raise RuntimeError(f"refusing symlink destination: {dest}")
        if dest.exists():
            if not dest.is_dir():
                raise RuntimeError(f"refusing non-directory destination: {dest}")
            marker, marker_mismatches = _read_frozen_marker(dest)
            if marker is None:
                raise RuntimeError(
                    f"refusing to overwrite unowned, partial, or unrelated directory: {dest}"
                )
            if marker_mismatches:
                raise RuntimeError(
                    "existing frozen checkout marker integrity failed (refusing rebuild): "
                    + ", ".join(marker_mismatches)
                )
            existing_verify = verify_regime_frozen_checkout(
                dest, canonical_study=canonical_study
            )
            if not existing_verify["ok"]:
                raise RuntimeError(
                    "existing frozen checkout failed integrity check (refusing overwrite): "
                    + ", ".join(existing_verify["mismatches"])
                )
            if not allow_replace:
                return {
                    "dest": str(dest),
                    "reused": True,
                    "files": 0,
                    "verify": existing_verify,
                }

        # Validate all canonical inputs BEFORE creating a staging directory.
        manifest, runner_source = _validate_canonical_v3_inputs(repo)
        generation_id = f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        stage = Path(
            tempfile.mkdtemp(prefix=f".{dest.name}.stage-", dir=str(dest.parent))
        )
        backup: Path | None = None
        activated = False
        try:
            count = _extract_git_paths(repo, FROZEN_V3_COMMIT, ["src", "configs"], stage)
            study = stage / V3_STUDY_REL
            study.mkdir(parents=True, exist_ok=True)
            for name in ("prospective.py", "protocol.json", "manifest.json"):
                shutil.copy2(canonical_study / name, study / name)
            prereg_source = repo / V3_PREREG_REL
            if manifest.get("prereg_sha256") is not None:
                target_prereg = stage / V3_PREREG_REL
                target_prereg.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(prereg_source, target_prereg)
            shutil.copy2(runner_source, study / "frozen_runner.py")
            (study / "frozen_runner.py").chmod(0o755)

            write_json_atomic(
                stage / FROZEN_SOURCE_MARKER,
                {
                    "owner": FROZEN_SOURCE_OWNER,
                    "study": V3_PROTOCOL_VERSION,
                    "commit": FROZEN_V3_COMMIT,
                    "manifest_sha256": FROZEN_V3_MANIFEST_SHA256,
                    "protocol_sha256": FROZEN_V3_PROTOCOL_SHA256,
                    "runner_sha256": FROZEN_RUNNER_SHA256,
                    "generation_id": generation_id,
                    "created_utc": utc_now().isoformat(),
                },
            )

            # Link ONLY read-only immutable reference inputs (never mutable outputs/results).
            for sibling in (
                "spx-regime-adaptation-20261221",
                "spx-regime-adaptation-next-20261222",
            ):
                source = repo / "reports/research" / sibling
                if source.exists():
                    (stage / "reports/research" / sibling).symlink_to(
                        source, target_is_directory=True
                    )
            data_source = repo / "data/spx-subminute"
            (stage / "data").mkdir(exist_ok=True)
            if data_source.exists():
                (stage / "data/spx-subminute").symlink_to(
                    data_source, target_is_directory=True
                )

            verify = verify_regime_frozen_checkout(stage, canonical_study=canonical_study)
            if not verify["ok"]:
                raise RuntimeError(
                    "staged frozen checkout failed verification: "
                    + ", ".join(verify["mismatches"])
                )

            if dest.exists():
                backup = dest.parent / f".{dest.name}.prev-{generation_id}"
                os.rename(dest, backup)
                try:
                    os.rename(stage, dest)
                    activated = True
                except Exception:
                    # Roll back immediately to preserve last good generation.
                    if backup.exists() and not dest.exists():
                        os.rename(backup, dest)
                    raise
                _fsync_dir(dest.parent)
                _safe_remove_owned_stage(backup, dest.parent)
                backup = None
            else:
                os.rename(stage, dest)
                activated = True
                _fsync_dir(dest.parent)

            return {
                "dest": str(dest),
                "reused": False,
                "generation_id": generation_id,
                "files": count,
                "verify": verify,
            }
        finally:
            if not activated and stage.exists():
                with contextlib.suppress(Exception):
                    _safe_remove_owned_stage(stage, dest.parent)
            if backup is not None and backup.exists() and not dest.exists():
                with contextlib.suppress(OSError):
                    os.rename(backup, dest)


def _read_fill_aware_marker(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    marker_path = path / FILL_AWARE_SOURCE_MARKER
    if not marker_path.exists() and not marker_path.is_symlink():
        return None, []
    if marker_path.is_symlink() or not marker_path.is_file():
        return None, ["invalid_fill_aware_marker:not_regular_file"]
    try:
        data = read_json(marker_path)
    except Exception:
        return None, ["invalid_fill_aware_marker:corrupt_json"]
    if not isinstance(data, dict):
        return None, ["invalid_fill_aware_marker:not_object"]
    mismatches: list[str] = []
    if data.get("owner") != FILL_AWARE_SOURCE_OWNER:
        mismatches.append("marker_owner")
    if data.get("commit") != FILL_AWARE_COMMIT:
        mismatches.append(f"marker_commit:{data.get('commit')}!={FILL_AWARE_COMMIT}")
    if data.get("config_sha256") != FILL_AWARE_CONFIG_SHA256:
        mismatches.append("marker_config_sha256")
    if data.get("profile_sha256") != FILL_AWARE_PROFILE_SHA256:
        mismatches.append("marker_profile_sha256")
    return data, mismatches


def verify_fill_aware_bundle(repo: Path, bundle_dir: Path) -> dict[str, Any]:
    """Fail-closed verification of a materialized fill-aware v1 tag bundle."""
    mismatches: list[str] = []
    if bundle_dir.is_symlink():
        return {"ok": False, "mismatches": ["bundle_is_symlink"]}
    if not bundle_dir.exists() or not bundle_dir.is_dir():
        return {"ok": False, "mismatches": ["missing_bundle_dir"]}
    if (bundle_dir / ".env").exists() or (bundle_dir / ".env").is_symlink():
        mismatches.append("unexpected_dotenv_in_bundle")

    marker, marker_mismatches = _read_fill_aware_marker(bundle_dir)
    if marker is None:
        mismatches.append("missing_fill_aware_marker")
    mismatches.extend(marker_mismatches)

    config_path = bundle_dir / "configs" / "config.yaml"
    if not config_path.exists() or sha256_file(config_path) != FILL_AWARE_CONFIG_SHA256:
        mismatches.append("config_sha256")
    profile_path = bundle_dir / FILL_AWARE_PROFILE_REL
    if not profile_path.exists() or sha256_file(profile_path) != FILL_AWARE_PROFILE_SHA256:
        mismatches.append("profile_sha256")

    # The CLI and shared modules execute too. Never follow links or allow extra imports.
    src = bundle_dir / "src"
    actual: set[str] = set()
    if src.is_symlink() or not src.is_dir():
        mismatches.append("invalid_source_root")
    else:
        for root, _, files in src.walk():
            for name in files:
                target = root / name
                relative = target.relative_to(bundle_dir).as_posix()
                if target.is_symlink() or not target.is_file():
                    mismatches.append(f"invalid_source:{relative}")
                else:
                    actual.add(relative)

    listing = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", FILL_AWARE_COMMIT, "--", "src"],
        capture_output=True,
        text=True,
        check=False,
    )
    expected = set(listing.stdout.splitlines())
    if listing.returncode != 0 or not expected:
        mismatches.append("missing_fill_aware_git_tree")
    else:
        mismatches.extend(f"unexpected_source:{path}" for path in sorted(actual - expected))
        mismatches.extend(f"missing_source:{path}" for path in sorted(expected - actual))
        for relative in sorted(expected & actual):
            blob = _git_blob_bytes(repo, f"{FILL_AWARE_COMMIT}:{relative}")
            if blob is None or sha256_file(bundle_dir / relative) != hashlib.sha256(blob).hexdigest():
                mismatches.append(f"source_sha256:{relative}")

    return {
        "ok": not mismatches,
        "commit": (marker or {}).get("commit"),
        "expected_commit": FILL_AWARE_COMMIT,
        "mismatches": mismatches,
    }


def materialize_fill_aware_bundle(
    repo: Path,
    dest: Path,
    *,
    allow_replace: bool = False,
) -> int:
    """Safely materialize or reuse the immutable fill-aware v1 source tree from git objects."""
    _validate_dest_path_safety(repo, dest)
    tag_verify = verify_fill_aware_frozen(repo)
    if not tag_verify["ok"]:
        raise RuntimeError(
            "frozen fill-aware tag verification failed: " + ", ".join(tag_verify["mismatches"])
        )

    dest.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dest.parent / f".{dest.name}.lock"
    with file_lock(lock_path, blocking=True):
        if dest.is_symlink():
            raise RuntimeError(f"refusing symlink destination: {dest}")
        if dest.exists():
            if not dest.is_dir():
                raise RuntimeError(f"refusing non-directory destination: {dest}")
            marker, marker_mismatches = _read_fill_aware_marker(dest)
            if marker is None:
                raise RuntimeError(
                    f"refusing to overwrite unowned or unrelated fill-aware dest: {dest}"
                )
            if marker_mismatches:
                raise RuntimeError(
                    "existing fill-aware bundle marker invalid: " + ", ".join(marker_mismatches)
                )
            existing_verify = verify_fill_aware_bundle(repo, dest)
            if not existing_verify["ok"]:
                raise RuntimeError(
                    "existing fill-aware bundle failed verification (refusing overwrite): "
                    + ", ".join(existing_verify["mismatches"])
                )
            if not allow_replace:
                return 0

        paths = [
            "src",
            "configs",
            "docs/research/prereg/spx-fill-aware-v1-profile.json",
            "docs/research/prereg/spx-fill-aware-v1.md",
            "pyproject.toml",
            "uv.lock",
        ]
        generation_id = f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        stage = Path(
            tempfile.mkdtemp(prefix=f".{dest.name}.stage-", dir=str(dest.parent))
        )
        backup: Path | None = None
        activated = False
        try:
            count = _extract_git_paths(repo, FILL_AWARE_COMMIT, paths, stage)
            write_json_atomic(
                stage / FILL_AWARE_SOURCE_MARKER,
                {
                    "owner": FILL_AWARE_SOURCE_OWNER,
                    "tag": FILL_AWARE_TAG,
                    "commit": FILL_AWARE_COMMIT,
                    "config_sha256": FILL_AWARE_CONFIG_SHA256,
                    "profile_sha256": FILL_AWARE_PROFILE_SHA256,
                    "generation_id": generation_id,
                    "created_utc": utc_now().isoformat(),
                },
            )
            verify = verify_fill_aware_bundle(repo, stage)
            if not verify["ok"]:
                raise RuntimeError(
                    "staged fill-aware bundle failed verification: "
                    + ", ".join(verify["mismatches"])
                )
            if dest.exists():
                backup = dest.parent / f".{dest.name}.prev-{generation_id}"
                os.rename(dest, backup)
                try:
                    os.rename(stage, dest)
                    activated = True
                except Exception:
                    if backup.exists() and not dest.exists():
                        os.rename(backup, dest)
                    raise
                _fsync_dir(dest.parent)
                _safe_remove_owned_stage(backup, dest.parent)
                backup = None
            else:
                os.rename(stage, dest)
                activated = True
                _fsync_dir(dest.parent)
            return count
        finally:
            if not activated and stage.exists():
                with contextlib.suppress(Exception):
                    _safe_remove_owned_stage(stage, dest.parent)
            if backup is not None and backup.exists() and not dest.exists():
                with contextlib.suppress(OSError):
                    os.rename(backup, dest)


def trading_sessions(start: dt.date, end: dt.date) -> list[dt.date]:
    from butterfly_guy.core.time_utils import is_trading_day

    if end < start:
        return []
    out = []
    d = start
    while d <= end:
        if is_trading_day(d):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def session_close_utc(session_date: dt.date) -> dt.datetime:
    """Exact scheduled market close in UTC for session_date (DST and half-day aware)."""
    from butterfly_guy.core.time_utils import market_close_time

    close_et = dt.datetime.combine(session_date, market_close_time(session_date), tzinfo=ET)
    return close_et.astimezone(dt.UTC)


def latest_completed_trading_date(reference_utc: dt.datetime) -> dt.date:
    """Most recent trading session whose scheduled ET close is at or before reference_utc."""
    from butterfly_guy.core.time_utils import is_trading_day, previous_trading_day

    now_et = reference_utc.astimezone(ET)
    today_et = now_et.date()
    if is_trading_day(today_et):
        if reference_utc.astimezone(dt.UTC) >= session_close_utc(today_et):
            return today_et
        return previous_trading_day(today_et)
    return previous_trading_day(today_et)


def _archive_verification(archive_dir: Path, session_date: dt.date) -> dict[str, Any]:
    stem = session_date.isoformat()
    zst = archive_dir / f"{stem}.jsonl.zst"
    manifest_path = archive_dir / f"{stem}.manifest.json"
    result: dict[str, Any] = {
        "date": stem,
        "archive_exists": zst.exists(),
        "manifest_exists": manifest_path.exists(),
        "verified": False,
        "reason": None,
        "finalized_at_utc": None,
        "market_close_et": None,
        "dropped_ticks": None,
        "official_close": None,
    }
    if not zst.exists():
        result["reason"] = "absent_archive"
        return result
    if not manifest_path.exists():
        result["reason"] = "missing_manifest"
        return result
    try:
        manifest = read_json(manifest_path)
    except Exception as exc:
        result["reason"] = f"invalid_manifest:{exc}"
        return result
    expected = manifest.get("compressed_sha256")
    actual = sha256_file(zst)
    if expected != actual:
        result["reason"] = "compressed_sha256_mismatch"
        return result
    if manifest.get("schema_version") != "spx_subminute_v1":
        result["reason"] = "schema_version"
        return result
    if manifest.get("session_key") != stem:
        result["reason"] = "session_key"
        return result
    if int(manifest.get("truncated_lines_skipped") or 0) != 0:
        result["reason"] = "truncated_lines"
        return result
    result.update(
        {
            "verified": True,
            "reason": "ok",
            "finalized_at_utc": manifest.get("finalized_at_utc"),
            "market_close_et": manifest.get("market_close_et"),
            "dropped_ticks": manifest.get("dropped_ticks"),
            "official_close": manifest.get("official_close"),
        }
    )
    return result


def _official_close_for(
    session_date: dt.date,
    official_closes: dict[str, Any],
    manifest_row: dict[str, Any] | None,
) -> tuple[bool, float | None, str | None]:
    item = official_closes.get(session_date.isoformat())
    if isinstance(item, dict):
        value = item.get("official_close")
        source = item.get("source")
    elif item is not None:
        value, source = item, "official-closes.json"
    else:
        value = (manifest_row or {}).get("official_close")
        source = "manifest.official_close" if value is not None else None
    if value is None:
        return False, None, None
    return True, float(value), source


def _load_results_with_errors(
    results_dir: Path,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Load latest valid result per session date using parsed UTC timestamps; report corrupt JSONs."""
    latest: dict[str, tuple[dt.datetime, str, dict[str, Any]]] = {}
    corrupt_files: list[str] = []
    if not results_dir.exists():
        return {}, corrupt_files
    epoch_min = dt.datetime.min.replace(tzinfo=dt.UTC)
    for folder in sorted(results_dir.iterdir()):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            try:
                data = read_json(path)
                if not isinstance(data, dict):
                    raise ValueError("result json root is not an object")
            except Exception:
                corrupt_files.append(f"{folder.name}/{path.name}")
                continue
            date = str(data.get("date") or folder.name)
            ts = parse_iso_utc(data.get("evaluated_utc")) or epoch_min
            current = latest.get(date)
            if current is None or (ts, path.name) >= (current[0], current[1]):
                latest[date] = (ts, path.name, data)
    return {d: entry[2] for d, entry in latest.items()}, corrupt_files


def _load_results(results_dir: Path) -> dict[str, dict[str, Any]]:
    results, _corrupt = _load_results_with_errors(results_dir)
    return results


def _ingestion_history(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    rows = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except Exception:
            continue
        if payload.get("event") == "ingestion_run":
            rows.append(payload)
    return rows


def _consecutive_failures(history: list[dict[str, Any]]) -> int:
    count = 0
    for row in reversed(history):
        if row.get("ok"):
            break
        count += 1
    return count


def _last_success(history: list[dict[str, Any]]) -> str | None:
    for row in reversed(history):
        if row.get("ok"):
            return row.get("ended_utc")
    return None


def _report_timestamp_fresh(
    status: dict[str, Any],
    latest_evaluated: str | None,
    *,
    expected_sessions: Iterable[dt.date] | None = None,
    reference_utc: dt.datetime | None = None,
    max_age_hours: float = DEFAULT_REPORT_MAX_AGE_HOURS,
) -> bool:
    checked_dt = parse_iso_utc(status.get("checked_utc"))
    if checked_dt is None:
        return False
    if latest_evaluated is not None:
        eval_dt = parse_iso_utc(latest_evaluated)
        if eval_dt is None or checked_dt < eval_dt:
            return False
    sessions = list(expected_sessions) if expected_sessions is not None else []
    if sessions:
        latest_close = session_close_utc(max(sessions))
        if checked_dt < latest_close:
            return False
    ref = (reference_utc or utc_now()).astimezone(dt.UTC)
    if (ref - checked_dt).total_seconds() > max_age_hours * 3600.0:
        return False
    return True


def _report_fresh(
    status: dict[str, Any],
    results: dict[str, dict[str, Any]],
    latest_evaluated: str | None,
    *,
    expected_sessions: Iterable[dt.date] | None = None,
    missing_eligible_sessions: Iterable[str] | None = None,
    overdue_sessions: Iterable[str] | None = None,
    corrupt_result_files: Iterable[str] | None = None,
    late_close_pending: Iterable[str] | None = None,
    reference_utc: dt.datetime | None = None,
    max_age_hours: float = DEFAULT_REPORT_MAX_AGE_HOURS,
) -> bool:
    """Report is fresh ONLY when timestamp covers latest session/SLA AND no sessions are missing/overdue/corrupt."""
    del results  # kept in signature for backwards compatibility
    if not _report_timestamp_fresh(
        status,
        latest_evaluated,
        expected_sessions=expected_sessions,
        reference_utc=reference_utc,
        max_age_hours=max_age_hours,
    ):
        return False
    if missing_eligible_sessions and list(missing_eligible_sessions):
        return False
    if overdue_sessions and list(overdue_sessions):
        return False
    if corrupt_result_files and list(corrupt_result_files):
        return False
    if late_close_pending and list(late_close_pending):
        return False
    return True


def build_regime_health(
    repo: Path,
    *,
    frozen_checkout: Path,
    end_date: dt.date | None = None,
    today: dt.date | None = None,
    now_utc_dt: dt.datetime | None = None,
    verify: dict[str, Any] | None = None,
    current_run: dict[str, Any] | None = None,
    session_grace_minutes: float = DEFAULT_SESSION_GRACE_MINUTES,
    official_close_grace_hours: float = DEFAULT_OFFICIAL_CLOSE_GRACE_HOURS,
    report_max_age_hours: float = DEFAULT_REPORT_MAX_AGE_HOURS,
) -> dict[str, Any]:
    study = repo / V3_STUDY_REL
    protocol = read_json(study / "protocol.json")
    status_path = study / "status.json"
    status_corrupt = False
    status: dict[str, Any] = {}
    if status_path.exists():
        try:
            loaded_status = read_json(status_path)
            if isinstance(loaded_status, dict):
                status = loaded_status
            else:
                status_corrupt = True
        except Exception:
            status_corrupt = True
    results, corrupt_result_files = _load_results_with_errors(study / "results")
    if status_corrupt:
        corrupt_result_files.append("status.json")
    archive_dir = repo / "data/spx-subminute"
    official_path = study / "official-closes.json"
    official_closes = read_json(official_path) if official_path.exists() else {}
    history = _ingestion_history(study / "daily-ingestion.jsonl")
    if current_run is not None:
        history.append(current_run)
    if verify is None:
        verify = verify_regime_frozen_checkout(frozen_checkout, canonical_study=study)

    start = dt.date.fromisoformat(protocol["cohort_start_date"])
    if now_utc_dt is not None:
        ref_utc = now_utc_dt.astimezone(dt.UTC)
    elif today is not None:
        ref_utc = dt.datetime.combine(today, dt.time(23, 59, 59), tzinfo=ET).astimezone(dt.UTC)
    else:
        ref_utc = utc_now()

    if end_date is not None:
        effective_end = end_date
    elif today is not None:
        effective_end = today
    else:
        effective_end = latest_completed_trading_date(ref_utc)

    sessions = trading_sessions(start, effective_end)
    expected_session_dates = [d.isoformat() for d in sessions]

    archives: dict[str, dict[str, Any]] = {}
    received_archive_sessions: list[str] = []
    verified_archive_sessions: list[str] = []
    evaluated_session_dates: list[str] = []
    evaluated_eligible_dates: list[str] = []
    ineligible_evaluated_dates: list[str] = []
    missing_archive_sessions: list[str] = []
    unevaluated_verified_sessions: list[str] = []
    missing_eligible: list[str] = []
    unresolved: list[str] = []
    overdue: list[str] = []
    missing_closes: list[str] = []
    overdue_closes: list[str] = []
    late_close_pending_reeval: list[str] = []

    grace_delta = dt.timedelta(minutes=session_grace_minutes)
    close_grace_delta = dt.timedelta(hours=official_close_grace_hours)

    for session_date in sessions:
        stem = session_date.isoformat()
        close_utc = session_close_utc(session_date)
        info = _archive_verification(archive_dir, session_date)
        archives[stem] = info

        if info["archive_exists"]:
            received_archive_sessions.append(stem)
        if info["verified"]:
            verified_archive_sessions.append(stem)
        else:
            missing_archive_sessions.append(stem)

        result = results.get(stem)
        if result is not None:
            evaluated_session_dates.append(stem)
            if result.get("in_cohort", True) and result.get("eligible"):
                evaluated_eligible_dates.append(stem)
            else:
                ineligible_evaluated_dates.append(stem)
                missing_eligible.append(stem)
        else:
            missing_eligible.append(stem)
            if info["verified"]:
                unevaluated_verified_sessions.append(stem)

        is_unresolved = bool(
            result
            and (
                str(result.get("outcome_status") or "").startswith("unresolved")
                or result.get("outcome_status") == "unknown"
            )
        )
        if is_unresolved:
            unresolved.append(stem)

        has_close, _value, _source = _official_close_for(session_date, official_closes, info)
        if not has_close:
            missing_closes.append(stem)
            if ref_utc > close_utc + close_grace_delta:
                overdue_closes.append(stem)
        elif result is not None and result.get("official_close") is None:
            # Official close landed after initial evaluation; re-evaluation is still pending.
            late_close_pending_reeval.append(stem)

        session_incomplete = (
            (not info["verified"])
            or (result is None)
            or (not bool(result.get("eligible")))
            or (stem in late_close_pending_reeval)
        )
        if session_incomplete and ref_utc > close_utc + grace_delta:
            overdue.append(stem)

    # Latest evaluated eligible session (using parsed UTC timestamps, never raw string sort).
    latest_evaluated_utc: str | None = None
    latest_eval_dt: dt.datetime | None = None
    for d_str in evaluated_eligible_dates:
        raw_ts = results[d_str].get("evaluated_utc")
        parsed = parse_iso_utc(raw_ts)
        if parsed is not None and (latest_eval_dt is None or parsed >= latest_eval_dt):
            latest_eval_dt = parsed
            latest_evaluated_utc = raw_ts
    last_evaluated = evaluated_eligible_dates[-1] if evaluated_eligible_dates else None

    last_success = _last_success(history)
    consecutive = _consecutive_failures(history)
    latest_errors = next((row.get("errors") or [] for row in reversed(history)), [])
    categories = categorize_errors(latest_errors) if latest_errors else []

    timestamp_fresh = _report_timestamp_fresh(
        status,
        latest_evaluated_utc,
        expected_sessions=sessions,
        reference_utc=ref_utc,
        max_age_hours=report_max_age_hours,
    )
    report_fresh = _report_fresh(
        status,
        results,
        latest_evaluated_utc,
        expected_sessions=sessions,
        missing_eligible_sessions=missing_eligible,
        overdue_sessions=overdue,
        corrupt_result_files=corrupt_result_files,
        late_close_pending=late_close_pending_reeval,
        reference_utc=ref_utc,
        max_age_hours=report_max_age_hours,
    )
    recorder_coverage_ok = len(verified_archive_sessions) == len(sessions)
    pipeline_healthy = bool(
        verify["ok"]
        and recorder_coverage_ok
        and not missing_eligible
        and not overdue
        and not overdue_closes
        and not unresolved
        and not corrupt_result_files
        and not late_close_pending_reeval
        and report_fresh
        and consecutive == 0
    )

    return {
        "study": V3_PROTOCOL_VERSION,
        "checked_utc": ref_utc.isoformat(),
        "frozen_integrity_ok": verify["ok"],
        "frozen_integrity_mismatches": verify["mismatches"],
        "frozen_checkout_head": verify["head"],
        "frozen_checkout_expected_head": verify["expected_head"],
        "cohort_start_date": start.isoformat(),
        "effective_end_date": effective_end.isoformat(),
        "last_successful_ingestion_utc": last_success,
        "last_ingestion_attempt_utc": history[-1].get("ended_utc") if history else None,
        "consecutive_ingestion_failures": consecutive,
        "failure_categories": categories if consecutive or latest_errors else [],
        "last_evaluated_session": last_evaluated,
        "last_evaluated_utc": latest_evaluated_utc,
        # Independent 6-dimension session accounting:
        "expected_sessions": expected_session_dates,
        "expected_eligible_archives": len(sessions),
        "received_archive_sessions": received_archive_sessions,
        "received_archives": len(received_archive_sessions),
        "verified_archive_sessions": verified_archive_sessions,
        "received_verified_archives": len(verified_archive_sessions),
        "evaluated_session_dates": evaluated_session_dates,
        "evaluated_sessions": len(evaluated_session_dates),
        "evaluated_eligible_sessions": evaluated_eligible_dates,
        "ineligible_evaluated_sessions": ineligible_evaluated_dates,
        "missing_archive_sessions": missing_archive_sessions,
        "unevaluated_verified_sessions": unevaluated_verified_sessions,
        "missing_eligible_sessions": missing_eligible,
        "unresolved_sessions": len(unresolved),
        "unresolved_session_dates": unresolved,
        "overdue_sessions": len(overdue),
        "overdue_session_dates": overdue,
        "corrupt_result_files": corrupt_result_files,
        "official_close_available": len(sessions) - len(missing_closes),
        "official_close_expected": len(sessions),
        "missing_official_closes": missing_closes,
        "overdue_official_closes": overdue_closes,
        "late_official_close_pending_reeval": late_close_pending_reeval,
        "settlement_evidence_ok": not missing_closes and not late_close_pending_reeval,
        "recorder_coverage_ok": recorder_coverage_ok,
        "recorder_archives": archives,
        "report_timestamp_fresh": timestamp_fresh,
        "report_fresh": report_fresh,
        "pipeline_healthy": pipeline_healthy,
        "report_checked_utc": status.get("checked_utc"),
        "eligible_sessions": int(status.get("eligible_sessions") or len(evaluated_eligible_dates)),
        "blocking_inputs": status.get("blocking_inputs") or [],
    }


def _fill_aware_pilot_entries(repo: Path) -> list[Any]:
    path = repo / FILL_AWARE_STUDY_REL / "pilot-sessions.json"
    if not path.exists():
        return []
    payload = read_json(path)
    entries = payload.get("sessions") if isinstance(payload, dict) else payload
    return list(entries or [])


def _fill_aware_known_sessions(repo: Path) -> list[str]:
    return sorted(
        str(item["date"] if isinstance(item, dict) else item)
        for item in _fill_aware_pilot_entries(repo)
    )


def _fill_aware_manual_close_from_pilot_sessions(repo: Path) -> set[str]:
    dates: set[str] = set()
    for item in _fill_aware_pilot_entries(repo):
        if isinstance(item, dict) and (
            item.get("disposition") == "manual_close" or item.get("manual_close") is True
        ):
            if item.get("date"):
                dates.add(str(item["date"]))
    return dates


def _fill_aware_evidence_has_manual_close(study: Path, date_str: str) -> bool:
    ev_path = study / f"{date_str}-evidence" / "evidence.redacted.json"
    if not ev_path.is_file():
        return False
    try:
        payload = read_json(ev_path)
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    for trade in payload.get("trades") or ():
        if not isinstance(trade, dict):
            continue
        trade_date = str(trade.get("trade_date") or "")[:10]
        if trade_date != date_str:
            continue
        underlying = trade.get("underlying")
        if underlying and underlying != "SPX":
            continue
        if trade.get("exit_reason") == "manual_close":
            return True
    return False


def classify_fill_aware_disposition(
    *,
    exit_reason: str | None = None,
    manual_intervention: bool = False,
    outcome_status: str | None = None,
) -> str:
    """Registered v1 cohort treatment: manual closes stay, reported separately."""
    if manual_intervention or exit_reason == "manual_close":
        return "manual_close_counted_separately"
    if outcome_status == "unknown":
        return "unresolved"
    if exit_reason:
        return "automated_exit"
    return "no_entry_or_other"


def build_fill_aware_health(
    repo: Path,
    *,
    tag_commit: str | None = None,
    scored_dates: Iterable[str] | None = None,
) -> dict[str, Any]:
    study = repo / FILL_AWARE_STUDY_REL
    known = _fill_aware_known_sessions(repo)
    present: list[str] = []
    unresolved: list[str] = []
    manual_closes: list[str] = list(_fill_aware_manual_close_from_pilot_sessions(repo))
    for date_str in known:
        if scored_dates is None and (study / f"{date_str}-scorecard.md").exists():
            present.append(date_str)
        if _fill_aware_evidence_has_manual_close(study, date_str):
            manual_closes.append(date_str)
        for policy in ("touch_only", "mid_cross_deterministic"):
            result_path = study / f"{date_str}_{policy}" / "result.json"
            if not result_path.is_file():
                continue
            result = read_json(result_path)
            disposition = classify_fill_aware_disposition(
                exit_reason=result.get("exit_reason"),
                manual_intervention=bool(
                    (result.get("metadata") or {}).get("manual_intervention")
                ),
                outcome_status=result.get("outcome_status"),
            )
            if disposition == "unresolved":
                unresolved.append(date_str)
            if disposition == "manual_close_counted_separately":
                manual_closes.append(date_str)
    if scored_dates is not None:
        present = sorted(scored_dates)
    unresolved_dates = sorted(set(unresolved))
    missing = sorted(set(known) - set(present))
    expected_commit = FILL_AWARE_COMMIT
    ok = tag_commit == expected_commit
    return {
        "study": "spx-fill-aware-prereg-v1",
        "checked_utc": utc_now().isoformat(),
        "frozen_integrity_ok": ok,
        "tag_commit": tag_commit,
        "expected_commit": expected_commit,
        "integrity_mismatches": [] if ok else [f"tag_commit:{tag_commit}"],
        "known_pilot_sessions": known,
        "scored_sessions": present,
        "manual_close_sessions": sorted(set(manual_closes)),
        "missing_eligible_sessions": missing,
        "missing_eligible_session_count": len(missing),
        "unresolved_sessions": len(unresolved_dates),
        "unresolved_session_dates": unresolved_dates,
    }


def _epoch_seconds(value: str | None) -> float:
    parsed = parse_iso_utc(value)
    return parsed.timestamp() if parsed is not None else 0.0


def _session_epoch(date_str: str | None) -> float:
    if not date_str:
        return 0.0
    try:
        return session_close_utc(dt.date.fromisoformat(date_str)).timestamp()
    except Exception:
        return 0.0


def prometheus_metrics(health: dict[str, Any]) -> str:
    regime = health.get("regime_v3") or {}
    fill = health.get("fill_aware_v1") or {}
    lines = [
        "# HELP butterfly_spx_research_frozen_integrity_ok Frozen study integrity check (1 ok, 0 failed).",
        "# TYPE butterfly_spx_research_frozen_integrity_ok gauge",
        f'butterfly_spx_research_frozen_integrity_ok{{study="regime_v3"}} {1 if regime.get("frozen_integrity_ok") else 0}',
        f'butterfly_spx_research_frozen_integrity_ok{{study="fill_aware_v1"}} {1 if fill.get("frozen_integrity_ok") else 0}',
        "# HELP butterfly_spx_research_last_successful_ingestion_timestamp_seconds Last successful ingestion time.",
        "# TYPE butterfly_spx_research_last_successful_ingestion_timestamp_seconds gauge",
        f'butterfly_spx_research_last_successful_ingestion_timestamp_seconds{{study="regime_v3"}} {_epoch_seconds(regime.get("last_successful_ingestion_utc")):.0f}',
        "# HELP butterfly_spx_research_last_evaluated_session_timestamp_seconds Last eligible evaluated session date.",
        "# TYPE butterfly_spx_research_last_evaluated_session_timestamp_seconds gauge",
        f'butterfly_spx_research_last_evaluated_session_timestamp_seconds{{study="regime_v3"}} {_session_epoch(regime.get("last_evaluated_session")):.0f}',
        "# HELP butterfly_spx_research_expected_archives_total Expected eligible archived sessions.",
        "# TYPE butterfly_spx_research_expected_archives_total gauge",
        f'butterfly_spx_research_expected_archives_total{{study="regime_v3"}} {regime.get("expected_eligible_archives", 0)}',
        "# HELP butterfly_spx_research_received_archives_total Received archived sessions (before verification).",
        "# TYPE butterfly_spx_research_received_archives_total gauge",
        f'butterfly_spx_research_received_archives_total{{study="regime_v3"}} {regime.get("received_archives", 0)}',
        "# HELP butterfly_spx_research_received_verified_archives_total Verified archived sessions.",
        "# TYPE butterfly_spx_research_received_verified_archives_total gauge",
        f'butterfly_spx_research_received_verified_archives_total{{study="regime_v3"}} {regime.get("received_verified_archives", 0)}',
        "# HELP butterfly_spx_research_evaluated_sessions_total Evaluated expected sessions.",
        "# TYPE butterfly_spx_research_evaluated_sessions_total gauge",
        f'butterfly_spx_research_evaluated_sessions_total{{study="regime_v3"}} {regime.get("evaluated_sessions", 0)}',
        "# HELP butterfly_spx_research_unevaluated_verified_archives_total Verified archives awaiting evaluation.",
        "# TYPE butterfly_spx_research_unevaluated_verified_archives_total gauge",
        f'butterfly_spx_research_unevaluated_verified_archives_total{{study="regime_v3"}} {len(regime.get("unevaluated_verified_sessions") or [])}',
        "# HELP butterfly_spx_research_missing_eligible_sessions_total Eligible sessions without complete evaluation.",
        "# TYPE butterfly_spx_research_missing_eligible_sessions_total gauge",
        f'butterfly_spx_research_missing_eligible_sessions_total{{study="regime_v3"}} {len(regime.get("missing_eligible_sessions") or [])}',
        f'butterfly_spx_research_missing_eligible_sessions_total{{study="fill_aware_v1"}} {fill.get("missing_eligible_session_count", 0)}',
        "# HELP butterfly_spx_research_overdue_sessions_total Expected sessions overdue past close grace window.",
        "# TYPE butterfly_spx_research_overdue_sessions_total gauge",
        f'butterfly_spx_research_overdue_sessions_total{{study="regime_v3"}} {regime.get("overdue_sessions", 0)}',
        "# HELP butterfly_spx_research_unresolved_sessions_total Unresolved prospective sessions.",
        "# TYPE butterfly_spx_research_unresolved_sessions_total gauge",
        f'butterfly_spx_research_unresolved_sessions_total{{study="regime_v3"}} {regime.get("unresolved_sessions", 0)}',
        f'butterfly_spx_research_unresolved_sessions_total{{study="fill_aware_v1"}} {fill.get("unresolved_sessions", 0)}',
        "# HELP butterfly_spx_research_corrupt_result_files_total Corrupt JSON result/status files detected.",
        "# TYPE butterfly_spx_research_corrupt_result_files_total gauge",
        f'butterfly_spx_research_corrupt_result_files_total{{study="regime_v3"}} {len(regime.get("corrupt_result_files") or [])}',
        "# HELP butterfly_spx_research_consecutive_ingestion_failures_total Consecutive failed ingestion runs.",
        "# TYPE butterfly_spx_research_consecutive_ingestion_failures_total gauge",
        f'butterfly_spx_research_consecutive_ingestion_failures_total{{study="regime_v3"}} {regime.get("consecutive_ingestion_failures", 0)}',
        "# HELP butterfly_spx_research_official_close_available Official-close evidence present (1 all expected, 0 missing).",
        "# TYPE butterfly_spx_research_official_close_available gauge",
        f'butterfly_spx_research_official_close_available{{study="regime_v3"}} {1 if regime.get("settlement_evidence_ok") else 0}',
        "# HELP butterfly_spx_research_recorder_coverage_ok Recorder archives complete (1 yes, 0 missing).",
        "# TYPE butterfly_spx_research_recorder_coverage_ok gauge",
        f'butterfly_spx_research_recorder_coverage_ok{{study="regime_v3"}} {1 if regime.get("recorder_coverage_ok") else 0}',
        "# HELP butterfly_spx_research_report_fresh Research report covers expected sessions without staleness or gaps.",
        "# TYPE butterfly_spx_research_report_fresh gauge",
        f'butterfly_spx_research_report_fresh{{study="regime_v3"}} {1 if regime.get("report_fresh") else 0}',
        "# HELP butterfly_spx_research_pipeline_healthy Overall prospective research pipeline health (1 healthy, 0 degraded).",
        "# TYPE butterfly_spx_research_pipeline_healthy gauge",
        f'butterfly_spx_research_pipeline_healthy{{study="regime_v3"}} {1 if regime.get("pipeline_healthy") else 0}',
    ]
    return "\n".join(lines) + "\n"


def write_health(repo: Path, health: dict[str, Any]) -> None:
    root = repo / "reports/research"
    write_json_atomic(root / "research-health.json", health)
    write_text_atomic(root / "spx-prospective-metrics.prom", prometheus_metrics(health))


def build_health(
    repo: Path,
    *,
    frozen_checkout: Path,
    end_date: dt.date | None = None,
    today: dt.date | None = None,
    now_utc_dt: dt.datetime | None = None,
    regime_verify: dict[str, Any] | None = None,
    current_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fill_verified = verify_fill_aware_frozen(repo)
    tag_commit = fill_verified.get("tag_commit")
    health = {
        "checked_utc": (now_utc_dt or utc_now()).astimezone(dt.UTC).isoformat(),
        "regime_v3": build_regime_health(
            repo,
            frozen_checkout=frozen_checkout,
            end_date=end_date,
            today=today,
            now_utc_dt=now_utc_dt,
            verify=regime_verify,
            current_run=current_run,
        ),
        "fill_aware_v1": build_fill_aware_health(
            repo,
            tag_commit=tag_commit,
        ),
    }
    health["fill_aware_v1"]["integrity_mismatches"] = fill_verified.get("mismatches") or []
    health["fill_aware_v1"]["frozen_integrity_ok"] = bool(fill_verified.get("ok"))
    return health


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument(
        "--frozen-checkout",
        default=None,
        help="v3 frozen checkout (default: <repo>/.worktrees/spx-regime-v3-frozen)",
    )
    parser.add_argument(
        "--materialize-to",
        default=None,
        help="safely materialize (or reuse verified) frozen commit at this local path",
    )
    parser.add_argument("--write", action="store_true", help="write health JSON and metrics")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    if args.materialize_to:
        frozen_checkout = Path(args.materialize_to)
        materialize_regime_checkout(repo, frozen_checkout)
    else:
        frozen_checkout = (
            Path(args.frozen_checkout)
            if args.frozen_checkout
            else repo / ".worktrees/spx-regime-v3-frozen"
        )
    health = build_health(
        repo,
        frozen_checkout=frozen_checkout,
    )
    if args.write:
        write_health(repo, health)
    print(json.dumps(health, indent=2, sort_keys=True))
    return 0 if health["regime_v3"]["frozen_integrity_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
