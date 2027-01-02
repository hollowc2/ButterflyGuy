#!/usr/bin/env python3
"""Frozen tag runner wrapper for SPX fill-aware v1 (prereg/spx-fill-aware-v1).

Verifies tag commit, config hash, profile hash, and materialized bundle hashes,
executes strictly from the materialized tag bundle with isolated import origins
and sanitized environment, and writes an atomic provenance sidecar without
modifying frozen study code.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DEPLOY_DIR = Path(__file__).resolve().parent
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import research_health as health  # noqa: E402

REPO_DEFAULT = DEPLOY_DIR.parents[1]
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
    {"ALLOW_LIVE_TRADING", "CONFIG_PATH", "ENV_FILE", "DATABASE_URL"}
)


def _sanitized_env(bundle_src: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in SANITIZE_ENV_EXACT and not k.startswith(SANITIZE_ENV_PREFIXES)
    }
    env["PYTHONPATH"] = str(bundle_src)
    return env


def _engine_sha256(bundle: Path) -> str:
    root = bundle / "src" / "butterfly_guy" / "research" / "fill_aware"
    if not root.exists():
        raise RuntimeError(f"fill_aware directory missing in bundle: {root}")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py"), key=lambda p: p.relative_to(bundle).as_posix()):
        rel = path.relative_to(bundle).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(health.sha256_file(path).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def expected_frozen_engine_sha256(repo: Path) -> str:
    """Compute the deterministic fill_aware engine SHA-256 directly from the pinned git commit."""
    commit = health.FILL_AWARE_COMMIT
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "ls-tree",
            "-r",
            "--name-only",
            commit,
            "--",
            "src/butterfly_guy/research/fill_aware",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git ls-tree failed for {commit} in {repo}: {proc.stderr.strip()}"
        )
    rel_paths = sorted(
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().endswith(".py")
    )
    if not rel_paths:
        raise RuntimeError(
            f"no fill_aware Python sources found at {commit} in {repo}"
        )
    digest = hashlib.sha256()
    for rel in rel_paths:
        blob = health._git_blob_bytes(repo, f"{commit}:{rel}")
        if blob is None:
            raise RuntimeError(f"git show failed for {commit}:{rel}")
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(blob).hexdigest().encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _locate_subminute_inputs(subminute_dir: Path, date: str) -> tuple[Path | None, Path | None]:
    """Locate the sub-minute archive and optional manifest without following file symlinks."""
    sub = subminute_dir.resolve()
    if sub.is_dir():
        archive_path: Path | None = None
        for suffix in (".jsonl.zst", ".jsonl"):
            cand = sub / f"{date}{suffix}"
            if cand.is_symlink():
                raise RuntimeError(f"refusing symlink subminute archive: {cand}")
            if cand.is_file():
                archive_path = cand
                break
        manifest_cand = sub / f"{date}.manifest.json"
        if manifest_cand.is_symlink():
            raise RuntimeError(f"refusing symlink subminute manifest: {manifest_cand}")
        manifest_path = manifest_cand if manifest_cand.is_file() else None
        return archive_path, manifest_path
    if subminute_dir.is_symlink():
        raise RuntimeError(f"refusing symlink subminute input: {subminute_dir}")
    if sub.is_file():
        stem = sub.name
        if stem.endswith(".jsonl.zst"):
            stem = stem[: -len(".jsonl.zst")]
        elif stem.endswith(".jsonl"):
            stem = stem[: -len(".jsonl")]
        manifest_cand = sub.parent / f"{stem}.manifest.json"
        if manifest_cand.is_symlink():
            raise RuntimeError(f"refusing symlink subminute manifest: {manifest_cand}")
        manifest_path = manifest_cand if manifest_cand.is_file() else None
        return sub, manifest_path
    return None, None


def _inline_launcher_code(bundle: Path, cli_args: list[str]) -> str:
    bundle_src = str((bundle / "src").resolve())
    return (
        "import os, runpy, sys\n"
        "from pathlib import Path\n"
        f"frozen_src = Path({bundle_src!r}).resolve()\n"
        f"bundle_root = Path({str(bundle.resolve())!r}).resolve()\n"
        "if (bundle_root / '.env').exists() or (bundle_root / '.env').is_symlink():\n"
        "    raise SystemExit('refusing to run fill-aware bundle with .env present')\n"
        "os.chdir(bundle_root)\n"
        "cleaned = []\n"
        "for entry in sys.path:\n"
        "    if not entry:\n"
        "        continue\n"
        "    try:\n"
        "        r = Path(entry).resolve()\n"
        "    except OSError:\n"
        "        cleaned.append(entry)\n"
        "        continue\n"
        "    if r == frozen_src:\n"
        "        continue\n"
        "    has_pkg = (r / 'butterfly_guy' / '__init__.py').exists()\n"
        "    if has_pkg or (r / 'butterfly_guy.py').exists():\n"
        "        continue\n"
        "    cleaned.append(entry)\n"
        "sys.path[:] = [str(frozen_src), *cleaned]\n"
        "import butterfly_guy\n"
        "import butterfly_guy.research.fill_aware as fa\n"
        "for mod in (butterfly_guy, fa):\n"
        "    mf = getattr(mod, '__file__', None)\n"
        "    if not mf or not Path(mf).resolve().is_relative_to(frozen_src):\n"
        "        raise SystemExit(f'import-origin violation: {mod.__name__} from {mf}')\n"
        f"sys.argv = ['butterfly_guy.research', *({cli_args!r})]\n"
        "runpy.run_module('butterfly_guy.research', run_name='__main__')\n"
    )


def run_frozen_fill_aware(
    *,
    repo: Path,
    bundle_dir: Path,
    date: str,
    fill_policy: str,
    subminute_dir: Path,
    out_dir: Path,
    run_id: str | None = None,
    scenario_id: str | None = None,
    verify_only: bool = False,
) -> dict[str, Any]:
    """Verify frozen fill-aware tag/bundle and execute simulation from the tag tree."""
    tag_verify = health.verify_fill_aware_frozen(repo)
    if not tag_verify["ok"]:
        raise RuntimeError(
            "frozen fill-aware tag verification failed: "
            + ", ".join(tag_verify["mismatches"])
        )

    if not bundle_dir.exists() and not bundle_dir.is_symlink():
        health.materialize_fill_aware_bundle(repo, bundle_dir)

    bundle_verify = health.verify_fill_aware_bundle(repo, bundle_dir)
    if not bundle_verify["ok"]:
        raise RuntimeError(
            "frozen fill-aware bundle verification failed: "
            + ", ".join(bundle_verify["mismatches"])
        )

    engine_hash = _engine_sha256(bundle_dir)
    if verify_only:
        return {
            "ok": True,
            "git_tag": health.FILL_AWARE_TAG,
            "git_commit": health.FILL_AWARE_COMMIT,
            "config_sha256": health.FILL_AWARE_CONFIG_SHA256,
            "profile_sha256": health.FILL_AWARE_PROFILE_SHA256,
            "engine_sha256": engine_hash,
            "bundle_dir": str(bundle_dir),
            "verify": bundle_verify,
        }

    eff_run_id = f"{date}_{fill_policy}" if run_id is None else run_id
    if eff_run_id in {"", ".", ".."} or Path(eff_run_id).name != eff_run_id:
        raise ValueError("run ID must be a single directory name")
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    run_dir = out_dir / eff_run_id
    if run_dir.exists() or run_dir.is_symlink():
        raise FileExistsError(f"refusing to overwrite run: {run_dir}")

    archive_path, manifest_path = _locate_subminute_inputs(subminute_dir, date)
    input_is_file = subminute_dir.resolve().is_file()

    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".fill-aware-") as scratch:
        scratch_root = Path(scratch)
        input_snapshot = scratch_root / "inputs"
        output_stage = scratch_root / "out"
        input_snapshot.mkdir(parents=True, exist_ok=True)
        output_stage.mkdir(parents=True, exist_ok=True)
        snap_archive: Path | None = None
        snap_manifest: Path | None = None
        if archive_path is not None:
            snap_archive = input_snapshot / archive_path.name
            shutil.copy2(archive_path, snap_archive)
        if manifest_path is not None:
            snap_manifest = input_snapshot / manifest_path.name
            shutil.copy2(manifest_path, snap_manifest)

        input_archive_file = snap_archive.name if snap_archive is not None else None
        input_archive_sha256 = (
            health.sha256_file(snap_archive) if snap_archive is not None else None
        )
        input_manifest_sha256 = (
            health.sha256_file(snap_manifest) if snap_manifest is not None else None
        )

        sim_subminute_arg = (
            snap_archive.resolve()
            if input_is_file and snap_archive is not None
            else input_snapshot.resolve()
        )
        eff_scenario_id = scenario_id or f"prereg_v1_{fill_policy}"
        profile_path = bundle_dir / health.FILL_AWARE_PROFILE_REL
        cli_args = [
            "fill-aware",
            "simulate",
            "--subminute-dir",
            str(sim_subminute_arg),
            "--date",
            date,
            "--profile-overrides",
            str(profile_path.resolve()),
            "--fill-policy",
            fill_policy,
            "--scenario-id",
            eff_scenario_id,
            "--out",
            str(output_stage),
            "--run-id",
            eff_run_id,
        ]
        code = _inline_launcher_code(bundle_dir, cli_args)
        env = _sanitized_env((bundle_dir / "src").resolve())
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code],
            cwd=str(bundle_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"frozen fill-aware simulation failed ({proc.returncode}): {detail}")

        staged = output_stage / eff_run_id
        if staged.is_symlink() or not staged.is_dir():
            raise RuntimeError("missing or unsafe staged run directory")
        for name in ("result.json", "event_ledger.jsonl", "run_metadata.json"):
            if (staged / name).is_symlink() or not (staged / name).is_file():
                raise RuntimeError(f"missing or unsafe staged artifact: {name}")
        provenance = {
            "schema_version": "fill_aware_frozen_provenance_v1",
            "executed_utc": dt.datetime.now(dt.UTC).isoformat(),
            "git_tag": health.FILL_AWARE_TAG,
            "git_commit": health.FILL_AWARE_COMMIT,
            "config_sha256": health.FILL_AWARE_CONFIG_SHA256,
            "profile_sha256": health.FILL_AWARE_PROFILE_SHA256,
            "engine_sha256": engine_hash,
            "bundle_dir": str(bundle_dir.resolve()),
            "date": date,
            "fill_policy": fill_policy,
            "scenario_id": eff_scenario_id,
            "run_id": eff_run_id,
            "input_archive_file": input_archive_file,
            "input_archive_sha256": input_archive_sha256,
            "input_manifest_sha256": input_manifest_sha256,
            "result_sha256": health.sha256_file(staged / "result.json"),
            "event_ledger_sha256": health.sha256_file(staged / "event_ledger.jsonl"),
            "run_metadata_sha256": health.sha256_file(staged / "run_metadata.json"),
        }
        health.write_json_atomic(staged / "provenance.json", provenance)
        with health.file_lock(out_dir / ".fill-aware.lock"):
            if run_dir.exists() or run_dir.is_symlink():
                raise FileExistsError(f"refusing to overwrite run: {run_dir}")
            staged.rename(run_dir)
            health._fsync_dir(out_dir)
    return {
        "ok": True,
        "stdout": proc.stdout.strip().replace(str(staged), str(run_dir)),
        "provenance_path": str(run_dir / "provenance.json"),
        "provenance": provenance,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(REPO_DEFAULT))
    parser.add_argument(
        "--bundle-dir",
        required=True,
        help="Owned local path for the immutable prereg/spx-fill-aware-v1 bundle",
    )
    parser.add_argument("--date", default="", help="YYYY-MM-DD session date")
    parser.add_argument(
        "--fill-policy",
        choices=("touch_only", "mid_cross_deterministic"),
        default="touch_only",
    )
    parser.add_argument("--subminute-dir", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--scenario-id", default=None)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    bundle_dir = Path(args.bundle_dir)
    if not args.verify_only and (not args.date or not args.subminute_dir or not args.out):
        raise SystemExit("--date, --subminute-dir, and --out are required unless --verify-only")

    result = run_frozen_fill_aware(
        repo=repo,
        bundle_dir=bundle_dir,
        date=args.date,
        fill_policy=args.fill_policy,
        subminute_dir=(
            Path(args.subminute_dir) if args.subminute_dir else repo / "data/spx-subminute"
        ),
        out_dir=Path(args.out) if args.out else repo / health.FILL_AWARE_STUDY_REL,
        run_id=args.run_id,
        scenario_id=args.scenario_id,
        verify_only=args.verify_only,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
