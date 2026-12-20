"""Live SPX entry-selection parity check.

Re-runs the fill-aware engine's entry selection on the chains the live bot captured at
each entry step (``data/chains-live/SPX/entry/<date>.jsonl``, written when
``execution.record_live_execution`` is on) and compares the result with the bot's
recorded ``entry_attempts`` in a close-out ``evidence.redacted.json``.

Two variants run on each step:

- ``engine``: the engine's own leg-quote rules (``entry.max_chain_snapshot_age_seconds``).
- ``live_filter``: only the legs the live bot accepts (``valid_pilot_leg``: SPXW PM series,
  quote age within ``execution.live_test_quote_max_age_seconds`` of the chain receipt).

Read-only: it reads two local files and writes an optional JSON report.

    uv run python -m butterfly_guy.research.entry_parity \\
        --entry-journal 2026-12-21.jsonl --evidence evidence.redacted.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from butterfly_guy.core.config import AppConfig, load_config
from butterfly_guy.data.chain_utils import valid_pilot_leg
from butterfly_guy.research.fill_aware.evidence import _fly_from_trade_row, _profile_from_config
from butterfly_guy.research.fill_aware.models import (
    ChainSnapshot,
    FlySpec,
    LegQuote,
    SessionProfile,
)
from butterfly_guy.research.fill_aware.selection import EntryEvaluation, evaluate_entry_snapshot
from butterfly_guy.research.fill_aware.timing import parse_utc

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = REPO_ROOT / "configs" / "config.yaml"
DEFAULT_PROFILE = REPO_ROOT / "docs" / "research" / "prereg" / "spx-fill-aware-v1-profile.json"
VARIANTS = ("engine", "live_filter")
PRICE_TOL = 0.005
TS_TOL_S = 0.001


def load_entry_journal(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _live_accepts(q: Mapping[str, Any], expiration: dt.date, received_at: dt.datetime,
                  max_age_s: float) -> bool:
    opt: dict[str, Any] = {"quoteTimeInLong": q.get("quote_time_ms"), "symbol": q.get("symbol")}
    if q.get("settlement_type") is not None:
        opt["settlementType"] = q["settlement_type"]
    return valid_pilot_leg(
        opt, "SPX", expiration, q["type"], float(q["strike"]), received_at, max_age_s
    )


def journal_snapshot(row: Mapping[str, Any], *, live_max_age_s: float | None = None
                     ) -> ChainSnapshot:
    """Build a ChainSnapshot from one entry-journal row (optionally with live's leg filter)."""
    expiration = dt.date.fromisoformat(row["expiration"])
    received_at = parse_utc(row["ts"])
    quotes: list[LegQuote] = []
    for q in row["quotes"]:
        if live_max_age_s is not None and not _live_accepts(
            q, expiration, received_at, live_max_age_s
        ):
            continue
        quote_ms = q.get("quote_time_ms")
        quotes.append(
            LegQuote(
                symbol=str(q.get("symbol") or ""),
                strike=float(q["strike"]),
                option_type=q["type"],
                expiration=expiration,
                bid=float(q["bid"]) if q.get("bid") is not None else float("nan"),
                ask=float(q["ask"]) if q.get("ask") is not None else float("nan"),
                mark=float(q["mark"]) if q.get("mark") is not None else float("nan"),
                open_interest=int(q.get("open_interest") or 0),
                volume=int(q.get("volume") or 0),
                iv=float(q.get("iv") or 0.0),
                event_ts=(
                    dt.datetime.fromtimestamp(quote_ms / 1000, tz=dt.timezone.utc)
                    if isinstance(quote_ms, (int, float))
                    else None
                ),
                snapshot_ts=received_at,
                receipt_ts=received_at,
                source="live_entry_chain",
            )
        )
    return ChainSnapshot(
        session_key=expiration.isoformat(),
        snapshot_ts=received_at,
        receipt_ts=received_at,
        event_ts=None,
        spot_price=float(row["spot"]),
        vix_price=float(row["vix"]) if row.get("vix") is not None else None,
        vix_ts=parse_utc(row["vix_ts"]) if row.get("vix_ts") else None,
        quotes=tuple(quotes),
        source="live_entry_chain",
        timing_basis="live_entry_chain_receipt",
    )


def _match_row(rows: Sequence[Mapping[str, Any]], attempt: Mapping[str, Any]
               ) -> Mapping[str, Any] | None:
    fetched = parse_utc(attempt["chain_fetched_at"])
    for row in rows:
        if int(row["step"]) == int(attempt["step"]) and abs(
            (parse_utc(row["ts"]) - fetched).total_seconds()
        ) <= TS_TOL_S:
            return row
    return None


def _evaluate(row: Mapping[str, Any], *, variant: str, step: int, locked: FlySpec | None,
              config: AppConfig, profile: SessionProfile) -> EntryEvaluation:
    live_age = profile.live_test_quote_max_age_seconds
    snapshot = journal_snapshot(row, live_max_age_s=live_age if variant == "live_filter" else None)
    # Direction is the live bot's recorded gap call; this check covers selection, not the gap.
    return evaluate_entry_snapshot(
        snapshot=snapshot,
        prev_close=1.0,
        daily_open=1.0 if row["direction"] == "CALL" else 0.0,
        config=config,
        profile=profile,
        step=step,
        locked_fly=locked,
        max_vix_age_s=float(config.entry.max_vix_age_seconds),
        max_quote_age_s=live_age if variant == "live_filter" else None,
        decision_ts=snapshot.receipt_ts,
    )


def _close(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(float(a) - float(b)) <= PRICE_TOL


def _bests(items: Sequence[Any]) -> list[tuple[int, float, float]]:
    out = []
    for c in items:
        if isinstance(c, Mapping):
            out.append((int(c["width"]), float(c["center"]), round(float(c["cost"]), 4)))
        else:
            out.append((int(c.wing_width), float(c.center_strike), round(float(c.cost), 4)))
    return sorted(out)


def compare_trade(trade: Mapping[str, Any], rows: Sequence[Mapping[str, Any]],
                  config: AppConfig, profile: SessionProfile) -> list[dict[str, Any]]:
    live_fly = _fly_from_trade_row(trade)
    results: list[dict[str, Any]] = []
    attempts = sorted(trade["metadata"].get("entry_attempts") or (), key=lambda a: a["step"])
    for attempt in attempts:
        step = int(attempt["step"])
        locked = bool(attempt.get("locked"))
        row = _match_row(rows, attempt)
        base = {
            "trade_id": trade["id"],
            "step": step,
            "chain_fetched_at": attempt["chain_fetched_at"],
            "locked": locked,
            "live": {
                "width": attempt.get("width"),
                "center": attempt.get("center"),
                "limit": attempt.get("limit"),
                "reward_risk": attempt.get("reward_risk"),
            },
        }
        if row is None:
            results.append({**base, "status": "NO_JOURNAL_ROW"})
            continue
        for variant in VARIANTS:
            ev = _evaluate(row, variant=variant, step=step,
                           locked=live_fly if locked else None, config=config, profile=profile)
            fly_match = ev.fly is not None and (
                int(ev.fly.wing_width) == int(attempt["width"])
                and float(ev.fly.center_strike) == float(attempt["center"])
            )
            limit_match = _close(ev.limit_price, attempt.get("limit"))
            bests_match = locked or _bests(ev.per_width_bests) == _bests(
                attempt.get("per_width_bests") or ()
            )
            results.append({
                **base,
                "variant": variant,
                "status": "MATCH" if fly_match and limit_match and bests_match else "MISMATCH",
                "fly_match": fly_match,
                "limit_match": limit_match,
                "per_width_bests_match": bests_match,
                "engine": {
                    "block_reason": ev.block_reason,
                    "width": ev.fly.wing_width if ev.fly else None,
                    "center": ev.fly.center_strike if ev.fly else None,
                    "limit": ev.limit_price,
                    "reward_risk": ev.candidate.reward_risk if ev.candidate else None,
                    "per_width_bests": _bests(ev.per_width_bests),
                },
                "live_per_width_bests": _bests(attempt.get("per_width_bests") or ()),
            })
    return results


def evaluate_unmatched_rows(rows: Sequence[Mapping[str, Any]], config: AppConfig,
                            profile: SessionProfile) -> list[dict[str, Any]]:
    """No live trade (e.g. a debit-cap block): report what the engine decides per row."""
    out = []
    for row in rows:
        for variant in VARIANTS:
            ev = _evaluate(row, variant=variant, step=int(row["step"]), locked=None,
                           config=config, profile=profile)
            out.append({
                "step": int(row["step"]),
                "chain_fetched_at": row["ts"],
                "variant": variant,
                "status": "NO_LIVE_TRADE",
                "engine": {
                    "block_reason": ev.block_reason,
                    "width": ev.fly.wing_width if ev.fly else None,
                    "center": ev.fly.center_strike if ev.fly else None,
                    "limit": ev.limit_price,
                },
            })
    return out


def run(entry_journal: Path, evidence: Path, config_path: Path, profile_path: Path
        ) -> dict[str, Any]:
    rows = load_entry_journal(entry_journal)
    if not rows:
        raise SystemExit(f"empty entry journal: {entry_journal}")
    session = rows[0]["expiration"]
    config = load_config(config_path)
    overrides = json.loads(profile_path.read_text(encoding="utf-8"))
    profile = _profile_from_config(
        session_key=session,
        config=config,
        entry_pricing=overrides.get("entry_pricing"),
        exit_pricing=overrides.get("exit_pricing"),
        commission_per_contract=overrides.get("commission_per_contract"),
        live_test_max_debit=overrides.get("live_test_max_debit"),
    )
    evidence_doc = json.loads(evidence.read_text(encoding="utf-8"))
    trades = [
        t for t in evidence_doc.get("trades") or ()
        if str(t.get("trade_date"))[:10] == session and t.get("underlying", "SPX") == "SPX"
    ]
    steps: list[dict[str, Any]] = []
    for trade in trades:
        steps.extend(compare_trade(trade, rows, config, profile))
    if not trades:
        steps = evaluate_unmatched_rows(rows, config, profile)
    compared = [s for s in steps if s["status"] in ("MATCH", "MISMATCH")]
    verdicts = {
        v: (
            "MATCH"
            if (vs := [s for s in compared if s["variant"] == v])
            and all(s["status"] == "MATCH" for s in vs)
            else "MISMATCH" if vs else "N/A"
        )
        for v in VARIANTS
    }
    return {
        "session": session,
        "journal_rows": len(rows),
        "live_trades": [t["id"] for t in trades],
        "verdicts": verdicts,
        "missing_journal_rows": sum(s["status"] == "NO_JOURNAL_ROW" for s in steps),
        "steps": steps,
    }


def _print(report: Mapping[str, Any]) -> None:
    print(f"session {report['session']}: {report['journal_rows']} journal rows, "
          f"live trades {report['live_trades'] or 'none'}")
    for s in report["steps"]:
        eng = s.get("engine") or {}
        live = s.get("live") or {}
        print(
            f"  step {s['step']} {s.get('variant', '-'):11} {s['status']:14} "
            f"live {live.get('width')}w/{live.get('center')} @ {live.get('limit')}  "
            f"engine {eng.get('width')}w/{eng.get('center')} @ {eng.get('limit')}"
            + (f" [{eng['block_reason']}]" if eng.get("block_reason") else "")
        )
    print(f"verdicts: {report['verdicts']}; missing journal rows: "
          f"{report['missing_journal_rows']}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--entry-journal", required=True, type=Path)
    p.add_argument("--evidence", required=True, type=Path)
    p.add_argument("--config", default=DEFAULT_CONFIG, type=Path)
    p.add_argument("--profile-overrides", default=DEFAULT_PROFILE, type=Path)
    p.add_argument("--out", type=Path, default=None, help="optional JSON report path")
    args = p.parse_args(argv)
    report = run(args.entry_journal, args.evidence, args.config, args.profile_overrides)
    _print(report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    compared = any(v != "N/A" for v in report["verdicts"].values())
    return 0 if not compared or "MATCH" in report["verdicts"].values() else 1


if __name__ == "__main__":
    sys.exit(main())
