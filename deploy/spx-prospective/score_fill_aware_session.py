#!/usr/bin/env python3
"""Read-only post-close scoring helper for SPX fill-aware v1 sessions.

Syncs closeout evidence and the live entry chain journal read-only from Helios
(unless --skip-sync), executes the frozen prereg/spx-fill-aware-v1 simulator
for both touch_only (T) and mid_cross_deterministic (M), runs entry-selection
parity, and prints a structured JSON summary to stdout.

Never modifies pilot-sessions.json, frozen study code, or Helios files.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

import structlog

DEPLOY_DIR = Path(__file__).resolve().parent
REPO_DEFAULT = DEPLOY_DIR.parents[1]
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))
SRC_DIR = REPO_DEFAULT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import research_health as health  # noqa: E402
import run_fill_aware as fa_runner  # noqa: E402

from butterfly_guy.reports.trade_accounting import posted_trade_accounting  # noqa: E402
from butterfly_guy.research import entry_parity  # noqa: E402

FILL_POLICIES: tuple[tuple[str, str], ...] = (
    ("T", "touch_only"),
    ("M", "mid_cross_deterministic"),
)
REMOTE_RELEASES_ROOT = "/opt/butterflyguy-releases"
REMOTE_ENTRY_JOURNAL_DIR = "/opt/butterflyguy/data/chains-live/SPX/entry"
EVIDENCE_REQUIRED_FILES: tuple[str, ...] = (
    "evidence.redacted.json",
    "manifest.json",
)
EVIDENCE_OPTIONAL_FILES: tuple[str, ...] = ("paired-report.md",)
RELEASE_REQUIRED_FILES: tuple[str, ...] = ("closeout.log",)
RELEASE_OPTIONAL_FILES: tuple[str, ...] = ("pricing-report.txt",)
FROZEN_RUN_REQUIRED_FILES: tuple[str, ...] = (
    "result.json",
    "provenance.json",
    "run_metadata.json",
    "event_ledger.jsonl",
)
EVIDENCE_VERSIONS_DIRNAME = ".evidence-versions"
_HOST_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]*(?:@[A-Za-z0-9._][A-Za-z0-9._-]*)?$")

_REMOTE_INSPECT_SCRIPT = r"""
set -eu
DATE="$1"
COMPACT="$2"
for d in /opt/butterflyguy-releases/spx-live-"$COMPACT"-*; do
  [ ! -L "$d" ] && [ -d "$d" ] || continue
  printf 'RELEASE=%s\n' "$d"
  if [ ! -L "$d/ACTIVATED" ] && [ -e "$d/ACTIVATED" ]; then
    printf 'ACTIVATED=1\n'
  else
    printf 'ACTIVATED=0\n'
  fi
  if [ ! -L "$d/STOPPED" ] && [ -e "$d/STOPPED" ]; then
    printf 'STOPPED=1\n'
  else
    printf 'STOPPED=0\n'
  fi
  if [ ! -L "$d/session.env" ] && [ -f "$d/session.env" ]; then
    printf 'SESSION_ENV_START\n'
    cat "$d/session.env"
    printf '\nSESSION_ENV_END\n'
  fi
  for ev in "$d"/evidence-*; do
    [ ! -L "$ev" ] && [ -d "$ev" ] || continue
    if [ ! -L "$ev/evidence.redacted.json" ] && [ -f "$ev/evidence.redacted.json" ] \
       && [ ! -L "$ev/manifest.json" ] && [ -f "$ev/manifest.json" ]; then
      printf 'EVIDENCE_DIR=%s\n' "$ev"
      if [ ! -L "$ev/paired-report.md" ] && [ -f "$ev/paired-report.md" ]; then
        printf 'EVIDENCE_OPT_FILE=%s/paired-report.md\n' "$ev"
      fi
    fi
  done
  for f in pricing-report.txt closeout.log; do
    if [ ! -L "$d/$f" ] && [ -f "$d/$f" ]; then
      printf 'REL_FILE=%s\n' "$f"
    fi
  done
  printf 'RELEASE_END\n'
done
j="/opt/butterflyguy/data/chains-live/SPX/entry/$DATE.jsonl"
if [ ! -L "$j" ] && [ -f "$j" ]; then
  printf 'ENTRY_JOURNAL=%s\n' "$j"
