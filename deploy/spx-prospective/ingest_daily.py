#!/usr/bin/env python3
"""Daily ingestion for the frozen v3 SPX prospective study.

Pulls finalized five-second archives, exports new two-sided minute Schwab
chains from Helios, records official SPX closes, ingests causal RMS
observations, and runs the frozen evaluator/report. Read-only against Helios
except for the local study evidence directories.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
STUDY = REPO / "reports" / "research" / "spx-regime-adaptation-prospective-v3"
PROSPECTIVE = STUDY / "prospective.py"
ARCHIVE_DIR = REPO / "data" / "spx-subminute"
CACHE_ROOT = REPO / "data" / "research-prospective-minute"
DATASET_NAME = "spx_0dte_prospective"
DATASET_PATH = CACHE_ROOT / DATASET_NAME
OFFICIAL_CLOSES = STUDY / "official-closes.json"
INGESTION_LOG = STUDY / "daily-ingestion.jsonl"
REMOTE_HOST = "helios"
REMOTE_ARCHIVE_DIR = "/opt/butterflyguy/data/spx-subminute/"
DEFAULT_START = "2026-12-21"
ET = ZoneInfo("America/New_York")


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def log_event(payload: dict) -> None:
    INGESTION_LOG.parent.mkdir(parents=True, exist_ok=True)
    with INGESTION_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True, default=str) + "\n")


def run(
    cmd: list[str], *, cwd: Path | None = None, capture: bool = False
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd or REPO),
        text=True,
        capture_output=capture,
        check=False,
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
        "--include=*.jsonl.zst",
        "--include=*.manifest.json",
        "--exclude=*",
        remote,
        str(ARCHIVE_DIR) + "/",
    ]
    proc = run(cmd, capture=True)
    errors: list[str] = []
    if proc.returncode != 0:
        errors.append(f"rsync failed ({proc.returncode}): {proc.stderr.strip()}")
    synced = 0
    for zst in sorted(ARCHIVE_DIR.glob("*.jsonl.zst")):
        manifest_path = zst.with_suffix(".manifest.json")
        # Note Path.with_suffix replaces .zst, not .jsonl.zst.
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
        "uv",
        "run",
        "python",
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
    proc = run(base, capture=True)
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        # A holiday/weekend with no new sessions is expected when no dataset exists yet.
        if "no sessions exported" in message:
            errors.append(f"minute export had no sessions: {message}")
        else:
            errors.append(f"minute export failed ({proc.returncode}): {message}")
        log_event({"event": "minute_export_failed", "at": now_utc().isoformat(), "detail": message})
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


def ingest_minute_observations(end: dt.date) -> tuple[int, list[str]]:
    if not DATASET_PATH.exists():
        return 0, ["minute dataset not present after export"]
    sys.path.insert(0, str(STUDY))
    import prospective as p  # type: ignore

    p.ensure_state_journal()
    try:
        dataset = p.Dataset(DATASET_PATH)
        sessions = dataset.sessions()
    except Exception as exc:
        return 0, [f"cannot open minute dataset: {exc}"]
    added = 0
    errors: list[str] = []
    date_column = "date"
    if date_column not in sessions.columns:
        return 0, ["minute dataset sessions table has no date column"]
    for raw_date in sorted(sessions[date_column].dropna().unique()):
        d = (
            raw_date.date()
            if hasattr(raw_date, "date")
            else dt.date.fromisoformat(str(raw_date)[:10])
        )
        if d > end:
            continue
        try:
            obs = p.extract_minute_observation(DATASET_PATH, d)
            if obs is not None:
                before = p.load_state_observations()
                prior = next((r for r in before if r.get("date") == obs["date"]), None)
                unchanged = (
                    prior is not None
                    and str(prior.get("date")) == str(obs.get("date"))
                    and all(
                        abs(float(prior.get(k, "nan")) - float(obs.get(k, "nan"))) <= 1e-9
                        for k in ("spot", "straddle", "sigma", "official_close", "z")
                    )
                )
                if not unchanged:
                    p.append_state_observation(obs)
                    added += 1
        except Exception as exc:
            errors.append(f"observation ingest failed for {d}: {exc}")
    return added, errors


def write_official_closes(start: dt.date, end: dt.date) -> tuple[int, list[str]]:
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
    data = {}
    if OFFICIAL_CLOSES.exists():
        try:
            data = json.loads(OFFICIAL_CLOSES.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    if not isinstance(data, dict):
        data = {}
    count = 0
    for _, row in frame.iterrows():
        close = row.get("close")
        if close is None or not pd.notna(close):
            continue
        date_str = row["date"].isoformat()
        data[date_str] = {
            "official_close": float(close),
            "source": f"canonical_spx_minute_export:{DATASET_NAME}/daily_bars.parquet",
            "source_sha256": hashlib.sha256(bars_path.read_bytes()).hexdigest(),
        }
        count += 1
    OFFICIAL_CLOSES.parent.mkdir(parents=True, exist_ok=True)
    tmp = OFFICIAL_CLOSES.with_name(f".{OFFICIAL_CLOSES.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(OFFICIAL_CLOSES)
    return count, []


def run_evaluator(end: dt.date) -> tuple[int, list[str]]:
    errors: list[str] = []
    cmds = [
        ["uv", "run", "python", str(PROSPECTIVE), "verify"],
        [
            "uv",
            "run",
            "python",
            str(PROSPECTIVE),
            "run",
            "--all-new",
            "--minute-dataset",
            str(DATASET_PATH),
        ],
        ["uv", "run", "python", str(PROSPECTIVE), "report"],
    ]
    last_rc = 0
    for cmd in cmds:
        proc = run(cmd, capture=True)
        if proc.stdout.strip():
            print(proc.stdout.strip())
        last_rc = proc.returncode
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            errors.append(f"{' '.join(cmd)} failed ({proc.returncode}): {detail}")
            break
    return last_rc, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start-date", default=os.getenv("SPX_PROSPECTIVE_START_DATE", DEFAULT_START)
    )
    parser.add_argument("--end-date", default=None, help="ET session date; default today")
    parser.add_argument("--no-sync-archives", action="store_true")
    parser.add_argument("--no-export", action="store_true")
    parser.add_argument("--no-eval", action="store_true")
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
    errors: list[str] = []
    synced = 0
    observations_added = 0
    closes = 0
    eval_rc = 0
    try:
        if not args.no_sync_archives:
            synced, archive_errors = sync_archives()
            errors.extend(archive_errors)
        if not args.no_export:
            errors.extend(export_minute_dataset(start, end))
            observations_added, obs_errors = ingest_minute_observations(end)
            errors.extend(obs_errors)
            closes, close_errors = write_official_closes(start, end)
            errors.extend(close_errors)
        if not args.no_eval:
            eval_rc, eval_errors = run_evaluator(end)
            errors.extend(eval_errors)
    except Exception as exc:
        errors.append(f"unhandled ingestion error: {exc}")
        eval_rc = 1
    payload = {
        "event": "ingestion_run",
        "started_utc": started.isoformat(),
        "ended_utc": now_utc().isoformat(),
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "archives_verified": synced,
        "observations_added": observations_added,
        "official_close_dates": closes,
        "evaluator_rc": eval_rc,
        "errors": errors,
        "ok": not errors and eval_rc == 0,
    }
    log_event(payload)
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
