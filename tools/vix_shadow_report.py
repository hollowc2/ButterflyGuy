"""Continue the original F2 and R17 scorers against the amended SPX v2 cohort."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import inspect
import json
import os
import tempfile
from pathlib import Path

import f2_shadow_report as f2
import r17_shadow_report as r17

from butterfly_guy.backtest.prospective_execution import (
    canonical_hash,
    git_state,
    load_manifest,
    read_jsonl,
    verify_cohort,
)
from butterfly_guy.core.config import load_config

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports/vix_shadow"
STATUS_REVIEW = ROOT / "reports/research/spx-vix-shadow-status-2026-12-23"
ORIGINAL_R17 = ROOT / "reports/r17_shadow_2026-10-29/ledger.jsonl"
FROZEN_SCORERS = {
    "f2": "99aba0a3a9598a82d5d951f2d91807b729c92308315b1da57bff369275360461",
    "r17": "af2fbc84981dd9460e2c9f605388c8f7f7ffa4927a9e9b2a2fbd2a13b13de91b",
}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inputs(cohort: Path) -> dict[str, str]:
    paths = [cohort / name for name in f2.INPUT_FILES]
    paths.extend(sorted(cohort.glob("amendment*.json")))
    return {path.name: digest(path) for path in paths}


def verified_inputs(cohort: Path) -> tuple[dict, list[dict], Path]:
    if digest(cohort / "manifest.json") != f2.MANIFEST_SHA256:
        raise ValueError("shadow studies require the original SPX v2 manifest")
    root = cohort.resolve().parents[2]
    if not Path(inspect.getfile(verify_cohort)).resolve().is_relative_to(root / "src"):
        raise ValueError("run with the amended cohort's own source on PYTHONPATH")
    problems = verify_cohort(cohort, root)
    if problems:
        raise ValueError("cohort integrity failed: " + "; ".join(problems))
    manifest = load_manifest(cohort)
    original = json.loads((cohort / "manifest.json").read_text())
    # The amendments may change the cohort verifier and simulation, but the
    # registered shadow pricing, VIX and settlement helpers must stay frozen.
    for relative in (
        "src/butterfly_guy/core/config.py",
        "src/butterfly_guy/data/schemas.py",
        "src/butterfly_guy/position/position_manager.py",
        "src/butterfly_guy/scripts/run_backtest_db.py",
    ):
        if digest(root / relative) != original["source_hashes"][relative]:
            raise ValueError(f"registered shadow dependency changed: {relative}")
    return manifest, read_jsonl(cohort / "trades.jsonl"), root


def atomic_write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(contents)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


async def run(cohort: Path, out: Path) -> None:
    before = inputs(cohort)
    manifest, trades, root = verified_inputs(cohort)
    config = load_config(root / manifest["config"]["path"], env_file=str(root / ".env"))
    # asyncpg passes unrecognized DSN query parameters as PostgreSQL settings.
    dsn = config.database.dsn + "?default_transaction_read_only=on"
    reports = []
    for name, scorer in (("f2", f2), ("r17", r17)):
        scorer_hash = digest(Path(scorer.__file__))
        if scorer_hash != FROZEN_SCORERS[name]:
            raise ValueError(f"frozen {name} scorer changed")
        rows = await scorer.score(
            dsn, trades, float(config.entry.max_vix_age_seconds),
            getattr(scorer, "PRESTART", scorer.START),
        )
        # The December 23 review is the first common verified checkpoint.
        seed = STATUS_REVIEW / f"{name}-ledger.jsonl"
        if not seed.is_file():
            raise ValueError(f"missing preserved {name} checkpoint: {seed}")
        scorer.check_previous(rows, seed)
        if name == "r17":
            scorer.check_previous(rows, ORIGINAL_R17)
        scorer.check_previous(rows, out / name / "ledger.jsonl")
        summary, markdown = scorer.summarize(rows, cohort, scorer.START)
        summary["provenance"] = {
            "cohort_input_sha256": before,
            "cohort_registration": manifest["git"],
            "cohort_checkout": git_state(root),
            "cohort_amendments": manifest.get("amendments", []),
            "scorer_sha256": scorer_hash,
            "runner_sha256": digest(Path(__file__)),
            "checkpoint_sha256": digest(seed),
        }
        ledger = "".join(json.dumps({**row, "record_hash": canonical_hash(row)},
                                    allow_nan=False) + "\n" for row in rows)
        reports.append((name, ledger, summary, markdown))
    if inputs(cohort) != before:
        raise ValueError("cohort changed while scoring; retry after update completes")
    for name, ledger, summary, markdown in reports:
        atomic_write(out / name / "ledger.jsonl", ledger)
        atomic_write(out / name / "summary.json", json.dumps(summary, indent=2, allow_nan=False) + "\n")
        atomic_write(out / name / "summary.md", markdown)
        print(markdown, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cohort", type=Path, default=f2.COHORT)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(run(args.cohort, args.out))


if __name__ == "__main__":
    main()