fi
""".lstrip()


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


def _validate_date(date_str: str) -> dt.date:
    try:
        parsed = dt.date.fromisoformat(date_str)
    except ValueError as exc:
        raise ValueError(f"invalid --date (expected YYYY-MM-DD): {date_str!r}") from exc
    if parsed.isoformat() != date_str:
        raise ValueError(f"invalid --date (expected canonical YYYY-MM-DD): {date_str!r}")
    return parsed


def _validate_host(host: str) -> str:
    if not isinstance(host, str) or not host or host.startswith("-"):
        raise ValueError(f"invalid SSH host: {host!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in host):
        raise ValueError(f"invalid SSH host (whitespace/control characters): {host!r}")
    if not _HOST_RE.match(host):
        raise ValueError(f"invalid SSH host: {host!r}")
    return host


def _has_unsafe_path_chars(path: str) -> bool:
    return not path or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in path)


def _validate_remote_release_path(path: str, compact: str) -> str:
    if _has_unsafe_path_chars(path):
        raise RuntimeError(f"unsafe remote release path: {path!r}")
    posix = PurePosixPath(path)
    prefix = f"spx-live-{compact}-"
    if (
        str(posix) != path
        or ".." in posix.parts
        or str(posix.parent) != REMOTE_RELEASES_ROOT
        or not posix.name.startswith(prefix)
        or len(posix.name) <= len(prefix)
    ):
        raise RuntimeError(
            f"remote release path outside expected root {REMOTE_RELEASES_ROOT}/{prefix}*: {path!r}"
        )
    return path


def _validate_remote_evidence_dir(ev_path: str, release_path: str) -> str:
    if _has_unsafe_path_chars(ev_path):
        raise RuntimeError(f"unsafe remote evidence path: {ev_path!r}")
    posix = PurePosixPath(ev_path)
    if (
        str(posix) != ev_path
        or ".." in posix.parts
        or str(posix.parent) != release_path
        or not posix.name.startswith("evidence-")
        or len(posix.name) <= len("evidence-")
    ):
        raise RuntimeError(
            f"remote evidence dir must be a direct evidence-* child of {release_path}: {ev_path!r}"
        )
    return ev_path


def _validate_remote_evidence_opt_file(file_path: str, valid_ev_dirs: set[str]) -> str:
    if _has_unsafe_path_chars(file_path):
        raise RuntimeError(f"unsafe remote optional evidence file path: {file_path!r}")
    posix = PurePosixPath(file_path)
    if (
        str(posix) != file_path
        or ".." in posix.parts
        or str(posix.parent) not in valid_ev_dirs
        or posix.name not in EVIDENCE_OPTIONAL_FILES
    ):
        raise RuntimeError(f"unexpected remote optional evidence file path: {file_path!r}")
    return file_path


def _validate_remote_entry_journal(journal_path: str, date_str: str) -> str:
    expected = f"{REMOTE_ENTRY_JOURNAL_DIR}/{date_str}.jsonl"
    if journal_path != expected:
        raise RuntimeError(
            f"unexpected remote entry journal path: {journal_path!r} (expected {expected!r})"
        )
    return journal_path


def _format_strike(value: float | int | str) -> str:
    num = float(value)
    return f"{int(round(num))}" if abs(num - round(num)) < 1e-6 else f"{num:g}"


def parse_session_env(text: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        env[key] = val
    return env


def _parse_remote_inspection(stdout: str) -> tuple[list[dict[str, Any]], str | None]:
    releases: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_env = False
    env_lines: list[str] = []
    entry_journal: str | None = None

    for line in stdout.splitlines():
        if in_env:
            if line == "SESSION_ENV_END":
                if current is not None:
                    current["session_env"] = parse_session_env("\n".join(env_lines))
                env_lines = []
                in_env = False
            else:
                env_lines.append(line)
            continue

        if line.startswith("RELEASE="):
            current = {
                "release": line.split("=", 1)[1],
                "activated": False,
                "stopped": False,
                "session_env": {},
                "evidence_dirs": [],
                "evidence_opt_files": [],
                "rel_files": [],
            }
        elif line == "RELEASE_END":
            if current is not None:
                releases.append(current)
                current = None
        elif line == "SESSION_ENV_START":
            in_env = True
            env_lines = []
        elif line.startswith("ACTIVATED=") and current is not None:
            current["activated"] = line.split("=", 1)[1] == "1"
        elif line.startswith("STOPPED=") and current is not None:
            current["stopped"] = line.split("=", 1)[1] == "1"
        elif line.startswith("EVIDENCE_DIR=") and current is not None:
            current["evidence_dirs"].append(line.split("=", 1)[1])
        elif line.startswith("EVIDENCE_OPT_FILE=") and current is not None:
            current["evidence_opt_files"].append(line.split("=", 1)[1])
        elif line.startswith("REL_FILE=") and current is not None:
            current["rel_files"].append(line.split("=", 1)[1])
        elif line.startswith("ENTRY_JOURNAL="):
            entry_journal = line.split("=", 1)[1]

    return releases, entry_journal


def inspect_remote_release(
    host: str,
    date_str: str,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Locate and validate a stopped, activated, OBSERVE=0 SPX live release via read-only SSH."""
    _validate_host(host)
    parsed_date = _validate_date(date_str)
    compact = parsed_date.strftime("%Y%m%d")
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        "--",
        host,
        "sh",
        "-s",
        "--",
        date_str,
        compact,
    ]
    proc = run_cmd(
        cmd,
        input=_REMOTE_INSPECT_SCRIPT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"read-only SSH inspection failed ({proc.returncode}): {detail}")

    releases, entry_journal = _parse_remote_inspection(proc.stdout)
    if entry_journal is not None:
        entry_journal = _validate_remote_entry_journal(entry_journal, date_str)

    allowed_rel_files = set(RELEASE_REQUIRED_FILES) | set(RELEASE_OPTIONAL_FILES)
    for rel_item in releases:
        rel_path = _validate_remote_release_path(rel_item["release"], compact)
        rel_item["release"] = rel_path
        valid_ev = [
            _validate_remote_evidence_dir(ev, rel_path)
            for ev in rel_item["evidence_dirs"]
        ]
        rel_item["evidence_dirs"] = valid_ev
        valid_ev_set = set(valid_ev)
        rel_item["evidence_opt_files"] = [
            _validate_remote_evidence_opt_file(fp, valid_ev_set)
            for fp in rel_item["evidence_opt_files"]
        ]
        for rf in rel_item["rel_files"]:
            if rf not in allowed_rel_files:
                raise RuntimeError(f"unexpected remote release file {rf!r} in {rel_path}")

    if not releases:
        raise RuntimeError(
            f"no release found matching {REMOTE_RELEASES_ROOT}/spx-live-{compact}-* on {host}"
        )

    candidates = [r for r in releases if r["activated"]]
    if not candidates:
        names = ", ".join(r["release"] for r in releases)
        raise RuntimeError(f"release(s) for {date_str} not ACTIVATED: {names}")
    if len(candidates) > 1:
        names = ", ".join(r["release"] for r in candidates)
        raise RuntimeError(f"multiple ACTIVATED releases found for {date_str}: {names}")

    rel = candidates[0]
    if not rel["stopped"]:
        raise RuntimeError(f"release {rel['release']} is missing STOPPED marker")

    sess_env = rel["session_env"]
    env_date = sess_env.get("DATE")
    if not env_date:
        raise RuntimeError(f"release {rel['release']} session.env is missing required DATE")
    if env_date != date_str:
        raise RuntimeError(
            f"release {rel['release']} session.env DATE={env_date!r} != {date_str!r}"
        )
    observe_val = sess_env.get("OBSERVE") or "0"
    if observe_val != "0":
        raise RuntimeError(
            f"release {rel['release']} does not have OBSERVE=0 in session.env "
            f"(got OBSERVE={observe_val!r})"
        )
    rehearsal_val = sess_env.get("REHEARSAL") or "0"
    if rehearsal_val == "1":
        raise RuntimeError(f"release {rel['release']} is a REHEARSAL=1 session")
    if rehearsal_val != "0":
        raise RuntimeError(
            f"release {rel['release']} has invalid REHEARSAL={rehearsal_val!r} in session.env"
        )

    evidence_dirs = sorted(rel["evidence_dirs"])
    if not evidence_dirs:
        raise RuntimeError(
            f"release {rel['release']} has no evidence-* directory with "
            "evidence.redacted.json and manifest.json"
        )
    missing_rel_files = [f for f in RELEASE_REQUIRED_FILES if f not in rel["rel_files"]]
    if missing_rel_files:
        raise RuntimeError(
            f"release {rel['release']} missing required file(s): {', '.join(missing_rel_files)}"
        )

    return {
        "release": rel["release"],
        "evidence_remote_dir": evidence_dirs[-1],
        "evidence_remote_dirs": list(reversed(evidence_dirs)),
        "evidence_opt_files": sorted(rel["evidence_opt_files"]),
        "rel_files": sorted(rel["rel_files"]),
        "entry_journal_remote": entry_journal,
        "session_env": sess_env,
    }


