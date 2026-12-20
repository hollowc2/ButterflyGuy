"""Live entry-selection parity checker on a real mini_spx chain written in entry-journal form."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from butterfly_guy.core.config import load_config
from butterfly_guy.research import entry_parity
from butterfly_guy.research.fill_aware.evidence import load_research_dataset_session

SESSION = dt.date(2026, 4, 16)


@pytest.fixture(scope="module")
def snapshot():
    cfg = load_config("configs/config.yaml")
    sim = load_research_dataset_session(Path("tests/fixtures/research/mini_spx"), SESSION, cfg)
    # 14:01 UTC: the engine picks 30w/7070 @ 2.85 over 40w/7080.
    return next(
        s for s in sim.chain_snapshots if (s.snapshot_ts.hour, s.snapshot_ts.minute) == (14, 1)
    )


def _row(snap, step: int, ts: dt.datetime, stale_strikes: tuple[float, ...] = ()) -> dict:
    return {
        "ts": ts.isoformat(),
        "spot_ts": ts.isoformat(),
        "spot": snap.spot_price,
        "vix": snap.vix_price,
        "vix_ts": ts.isoformat(),
        "direction": "CALL",
        "step": step,
        "entry_pricing": "mid_walk",
        "expiration": SESSION.isoformat(),
        "underlying": "SPX",
        "quotes": [
            {
                "strike": q.strike,
                "type": q.option_type,
                "symbol": q.symbol,
                "bid": q.bid,
                "ask": q.ask,
                "mark": q.mark,
                "quote_time_ms": int(
                    (ts.timestamp() - (30 if q.strike in stale_strikes else 2)) * 1000
                ),
                "settlement_type": "P",
            }
            for q in snap.quotes
        ],
    }


def _attempt(step: int, ts: dt.datetime, *, center: float = 7070.0, limit: float,
             locked: bool, bests: list[dict] | None = None) -> dict:
    return {
        "step": step,
        "chain_fetched_at": ts.isoformat(),
        "width": 30,
        "center": center,
        "limit": limit,
        "locked": locked,
        "reward_risk": 9.453,
        "per_width_bests": bests or [],
    }


def _write(tmp_path: Path, rows: list[dict], attempts: list[dict]) -> tuple[Path, Path]:
    journal = tmp_path / "entry.jsonl"
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    evidence = tmp_path / "evidence.redacted.json"
    trade = {
        "id": 100011,
        "trade_date": SESSION.isoformat(),
        "underlying": "SPX",
        "direction": "CALL",
        "wing_width": 30,
        "lower_strike": "7040",
        "center_strike": "7070",
        "upper_strike": "7100",
        "lower_symbol": "SPXW  260416C07040000",
        "center_symbol": "SPXW  260416C07070000",
        "upper_symbol": "SPXW  260416C07100000",
        "quantity": 1,
        "metadata": {"entry_attempts": attempts},
    }
    evidence.write_text(json.dumps({"trades": [trade]}), encoding="utf-8")
    return journal, evidence


BESTS = [
    {"width": 30, "center": 7070.0, "cost": 2.87, "reward_risk": 9.453},
    {"width": 40, "center": 7080.0, "cost": 3.37, "reward_risk": 10.8694},
]


def _main(journal: Path, evidence: Path, out: Path | None = None) -> int:
    argv = ["--entry-journal", str(journal), "--evidence", str(evidence)]
    return entry_parity.main(argv + (["--out", str(out)] if out else []))


def test_matching_live_steps_pass_both_variants(tmp_path: Path, snapshot) -> None:
    t0 = snapshot.receipt_ts
    t1 = t0 + dt.timedelta(seconds=15)
    journal, evidence = _write(
        tmp_path,
        [_row(snapshot, 0, t0), _row(snapshot, 1, t1)],
        [
            _attempt(0, t0, limit=2.85, locked=False, bests=BESTS),
            _attempt(1, t1, limit=2.90, locked=True),
        ],
    )
    out = tmp_path / "report.json"
    assert _main(journal, evidence, out) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["verdicts"] == {"engine": "MATCH", "live_filter": "MATCH"}
    assert report["missing_journal_rows"] == 0
    assert len(report["steps"]) == 4


def test_different_live_center_is_a_mismatch(tmp_path: Path, snapshot) -> None:
    t0 = snapshot.receipt_ts
    journal, evidence = _write(
        tmp_path,
        [_row(snapshot, 0, t0)],
        [_attempt(0, t0, center=7075.0, limit=2.85, locked=False, bests=BESTS)],
    )
    report = entry_parity.run(
        journal, evidence, entry_parity.DEFAULT_CONFIG, entry_parity.DEFAULT_PROFILE
    )
    assert report["verdicts"] == {"engine": "MISMATCH", "live_filter": "MISMATCH"}
    assert _main(journal, evidence) == 1


def test_stale_leg_separates_engine_from_live_filter(tmp_path: Path, snapshot) -> None:
    """A 30 s old center quote: the engine (180 s rule) keeps it, live (10 s) drops it."""
    t0 = snapshot.receipt_ts
    journal, evidence = _write(
        tmp_path,
        [_row(snapshot, 0, t0, stale_strikes=(7070.0,))],
        [_attempt(0, t0, limit=2.85, locked=False, bests=BESTS)],
    )
    report = entry_parity.run(
        journal, evidence, entry_parity.DEFAULT_CONFIG, entry_parity.DEFAULT_PROFILE
    )
    assert report["verdicts"] == {"engine": "MATCH", "live_filter": "MISMATCH"}
    live_filter = next(s for s in report["steps"] if s["variant"] == "live_filter")
    assert (live_filter["engine"]["width"], live_filter["engine"]["center"]) == (40, 7080.0)


def test_attempt_without_journal_row_is_reported(tmp_path: Path, snapshot) -> None:
    t0 = snapshot.receipt_ts
    journal, evidence = _write(
        tmp_path,
        [_row(snapshot, 0, t0)],
        [
            _attempt(0, t0, limit=2.85, locked=False, bests=BESTS),
            _attempt(1, t0 + dt.timedelta(seconds=15), limit=2.90, locked=True),
        ],
    )
    report = entry_parity.run(
        journal, evidence, entry_parity.DEFAULT_CONFIG, entry_parity.DEFAULT_PROFILE
    )
    assert report["missing_journal_rows"] == 1
    assert report["verdicts"]["engine"] == "MATCH"