def verify_evidence_sha256(
    evidence_dir: Path,
    *,
    date_str: str | None = None,
    require_session: bool = False,
) -> dict[str, str]:
    """Verify evidence.redacted.json SHA-256 (and optional session binding) vs manifest.json."""
    if evidence_dir.is_symlink():
        raise RuntimeError(f"refusing symlink evidence directory: {evidence_dir}")
    ev_path = evidence_dir / "evidence.redacted.json"
    manifest_path = evidence_dir / "manifest.json"
    if ev_path.is_symlink():
        raise RuntimeError(f"refusing symlink evidence file: {ev_path}")
    if manifest_path.is_symlink():
        raise RuntimeError(f"refusing symlink evidence manifest: {manifest_path}")
    if not ev_path.is_file():
        raise FileNotFoundError(f"missing evidence file: {ev_path}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"missing evidence manifest: {manifest_path}")
    try:
        manifest = health.read_json(manifest_path)
    except Exception as exc:
        raise RuntimeError(f"invalid JSON in evidence manifest {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise RuntimeError(f"evidence manifest {manifest_path} is not a JSON object")
    expected = (manifest.get("files") or {}).get("evidence.redacted.json")
    if not expected:
        raise RuntimeError(
            f"manifest {manifest_path} missing files['evidence.redacted.json'] SHA-256"
        )
    actual = health.sha256_file(ev_path)
    if actual != expected:
        raise RuntimeError(
            f"evidence.redacted.json SHA-256 mismatch: expected={expected}, actual={actual}"
        )

    if date_str is not None:
        m_session = manifest.get("session")
        if require_session or m_session is not None:
            if str(m_session) != date_str:
                raise RuntimeError(
                    f"manifest.json session {m_session!r} != expected {date_str!r}"
                )
        try:
            ev_doc = health.read_json(ev_path)
        except Exception as exc:
            raise RuntimeError(f"invalid JSON in evidence file {ev_path}: {exc}") from exc
        if not isinstance(ev_doc, dict):
            raise RuntimeError(f"evidence file {ev_path} is not a JSON object")
        e_session = ev_doc.get("session")
        if require_session or e_session is not None:
            if str(e_session) != date_str:
                raise RuntimeError(
                    f"evidence.redacted.json session {e_session!r} != expected {date_str!r}"
                )

    return {"expected_sha256": str(expected), "actual_sha256": actual}


def verify_entry_journal_date(journal_path: Path, date_str: str) -> int:
    """Validate non-empty JSONL entry journal rows match date_str; returns row count."""
    if journal_path.is_symlink():
        raise RuntimeError(f"refusing symlink entry journal: {journal_path}")
    lines = [
        ln.strip()
        for ln in journal_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    for idx, line in enumerate(lines, start=1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"invalid JSON in entry journal {journal_path} line {idx}: {exc}"
            ) from exc
        if not isinstance(row, dict):
            raise RuntimeError(f"entry journal {journal_path} line {idx} is not a JSON object")
        checked_any_date = False
        for key in ("expiration", "trade_date", "date"):
            if row.get(key) is not None:
                checked_any_date = True
                val_date = str(row[key])[:10]
                if val_date != date_str:
                    raise RuntimeError(
                        f"entry journal {journal_path} line {idx} "
                        f"{key} date {val_date!r} != {date_str!r}"
                    )
        if row.get("ts") is not None:
            checked_any_date = True
            ts_dt = health.parse_iso_utc(str(row["ts"]))
            if ts_dt is None:
                raise RuntimeError(
                    f"entry journal {journal_path} line {idx} has invalid ts {row['ts']!r}"
                )
            ts_date = ts_dt.astimezone(health.ET).date().isoformat()
            if ts_date != date_str:
                raise RuntimeError(
                    f"entry journal {journal_path} line {idx} ts date {ts_date!r} != {date_str!r}"
                )
        if not checked_any_date:
            raise RuntimeError(
                f"entry journal {journal_path} line {idx} missing expiration/date/ts field"
            )
    return len(lines)


_verify_entry_journal = verify_entry_journal_date


def _inspect_evidence_pointer(out_dir: Path, date_str: str) -> tuple[str, Path | None]:
    """Classify <out>/<date>-evidence pointer and reject external/unsafe symlinks."""
    out_resolved = out_dir.resolve()
    versions_root = out_resolved / EVIDENCE_VERSIONS_DIRNAME
    if versions_root.is_symlink():
        raise RuntimeError(f"refusing symlink evidence versions root: {versions_root}")
    date_versions = versions_root / date_str
    if date_versions.is_symlink():
        raise RuntimeError(f"refusing symlink evidence date versions directory: {date_versions}")
    expected_parent = date_versions.resolve()
    evidence_link = out_resolved / f"{date_str}-evidence"

    if evidence_link.is_symlink():
        resolved = evidence_link.resolve()
        if resolved.parent != expected_parent or resolved == expected_parent:
            raise RuntimeError(
                f"refusing external symlink evidence directory: {evidence_link} -> {resolved}"
            )
        if not resolved.is_dir():
            raise RuntimeError(
                f"refusing broken symlink evidence directory: {evidence_link} -> {resolved}"
            )
        return "managed_symlink", resolved

    if evidence_link.exists():
        if evidence_link.is_dir():
            return "legacy_dir", evidence_link.resolve()
        raise RuntimeError(f"refusing non-directory evidence path: {evidence_link}")

    return "absent", None


def _resolve_evidence_dir_once(evidence_dir: Path, date_str: str) -> Path:
    """Resolve an evidence directory pointer ONCE; allow real dir or managed version symlink."""
    if evidence_dir.is_symlink():
        out_resolved = evidence_dir.parent.resolve()
        versions_root = out_resolved / EVIDENCE_VERSIONS_DIRNAME
        if versions_root.is_symlink():
            raise RuntimeError(f"refusing symlink evidence versions root: {versions_root}")
        date_versions = versions_root / date_str
        if date_versions.is_symlink():
            raise RuntimeError(
                f"refusing symlink evidence date versions directory: {date_versions}"
            )
        expected_parent = date_versions.resolve()
        resolved = evidence_dir.resolve()
        if resolved.parent != expected_parent or resolved == expected_parent:
            raise RuntimeError(
                f"refusing external symlink evidence directory: {evidence_dir} -> {resolved}"
            )
        if not resolved.is_dir():
            raise RuntimeError(
                f"refusing broken symlink evidence directory: {evidence_dir} -> {resolved}"
            )
        return resolved

    if not evidence_dir.exists():
        raise FileNotFoundError(f"missing evidence directory: {evidence_dir}")
    if not evidence_dir.is_dir():
        raise RuntimeError(f"evidence path is not a directory: {evidence_dir}")
    return evidence_dir.resolve()


def verify_local_evidence_bundle(
    evidence_dir: Path,
    date_str: str,
    *,
    require_journal_if_traded: bool = True,
) -> dict[str, Any]:
    """Fail-closed verification of a local evidence bundle (used by --skip-sync and --dry-run)."""
    resolved_dir = _resolve_evidence_dir_once(evidence_dir, date_str)
    sha_info = verify_evidence_sha256(resolved_dir, date_str=date_str, require_session=True)

    rm_path = resolved_dir / "retrieval-manifest.json"
    if rm_path.is_symlink():
        raise RuntimeError(f"refusing symlink retrieval-manifest.json: {rm_path}")
    rm_verified = False
    rm_files_map: dict[str, Any] = {}
    if rm_path.exists():
        if not rm_path.is_file():
            raise RuntimeError(f"retrieval-manifest.json is not a regular file: {rm_path}")
        try:
            rm_doc = health.read_json(rm_path)
        except Exception as exc:
            raise RuntimeError(f"invalid JSON in {rm_path}: {exc}") from exc
        if not isinstance(rm_doc, dict):
            raise RuntimeError(f"retrieval-manifest.json is not a JSON object: {rm_path}")
        rm_session = rm_doc.get("session")
        if str(rm_session) != date_str:
            raise RuntimeError(
                f"retrieval-manifest.json session {rm_session!r} != expected {date_str!r}"
            )
        files_map = rm_doc.get("files")
        if not isinstance(files_map, dict):
            raise RuntimeError(f"retrieval-manifest.json missing files mapping: {rm_path}")
        for fname, expected_sha in sorted(files_map.items()):
            if (
                not isinstance(fname, str)
                or fname in {"", ".", ".."}
                or Path(fname).name != fname
            ):
                raise RuntimeError(
                    f"unsafe filename in retrieval-manifest.json ({rm_path}): {fname!r}"
                )
            if not isinstance(expected_sha, str) or not expected_sha.strip():
                raise RuntimeError(
                    f"invalid SHA-256 for {fname!r} in retrieval-manifest.json ({rm_path})"
                )
            fpath = resolved_dir / fname
            if fpath.is_symlink():
                raise RuntimeError(f"refusing symlink file listed in retrieval manifest: {fpath}")
            if not fpath.is_file():
                raise RuntimeError(
                    f"missing file listed in retrieval-manifest.json: {fpath}"
                )
            actual_sha = health.sha256_file(fpath)
            if actual_sha != expected_sha:
                raise RuntimeError(
                    f"retrieval-manifest.json SHA-256 mismatch for {fname}: "
                    f"expected={expected_sha}, actual={actual_sha}"
                )
        rm_files_map = files_map
        rm_verified = True

    live_summary = summarize_live_evidence(resolved_dir / "evidence.redacted.json", date_str)

    journal_name = f"entry-{date_str}.jsonl"
    journal_path = resolved_dir / journal_name
    if journal_path.is_symlink():
        raise RuntimeError(f"refusing symlink entry journal: {journal_path}")
    if journal_path.is_file():
        if rm_verified and journal_name not in rm_files_map:
            raise RuntimeError(
                f"retrieval-manifest.json missing required hash for {journal_name}: {rm_path}"
            )
        row_count = verify_entry_journal_date(journal_path, date_str)
        if require_journal_if_traded and live_summary["traded"] and row_count == 0:
            raise RuntimeError(f"empty entry journal: {journal_path}")
    elif require_journal_if_traded and live_summary["traded"]:
        raise FileNotFoundError(f"missing entry journal: {journal_path}")

    return {
        "resolved_dir": resolved_dir,
        "expected_sha256": sha_info["expected_sha256"],
        "evidence_sha256": sha_info["actual_sha256"],
        "retrieval_manifest_verified": rm_verified,
        "live_summary": live_summary,
    }


def _scp_file(
    host: str,
    remote_path: str,
    dest: Path,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    proc = run_cmd(
        [
            "scp",
            "-p",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            "--",
            f"{host}:{remote_path}",
            str(dest),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"read-only scp failed for {host}:{remote_path} ({proc.returncode}): {detail}"
        )


def _publish_versioned_evidence(
    stage: Path,
    out_dir: Path,
    date_str: str,
    *,
    lock_path: Path,
    replace_fn: Callable[[Path | str, Path | str], None] = os.replace,
) -> tuple[str, Path]:
    """Publish staged evidence under .evidence-versions/<date>/<ver> via atomic symlink."""
    with health.file_lock(lock_path, blocking=True):
        state, _existing = _inspect_evidence_pointer(out_dir, date_str)
        if state == "legacy_dir":
            raise RuntimeError(
                f"refusing to overwrite legacy non-versioned evidence directory "
                f"{out_dir / f'{date_str}-evidence'}; preserve/migrate it before re-syncing"
            )

        versions_dir = out_dir / EVIDENCE_VERSIONS_DIRNAME / date_str
        versions_dir.mkdir(parents=True, exist_ok=True)
        version_id = f"{health.utc_now().strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
        version_dir = versions_dir / version_id
        os.rename(stage, version_dir)
        health._fsync_dir(versions_dir)

        rel_target = Path(EVIDENCE_VERSIONS_DIRNAME) / date_str / version_id
        evidence_link = out_dir / f"{date_str}-evidence"
        tmp_link = out_dir / f".{date_str}-evidence.link-{uuid.uuid4().hex[:8]}"
        try:
            os.symlink(str(rel_target), tmp_link)
            replace_fn(tmp_link, evidence_link)
            health._fsync_dir(out_dir)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_link.unlink(missing_ok=True)
            raise
        return version_id, version_dir


def sync_session_evidence(
    host: str,
    date_str: str,
    out_dir: Path,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    replace_fn: Callable[[Path | str, Path | str], None] = os.replace,
) -> dict[str, Any]:
    """Read-only copy of Helios closeout evidence + entry journal into versioned storage."""
    _validate_host(host)
    _validate_date(date_str)
    if out_dir.is_symlink():
        raise RuntimeError(f"refusing symlink output directory: {out_dir}")
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    evidence_link = out_dir / f"{date_str}-evidence"

    # Fail fast before contacting Helios on external symlinks or legacy real directories.
    pre_state, _ = _inspect_evidence_pointer(out_dir, date_str)
    if pre_state == "legacy_dir":
        raise RuntimeError(
            f"refusing to overwrite legacy non-versioned evidence directory {evidence_link}; "
            "preserve/migrate it before re-syncing"
        )

    remote = inspect_remote_release(host, date_str, run_cmd=run_cmd)
    ev_candidates = remote.get("evidence_remote_dirs") or [remote["evidence_remote_dir"]]
    ev_opt_set = set(remote.get("evidence_opt_files") or ())
    rel_file_set = set(remote.get("rel_files") or ())

    with tempfile.TemporaryDirectory(dir=out_dir, prefix=f".{date_str}-evidence-stage-") as tmp:
        tmp_root = Path(tmp)
        selected_ev_dir: str | None = None
        selected_stage: Path | None = None
        sha_check: dict[str, str] | None = None
        live_summary: dict[str, Any] | None = None
        candidate_errors: list[str] = []

        for idx, cand_ev_dir in enumerate(ev_candidates):
            cand_stage = tmp_root / f"cand-{idx}"
            cand_stage.mkdir(mode=0o755)
            cand_stage.chmod(0o755)
            try:
                for name in EVIDENCE_REQUIRED_FILES:
                    _scp_file(host, f"{cand_ev_dir}/{name}", cand_stage / name, run_cmd=run_cmd)
                cand_sha = verify_evidence_sha256(
                    cand_stage, date_str=date_str, require_session=True
                )
                cand_summary = summarize_live_evidence(
                    cand_stage / "evidence.redacted.json", date_str
                )
            except Exception as exc:
                candidate_errors.append(f"{cand_ev_dir}: {exc}")
                continue
            selected_ev_dir = cand_ev_dir
            selected_stage = cand_stage
            sha_check = cand_sha
            live_summary = cand_summary
            break

        if (
            selected_ev_dir is None
            or selected_stage is None
            or sha_check is None
            or live_summary is None
        ):
            raise RuntimeError(
                "no valid remote evidence export found: " + "; ".join(candidate_errors)
            )

        downloaded_names: list[str] = list(EVIDENCE_REQUIRED_FILES)
        missing_optional_files: list[str] = []
        optional_transfer_failures: dict[str, str] = {}

        # Optional files inside selected evidence directory (non-fatal on SCP failure).
        for opt_name in EVIDENCE_OPTIONAL_FILES:
            opt_remote = f"{selected_ev_dir}/{opt_name}"
            if opt_remote in ev_opt_set:
                opt_dest = selected_stage / opt_name
                try:
                    _scp_file(host, opt_remote, opt_dest, run_cmd=run_cmd)
                except (RuntimeError, subprocess.TimeoutExpired) as exc:
                    with contextlib.suppress(OSError):
                        opt_dest.unlink(missing_ok=True)
                    optional_transfer_failures[opt_name] = str(exc)
                    missing_optional_files.append(opt_name)
                else:
                    downloaded_names.append(opt_name)
            else:
                missing_optional_files.append(opt_name)

        # Required files in release root (fail closed).
        for req_name in RELEASE_REQUIRED_FILES:
            _scp_file(
                host,
                f"{remote['release']}/{req_name}",
                selected_stage / req_name,
                run_cmd=run_cmd,
            )
            downloaded_names.append(req_name)

        # Optional files in release root (non-fatal on SCP failure).
        for opt_name in RELEASE_OPTIONAL_FILES:
            if opt_name in rel_file_set:
                opt_dest = selected_stage / opt_name
                try:
                    _scp_file(
                        host,
                        f"{remote['release']}/{opt_name}",
                        opt_dest,
                        run_cmd=run_cmd,
                    )
                except (RuntimeError, subprocess.TimeoutExpired) as exc:
                    with contextlib.suppress(OSError):
                        opt_dest.unlink(missing_ok=True)
                    optional_transfer_failures[opt_name] = str(exc)
                    missing_optional_files.append(opt_name)
                else:
                    downloaded_names.append(opt_name)
            else:
                missing_optional_files.append(opt_name)

        # Entry journal: required if live traded; optional on confirmed no-entry days.
        entry_remote = remote.get("entry_journal_remote")
        entry_local_name = f"entry-{date_str}.jsonl"
        if entry_remote is None:
            if live_summary["traded"]:
                raise RuntimeError(
                    f"entry journal missing on {host} for traded session {date_str}: "
                    f"{REMOTE_ENTRY_JOURNAL_DIR}/{date_str}.jsonl"
                )
        else:
            entry_dest = selected_stage / entry_local_name
            _scp_file(host, entry_remote, entry_dest, run_cmd=run_cmd)
            row_count = verify_entry_journal_date(entry_dest, date_str)
            if live_summary["traded"] and row_count == 0:
                raise RuntimeError(
                    f"entry journal is empty on {host} for traded session {date_str}: "
                    f"{entry_remote}"
                )
            downloaded_names.append(entry_local_name)

        file_hashes = {
            local_name: health.sha256_file(selected_stage / local_name)
            for local_name in sorted(downloaded_names)
        }
        missing_optional_files.sort()

        retrieval_manifest = {
            "entry_journal": entry_remote,
            "evidence_remote_dir": selected_ev_dir,
            "files": file_hashes,
            "missing_optional_files": missing_optional_files,
            "optional_transfer_failures": optional_transfer_failures,
            "release": remote["release"],
            "retrieved_at_utc": health.utc_now().replace(microsecond=0).isoformat(),
            "session": date_str,
            "source": f"{host} read-only copy; no Helios files modified",
        }
        health.write_json_atomic(selected_stage / "retrieval-manifest.json", retrieval_manifest)
        health._fsync_dir(selected_stage)

        version_id, version_dir = _publish_versioned_evidence(
            selected_stage,
            out_dir,
            date_str,
            lock_path=out_dir / ".score-evidence.lock",
            replace_fn=replace_fn,
        )

    return {
        "synced": True,
        "evidence_dir": str(evidence_link),
        "version_id": version_id,
        "version_dir": str(version_dir),
        "release": remote["release"],
        "evidence_remote_dir": selected_ev_dir,
        "evidence_sha256": sha_check["actual_sha256"],
        "missing_optional_files": missing_optional_files,
        "optional_transfer_failures": optional_transfer_failures,
        "retrieval_manifest_path": str(version_dir / "retrieval-manifest.json"),
    }


def verify_reusable_frozen_run(
    run_dir: Path,
    *,
    date_str: str,
    policy: str,
    subminute_dir: Path,
    repo: Path | None = None,
    expected_engine_sha256: str | None = None,
) -> dict[str, Any]:
    """Fail-closed provenance verification for --skip-existing reuse of a frozen v1 run."""
    expected_run_id = f"{date_str}_{policy}"
    expected_scenario_id = f"prereg_v1_{policy}"

    if expected_engine_sha256 is None:
        if repo is None:
            raise RuntimeError(
                "verify_reusable_frozen_run requires repo or expected_engine_sha256"
            )
        expected_engine_sha256 = fa_runner.expected_frozen_engine_sha256(repo)
    if not isinstance(expected_engine_sha256, str) or not expected_engine_sha256.strip():
        raise RuntimeError("expected_engine_sha256 must be a non-empty string")

    if run_dir.is_symlink():
        raise RuntimeError(f"refusing to reuse symlink run directory: {run_dir}")
    if not run_dir.exists() or not run_dir.is_dir():
        raise RuntimeError(f"run directory does not exist or is not a directory: {run_dir}")

    for name in FROZEN_RUN_REQUIRED_FILES:
        path = run_dir / name
        if path.is_symlink():
            raise RuntimeError(f"refusing to reuse symlink artifact in {run_dir}: {name}")
        if not path.is_file():
            raise RuntimeError(
                f"refusing --skip-existing on {run_dir}: missing required artifact {name}"
            )

    result_path = run_dir / "result.json"
    prov_path = run_dir / "provenance.json"
    meta_path = run_dir / "run_metadata.json"

    try:
        provenance = health.read_json(prov_path)
    except Exception as exc:
        raise RuntimeError(f"invalid provenance.json in {run_dir}: {exc}") from exc
    if not isinstance(provenance, dict):
        raise RuntimeError(f"provenance.json in {run_dir} is not a JSON object")

    expected_prov_fields = {
        "schema_version": "fill_aware_frozen_provenance_v1",
        "git_tag": health.FILL_AWARE_TAG,
        "git_commit": health.FILL_AWARE_COMMIT,
        "config_sha256": health.FILL_AWARE_CONFIG_SHA256,
        "profile_sha256": health.FILL_AWARE_PROFILE_SHA256,
        "date": date_str,
        "fill_policy": policy,
        "run_id": expected_run_id,
        "scenario_id": expected_scenario_id,
    }
    for key, expected_val in expected_prov_fields.items():
        actual_val = provenance.get(key)
        if actual_val != expected_val:
            raise RuntimeError(
                f"provenance mismatch in {prov_path} for {key!r}: "
                f"expected={expected_val!r}, actual={actual_val!r}"
            )

    engine_sha = provenance.get("engine_sha256")
    if not isinstance(engine_sha, str) or engine_sha != expected_engine_sha256:
        raise RuntimeError(
            f"provenance.json engine_sha256 mismatch in {run_dir}: "
            f"expected={expected_engine_sha256!r}, actual={engine_sha!r}"
        )

    # Verify cryptographic binding to sub-minute input archive and manifest.
    allowed_archives = {f"{date_str}.jsonl.zst", f"{date_str}.jsonl"}
    input_archive_file = provenance.get("input_archive_file")
    if (
        not isinstance(input_archive_file, str)
        or Path(input_archive_file).name != input_archive_file
        or input_archive_file not in allowed_archives
    ):
        raise RuntimeError(
            f"provenance.json in {run_dir} missing or invalid input_archive_file: "
            f"{input_archive_file!r}"
        )
    input_archive_sha = provenance.get("input_archive_sha256")
    if not isinstance(input_archive_sha, str) or not input_archive_sha.strip():
        raise RuntimeError(
            f"provenance.json in {run_dir} missing required input_archive_sha256"
        )
    input_manifest_sha = provenance.get("input_manifest_sha256")
    if not isinstance(input_manifest_sha, str) or not input_manifest_sha.strip():
        raise RuntimeError(
            f"provenance.json in {run_dir} missing required input_manifest_sha256"
        )

    archive_path = subminute_dir / input_archive_file
    if archive_path.is_symlink():
        raise RuntimeError(f"refusing symlink input archive: {archive_path}")
    if not archive_path.is_file():
        raise RuntimeError(
            f"missing input archive {archive_path} referenced by {prov_path}"
        )
    actual_archive_sha = health.sha256_file(archive_path)
    if actual_archive_sha != input_archive_sha:
        raise RuntimeError(
            f"input archive SHA-256 mismatch for {archive_path}: "
            f"expected={input_archive_sha}, actual={actual_archive_sha}"
        )

    manifest_path = subminute_dir / f"{date_str}.manifest.json"
    if manifest_path.is_symlink():
        raise RuntimeError(f"refusing symlink input manifest: {manifest_path}")
    if not manifest_path.is_file():
        raise RuntimeError(
            f"missing input manifest {manifest_path} required to verify {run_dir}"
        )
    actual_manifest_sha = health.sha256_file(manifest_path)
    if actual_manifest_sha != input_manifest_sha:
        raise RuntimeError(
            f"input manifest SHA-256 mismatch for {manifest_path}: "
            f"expected={input_manifest_sha}, actual={actual_manifest_sha}"
        )

    # Verify cryptographic binding of ALL output artifacts on disk.
    for prov_key, filename in (
        ("result_sha256", "result.json"),
        ("event_ledger_sha256", "event_ledger.jsonl"),
        ("run_metadata_sha256", "run_metadata.json"),
    ):
        expected_hash = provenance.get(prov_key)
        if not isinstance(expected_hash, str) or not expected_hash.strip():
            raise RuntimeError(
                f"provenance.json in {run_dir} missing required {prov_key}"
            )
        actual_hash = health.sha256_file(run_dir / filename)
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"{filename} SHA-256 mismatch in {run_dir}: "
                f"expected={expected_hash}, actual={actual_hash}"
            )

    try:
        run_meta = health.read_json(meta_path)
    except Exception as exc:
        raise RuntimeError(f"invalid run_metadata.json in {run_dir}: {exc}") from exc
    if not isinstance(run_meta, dict):
        raise RuntimeError(f"run_metadata.json in {run_dir} is not a JSON object")

    if run_meta.get("run_id") is not None and run_meta.get("run_id") != expected_run_id:
        raise RuntimeError(
            f"run_metadata.json run_id mismatch in {run_dir}: "
            f"expected={expected_run_id!r}, actual={run_meta.get('run_id')!r}"
        )
    if run_meta.get("session_key") is not None and run_meta.get("session_key") != date_str:
        raise RuntimeError(
            f"run_metadata.json session_key mismatch in {run_dir}: "
            f"expected={date_str!r}, actual={run_meta.get('session_key')!r}"
        )
    prof_meta = run_meta.get("session_profile")
    if (
        isinstance(prof_meta, dict)
        and prof_meta.get("session_key") is not None
        and prof_meta.get("session_key") != date_str
    ):
        raise RuntimeError(
            f"run_metadata.json session_profile.session_key mismatch in {run_dir}: "
            f"expected={date_str!r}, actual={prof_meta.get('session_key')!r}"
        )
    if (
        run_meta.get("scenario_id") is not None
        and run_meta.get("scenario_id") != expected_scenario_id
    ):
        raise RuntimeError(
            f"run_metadata.json scenario_id mismatch in {run_dir}: "
            f"expected={expected_scenario_id!r}, actual={run_meta.get('scenario_id')!r}"
        )
    if "official_close_override" in run_meta or "official_close_source" in run_meta:
        raise RuntimeError(
            f"refusing --skip-existing on {run_dir}: run_metadata.json contains diagnostic "
            "official_close override"
        )
    cmd_str = str(run_meta.get("command") or "")
    try:
        cmd_tokens = shlex.split(cmd_str)
    except ValueError:
        cmd_tokens = cmd_str.split()
    if (
        "--official-close" in cmd_str
        or "--official-closes-json" in cmd_str
        or any(
            tok == "--official-close"
            or tok.startswith("--official-close=")
            or tok == "--official-closes-json"
            or tok.startswith("--official-closes-json=")
            for tok in cmd_tokens
        )
    ):
        raise RuntimeError(
            f"refusing --skip-existing on {run_dir}: command used diagnostic official close flag"
        )
    for idx, tok in enumerate(cmd_tokens):
        if tok == "--scenario-id" and idx + 1 < len(cmd_tokens):
            if cmd_tokens[idx + 1] != expected_scenario_id:
                raise RuntimeError(
                    f"run_metadata.json command --scenario-id mismatch in {run_dir}: "
                    f"expected={expected_scenario_id!r}, actual={cmd_tokens[idx + 1]!r}"
                )
        elif tok.startswith("--scenario-id="):
            scen_val = tok.split("=", 1)[1]
            if scen_val != expected_scenario_id:
                raise RuntimeError(
                    f"run_metadata.json command --scenario-id mismatch in {run_dir}: "
                    f"expected={expected_scenario_id!r}, actual={scen_val!r}"
                )

    try:
        result_doc = health.read_json(result_path)
    except Exception as exc:
        raise RuntimeError(f"invalid result.json in {run_dir}: {exc}") from exc
    if not isinstance(result_doc, dict):
        raise RuntimeError(f"result.json in {run_dir} is not a JSON object")

    if result_doc.get("session_key") != date_str:
        raise RuntimeError(
            f"result.json session_key mismatch in {run_dir}: "
            f"expected={date_str!r}, actual={result_doc.get('session_key')!r}"
        )
    if result_doc.get("mode") != "independent_simulation":
        raise RuntimeError(
            f"result.json mode mismatch in {run_dir}: "
            f"expected='independent_simulation', actual={result_doc.get('mode')!r}"
        )
    if result_doc.get("scenario_id") != expected_scenario_id:
        raise RuntimeError(
            f"result.json scenario_id mismatch in {run_dir}: "
            f"expected={expected_scenario_id!r}, actual={result_doc.get('scenario_id')!r}"
        )

    return {
        "result": result_doc,
        "provenance": provenance,
        "run_metadata": run_meta,
    }


def summarize_live_evidence(evidence_path: Path, date_str: str) -> dict[str, Any]:
    """Extract live trade summary and posted cash accounting from evidence.redacted.json."""
    if evidence_path.is_symlink():
        raise RuntimeError(f"refusing symlink evidence file: {evidence_path}")
    doc = health.read_json(evidence_path)
    if not isinstance(doc, dict):
        raise ValueError(f"evidence file {evidence_path} is not a JSON object")
    if "session" in doc and doc["session"] is not None and str(doc["session"]) != date_str:
        raise ValueError(
            f"evidence.redacted.json session {doc['session']!r} != expected {date_str!r}"
        )
    if "trades" not in doc or not isinstance(doc["trades"], list):
        raise ValueError(
            f"evidence file {evidence_path} missing required 'trades' list"
        )

    trades: list[dict[str, Any]] = []
    for idx, t in enumerate(doc["trades"]):
        if not isinstance(t, dict):
            raise ValueError(
                f"evidence file {evidence_path} trades[{idx}] is not a JSON object"
            )
        if (t.get("underlying") or "SPX") != "SPX":
            continue
        raw_td = t.get("trade_date")
        if not isinstance(raw_td, str) or len(raw_td) < 10:
            raise ValueError(
                f"evidence file {evidence_path} trades[{idx}] missing valid trade_date: {raw_td!r}"
            )
        td_prefix = raw_td[:10]
        try:
            td_parsed = dt.date.fromisoformat(td_prefix)
        except ValueError as exc:
            raise ValueError(
                f"evidence file {evidence_path} trades[{idx}] has invalid trade_date: {raw_td!r}"
            ) from exc
        if td_parsed.isoformat() != td_prefix:
            raise ValueError(
                f"evidence file {evidence_path} trades[{idx}] has non-canonical trade_date: "
                f"{raw_td!r}"
            )
        if td_prefix != date_str:
            raise ValueError(
                f"evidence file {evidence_path} trades[{idx}] trade_date {td_prefix!r} "
                f"!= expected {date_str!r}"
            )
        trades.append(t)

    if len(trades) > 1:
        raise ValueError(
            f"expected at most 1 SPX live trade for {date_str}, found {len(trades)}"
        )
    if not trades:
        return {
            "traded": False,
            "trade_count": 0,
            "manual_close": False,
            "disposition": "confirmed_no_entry",
            "trade_id": None,
            "direction": None,
            "wing_width": None,
            "lower_strike": None,
            "center_strike": None,
            "upper_strike": None,
            "strikes_label": None,
            "quantity": 0,
            "entry_price": None,
            "entry_time": None,
            "exit_price": None,
            "exit_time": None,
            "exit_reason": None,
            "gross_pnl_usd": 0.0,
            "actual_fees_usd": 0.0,
            "net_pnl_usd": 0.0,
            "fee_status": None,
        }

    trade = trades[0]
    acct = posted_trade_accounting(list(doc.get("transactions") or ()), trade)
    lower = float(trade["lower_strike"])
    center = float(trade["center_strike"])
    upper = float(trade["upper_strike"])
    if trade.get("wing_width") is not None:
        wing_width = int(trade["wing_width"])
    else:
        left_w = center - lower
        right_w = upper - center
        if left_w <= 0 or right_w <= 0 or abs(left_w - right_w) > 1e-6:
            raise ValueError(
                f"cannot derive symmetric wing_width from strikes "
                f"{lower}/{center}/{upper} for {date_str}"
            )
        if abs(left_w - round(left_w)) > 1e-6:
            raise ValueError(
                f"non-integer derived wing_width {left_w} from strikes "
                f"{lower}/{center}/{upper} for {date_str}"
            )
        wing_width = int(round(left_w))

    exit_reason = trade.get("exit_reason")
    manual_close = exit_reason == "manual_close"
    return {
        "traded": True,
        "trade_count": len(trades),
        "manual_close": manual_close,
        "disposition": "manual_close" if manual_close else "automated",
        "trade_id": trade.get("id"),
        "direction": trade.get("direction"),
        "wing_width": wing_width,
        "lower_strike": lower,
        "center_strike": center,
        "upper_strike": upper,
        "strikes_label": (
            f"{_format_strike(lower)}/{_format_strike(center)}/{_format_strike(upper)}"
        ),
        "quantity": int(trade.get("quantity") or 1),
        "entry_price": (
            float(trade["entry_price"]) if trade.get("entry_price") is not None else None
        ),
        "entry_time": trade.get("entry_time"),
        "exit_price": float(trade["exit_price"]) if trade.get("exit_price") is not None else None,
        "exit_time": trade.get("exit_time"),
        "exit_reason": exit_reason,
        "gross_pnl_usd": acct.get("gross_pnl_usd"),
        "actual_fees_usd": acct.get("actual_fees_usd"),
        "net_pnl_usd": acct.get("net_pnl_usd"),
        "fee_status": acct.get("fee_status"),
    }


def summarize_simulation_result(
    result: dict[str, Any],
    *,
    fill_policy: str,
    run_id: str,
    result_path: Path,
    source: str,
) -> dict[str, Any]:
    fly = result.get("fly") if isinstance(result.get("fly"), dict) else None
    cash = result.get("cash_ledger") if isinstance(result.get("cash_ledger"), dict) else {}
    lower = float(fly["lower_strike"]) if fly and fly.get("lower_strike") is not None else None
    center = float(fly["center_strike"]) if fly and fly.get("center_strike") is not None else None
    upper = float(fly["upper_strike"]) if fly and fly.get("upper_strike") is not None else None
    strikes_label = (
        f"{_format_strike(lower)}/{_format_strike(center)}/{_format_strike(upper)}"
        if lower is not None and center is not None and upper is not None
        else None
    )
    return {
        "fill_policy": fill_policy,
        "run_id": run_id,
        "source": source,
        "result_path": str(result_path),
        "traded": bool(result.get("traded")),
        "outcome_status": result.get("outcome_status"),
        "direction": fly.get("direction") if fly else None,
        "wing_width": int(fly["wing_width"]) if fly and fly.get("wing_width") is not None else None,
        "lower_strike": lower,
        "center_strike": center,
        "upper_strike": upper,
        "strikes_label": strikes_label,
        "entry_price": result.get("entry_price"),
        "entry_ts": result.get("entry_ts"),
        "exit_price": result.get("exit_price"),
        "exit_ts": result.get("exit_ts"),
        "exit_reason": result.get("exit_reason"),
        "gross_pnl_usd": cash.get("gross_pnl_usd"),
        "fees_usd": cash.get("fees_usd"),
        "net_pnl_usd": cash.get("net_pnl_usd"),
        "fee_status": cash.get("fee_status"),
    }


def compare_sim_to_live(live: dict[str, Any], sim: dict[str, Any]) -> dict[str, Any]:
    live_traded = bool(live["traded"])
    sim_traded = bool(sim["traded"])
    unresolved = sim.get("outcome_status") == "unknown"
    if unresolved and not sim_traded:
        trade_action_match: bool | None = None
    else:
        trade_action_match = live_traded == sim_traded

    same_fly: bool | None = None
    if live_traded and sim_traded:
        same_fly = (
            live.get("direction") == sim.get("direction")
            and live.get("wing_width") == sim.get("wing_width")
            and live.get("lower_strike") is not None
            and sim.get("lower_strike") is not None
            and abs(float(live["lower_strike"]) - float(sim["lower_strike"])) < 1e-6
            and abs(float(live["center_strike"]) - float(sim["center_strike"])) < 1e-6
            and abs(float(live["upper_strike"]) - float(sim["upper_strike"])) < 1e-6
        )

    entry_error: float | None = None
    if same_fly and live.get("entry_price") is not None and sim.get("entry_price") is not None:
        entry_error = round(float(sim["entry_price"]) - float(live["entry_price"]), 4)

    exit_error: float | None = None
    if same_fly and live.get("exit_price") is not None and sim.get("exit_price") is not None:
        exit_error = round(float(sim["exit_price"]) - float(live["exit_price"]), 4)

    net_pnl_error: float | None = None
    if live.get("net_pnl_usd") is not None and sim.get("net_pnl_usd") is not None:
        net_pnl_error = round(float(sim["net_pnl_usd"]) - float(live["net_pnl_usd"]), 2)

    return {
        "trade_action_match": trade_action_match,
        "same_fly": same_fly,
        "entry_price_error": entry_error,
        "exit_price_error": exit_error,
        "net_pnl_error_usd": net_pnl_error,
        "manual_close_excluded_from_automated_gate": bool(live.get("manual_close")),
        "unresolved": unresolved,
    }


def _find_subminute_archive(subminute_dir: Path, date_str: str) -> Path | None:
    for suffix in (".jsonl.zst", ".jsonl"):
        candidate = subminute_dir / f"{date_str}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def score_session(
    *,
    date_str: str,
    repo: Path,
    subminute_dir: Path,
    out_dir: Path,
    parity_out_dir: Path,
    host: str = "billy@helios",
    bundle_dir: Path | None = None,
    skip_sync: bool = False,
    skip_existing: bool = False,
    dry_run: bool = False,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    run_frozen_fn: Callable[..., dict[str, Any]] = fa_runner.run_frozen_fill_aware,
    entry_parity_fn: Callable[..., dict[str, Any]] = entry_parity.run,
) -> dict[str, Any]:
    """Execute (or dry-run plan) post-close fill-aware scoring for one SPX session."""
    _validate_date(date_str)
    if not skip_sync:
        _validate_host(host)
    if out_dir.is_symlink():
        raise RuntimeError(f"refusing symlink output directory: {out_dir}")
    repo = repo.resolve()
    subminute_dir = subminute_dir.resolve()
    out_dir = out_dir.resolve()
    parity_out_dir = parity_out_dir.resolve()

    evidence_link = out_dir / f"{date_str}-evidence"
    parity_report_path = parity_out_dir / f"{date_str}.json"
    config_path = repo / "configs" / "config.yaml"
    profile_path = repo / health.FILL_AWARE_PROFILE_REL

    subminute_archive = _find_subminute_archive(subminute_dir, date_str)
    subminute_manifest = subminute_dir / f"{date_str}.manifest.json"
    cached_engine_sha: str | None = None

    def _get_expected_engine_sha() -> str:
        nonlocal cached_engine_sha
        if cached_engine_sha is None:
            cached_engine_sha = fa_runner.expected_frozen_engine_sha256(repo)
        return cached_engine_sha

    if dry_run:
        ev_sha_ok: bool | None = None
        evidence_exists = False
        manifest_exists = False
        entry_journal_exists = False
        dry_live: dict[str, Any] | None = None
        if evidence_link.exists() or evidence_link.is_symlink():
            resolved_ev_dir = _resolve_evidence_dir_once(evidence_link, date_str)
            ev_path = resolved_ev_dir / "evidence.redacted.json"
            m_path = resolved_ev_dir / "manifest.json"
            j_path = resolved_ev_dir / f"entry-{date_str}.jsonl"
            evidence_exists = ev_path.is_file()
            manifest_exists = m_path.is_file()
            entry_journal_exists = j_path.is_file()
            if evidence_exists and manifest_exists:
                verified_ev = verify_local_evidence_bundle(
                    resolved_ev_dir,
                    date_str,
                    require_journal_if_traded=skip_sync,
                )
                ev_sha_ok = True
                dry_live = verified_ev["live_summary"]
            elif evidence_exists:
                dry_live = summarize_live_evidence(ev_path, date_str)

        tag_verify = health.verify_fill_aware_frozen(repo) if (repo / ".git").exists() else None
        existing_runs: dict[str, bool] = {}
        verified_existing_runs: dict[str, bool] = {}
        unverified_existing_runs: dict[str, str] = {}
        for label, policy in FILL_POLICIES:
            run_dir = out_dir / f"{date_str}_{policy}"
            dir_present = run_dir.exists() or run_dir.is_symlink()
            existing_runs[label] = (
                (run_dir / "result.json").is_file() if not run_dir.is_symlink() else False
            )
            if dir_present:
                try:
                    verify_reusable_frozen_run(
                        run_dir,
                        date_str=date_str,
                        policy=policy,
                        subminute_dir=subminute_dir,
                        expected_engine_sha256=_get_expected_engine_sha(),
                    )
                    verified_existing_runs[label] = True
                except RuntimeError as exc:
                    verified_existing_runs[label] = False
                    unverified_existing_runs[label] = str(exc)
            else:
                verified_existing_runs[label] = False

        return {
            "session": date_str,
            "dry_run": True,
            "host": host,
            "planned_actions": {
                "sync_evidence": not skip_sync,
                "run_simulations": [
                    policy
                    for label, policy in FILL_POLICIES
                    if not (skip_existing and verified_existing_runs[label])
                ],
                "load_existing_simulations": [
                    policy
                    for label, policy in FILL_POLICIES
                    if skip_existing and verified_existing_runs[label]
                ],
                "run_entry_parity": True,
                "write_parity_report": str(parity_report_path),
            },
            "inputs": {
                "subminute_archive": str(subminute_archive) if subminute_archive else None,
                "subminute_archive_exists": subminute_archive is not None,
                "subminute_manifest_exists": subminute_manifest.is_file(),
                "evidence_dir": str(evidence_link),
                "evidence_exists": evidence_exists,
                "manifest_exists": manifest_exists,
                "evidence_sha256_verified": ev_sha_ok,
                "entry_journal_exists": entry_journal_exists,
                "config_exists": config_path.is_file(),
                "profile_exists": profile_path.is_file(),
                "existing_runs": existing_runs,
                "verified_existing_runs": verified_existing_runs,
                "unverified_existing_runs": unverified_existing_runs,
                "parity_report_exists": parity_report_path.is_file(),
                "frozen_tag_ok": tag_verify["ok"] if isinstance(tag_verify, dict) else None,
            },
            "live": dry_live,
        }

    # Step 1: Sync (or verify existing) closeout evidence, resolving pointer ONCE.
    if skip_sync:
        verified_ev = verify_local_evidence_bundle(
            evidence_link,
            date_str,
            require_journal_if_traded=True,
        )
        resolved_ev_dir = verified_ev["resolved_dir"]
        sync_info: dict[str, Any] = {
            "synced": False,
            "evidence_dir": str(evidence_link),
            "resolved_evidence_dir": str(resolved_ev_dir),
            "evidence_sha256": verified_ev["evidence_sha256"],
            "retrieval_manifest_verified": verified_ev["retrieval_manifest_verified"],
        }
    else:
        sync_info = sync_session_evidence(host, date_str, out_dir, run_cmd=run_cmd)
        resolved_ev_dir = Path(sync_info["version_dir"])
        sync_info["resolved_evidence_dir"] = str(resolved_ev_dir)

    evidence_path = resolved_ev_dir / "evidence.redacted.json"
    entry_journal_path = resolved_ev_dir / f"entry-{date_str}.jsonl"

    # Step 2: Run frozen fill-aware simulations for T and M.
    simulations: dict[str, dict[str, Any]] = {}
    with contextlib.ExitStack() as stack:
        eff_bundle_dir = bundle_dir
        if eff_bundle_dir is None:
            tmp_root = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix="spx-fill-aware-bundle-"))
            )
            eff_bundle_dir = tmp_root / "bundle"

        for label, policy in FILL_POLICIES:
            run_id = f"{date_str}_{policy}"
            run_dir = out_dir / run_id
            result_path = run_dir / "result.json"
            if skip_existing and (run_dir.exists() or run_dir.is_symlink()):
                verified = verify_reusable_frozen_run(
                    run_dir,
                    date_str=date_str,
                    policy=policy,
                    subminute_dir=subminute_dir,
                    expected_engine_sha256=_get_expected_engine_sha(),
                )
                result_doc = verified["result"]
                source = "existing"
            else:
                run_frozen_fn(
                    repo=repo,
                    bundle_dir=eff_bundle_dir,
                    date=date_str,
                    fill_policy=policy,
                    subminute_dir=subminute_dir,
                    out_dir=out_dir,
                )
                result_doc = health.read_json(result_path)
                source = "executed"

            simulations[label] = summarize_simulation_result(
                result_doc,
                fill_policy=policy,
                run_id=run_id,
                result_path=result_path,
                source=source,
            )

    # Step 3: Summarize live evidence and run entry-selection parity (handling no-entry days).
    live_summary = summarize_live_evidence(evidence_path, date_str)
    if entry_journal_path.is_symlink():
        raise RuntimeError(f"refusing symlink entry journal: {entry_journal_path}")

    entry_parity_summary: dict[str, Any]
    if not entry_journal_path.is_file():
        if live_summary["traded"]:
            raise FileNotFoundError(f"missing entry journal: {entry_journal_path}")
        entry_parity_summary = {
            "status": "unavailable",
            "reason": "no_entry_journal",
            "verdicts": None,
        }
    else:
        non_empty_lines = [
            ln
            for ln in entry_journal_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        if not non_empty_lines:
            if live_summary["traded"]:
                raise RuntimeError(f"empty entry journal: {entry_journal_path}")
            entry_parity_summary = {
                "status": "unavailable",
                "reason": "empty_entry_journal",
                "verdicts": None,
            }
        else:
            with _quiet_logs():
                parity_report = entry_parity_fn(
                    entry_journal_path,
                    evidence_path,
                    config_path if config_path.is_file() else entry_parity.DEFAULT_CONFIG,
                    profile_path if profile_path.is_file() else entry_parity.DEFAULT_PROFILE,
                )
            health.write_json_atomic(parity_report_path, parity_report)
            entry_parity_summary = {
                "status": "completed",
                "report_path": str(parity_report_path),
                "journal_rows": parity_report.get("journal_rows"),
                "live_trades": parity_report.get("live_trades"),
                "missing_journal_rows": parity_report.get("missing_journal_rows"),
                "verdicts": parity_report.get("verdicts"),
            }

    # Step 4: Build structured summary with live accounting, T/M comparisons, and parity verdicts.
    comparisons = {
        label: compare_sim_to_live(live_summary, simulations[label])
        for label, _ in FILL_POLICIES
    }

    return {
        "session": date_str,
        "dry_run": False,
        "sync": sync_info,
        "live": live_summary,
        "simulations": simulations,
        "comparisons": comparisons,
        "entry_parity": entry_parity_summary,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="Session date in YYYY-MM-DD format")
    parser.add_argument("--repo", default=str(REPO_DEFAULT), help="Repository root path")
    parser.add_argument(
        "--subminute-dir",
        default=None,
        help="Sub-minute archive directory (default: <repo>/data/spx-subminute)",
    )
    parser.add_argument(
        "--out",
        default=None,
        help=(
            "Fill-aware study output directory "
            "(default: <repo>/reports/research/spx-fill-aware-prereg-v1)"
        ),
    )
    parser.add_argument(
        "--parity-out-dir",
        default=None,
        help="Entry-parity report directory (default: <repo>/reports/research/spx-entry-parity)",
    )
    parser.add_argument(
        "--host",
        default="billy@helios",
        help="SSH host for read-only evidence sync",
    )
    parser.add_argument(
        "--bundle-dir",
        default=None,
        help=(
            "Optional local directory for materialized frozen tag bundle "
            "(default: temp dir, auto-cleaned)"
        ),
    )
    parser.add_argument(
        "--skip-sync",
        action="store_true",
        help="Use already-downloaded <out>/<date>-evidence/ without contacting Helios",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Reuse existing verified frozen <out>/<date>_<policy>/ runs (strict provenance check)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan and verify local inputs without executing remote copy or writing outputs",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    subminute_dir = (
        Path(args.subminute_dir) if args.subminute_dir else repo / "data" / "spx-subminute"
    )
    out_dir = Path(args.out) if args.out else repo / health.FILL_AWARE_STUDY_REL
    parity_out_dir = (
        Path(args.parity_out_dir)
        if args.parity_out_dir
        else repo / "reports" / "research" / "spx-entry-parity"
    )
    bundle_dir = Path(args.bundle_dir) if args.bundle_dir else None

    summary = score_session(
        date_str=args.date,
        repo=repo,
        subminute_dir=subminute_dir,
        out_dir=out_dir,
        parity_out_dir=parity_out_dir,
        host=args.host,
        bundle_dir=bundle_dir,
        skip_sync=bool(args.skip_sync),
        skip_existing=bool(args.skip_existing),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
