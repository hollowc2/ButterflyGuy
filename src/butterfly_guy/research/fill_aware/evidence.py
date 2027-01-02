"""Manifest verification and causal evidence/simulation loaders for fill-aware replay."""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import json
import math
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import yaml

from butterfly_guy.core.config import AppConfig
from butterfly_guy.research.dataset import Dataset
from butterfly_guy.research.fill_aware.models import (
    ChainSnapshot,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    RecordedSessionEvidence,
    SessionProfile,
    SimulationInput,
)
from butterfly_guy.research.fill_aware.timing import (
    build_fly_quote_snapshot,
    market_close_for_date,
    parse_utc,
    resolve_prev_close,
    resolve_snapshot_availability,
    session_date_et,
)

UTC = dt.timezone.utc
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=UTC)

ACTIVATED_PILOT_SESSIONS: tuple[str, ...] = (
    "2026-11-16",
    "2026-11-19",
    "2026-12-01",
    "2026-12-02",
    "2026-12-03",
    "2026-12-07",
    "2026-12-08",
    "2026-12-09",
    "2026-12-10",
    "2026-12-11",
    "2026-12-14",
    "2026-12-16",
)

CANONICAL_RELEASE_BY_SESSION: dict[str, tuple[str, str]] = {
    "2026-11-16": (
        "spx-live-test-20261116-24726176",
        "evidence-20261116T214500Z/evidence.redacted.json",
    ),
    "2026-11-19": (
        "spx-live-20261119-983ebc3",
        "evidence-20261119T211504Z/evidence.redacted.json",
    ),
    "2026-12-01": (
        "spx-live-20261201-b7ee64a",
        "recovery-20261201T2148/evidence.redacted.json",
    ),
    "2026-12-02": (
        "spx-live-20261202-d2df6f1",
        "evidence-20261202T214500Z/evidence.redacted.json",
    ),
    "2026-12-03": (
        "spx-live-20261203-3cb1396",
        "evidence-20261203T214500Z/evidence.redacted.json",
    ),
    "2026-12-07": (
        "spx-live-20261207-34ff9e3",
        "evidence-20261207T214500Z/evidence.redacted.json",
    ),
    "2026-12-08": (
        "spx-live-20261208-34ff9e3",
        "evidence-20261208T214500Z/evidence.redacted.json",
    ),
    "2026-12-09": (
        "spx-live-20261209-34ff9e3",
        "evidence-20261209T214500Z/evidence.redacted.json",
    ),
    "2026-12-10": (
        "spx-live-20261210-34ff9e3",
        "evidence-20261210T214500Z/evidence.redacted.json",
    ),
    "2026-12-11": (
        "spx-live-20261211-34ff9e3",
        "evidence-20261211T214500Z/evidence.redacted.json",
    ),
    "2026-12-14": (
        "spx-live-20261214-34ff9e3",
        "evidence-20261214T214500Z/evidence.redacted.json",
    ),
    "2026-12-16": (
        "spx-live-20261216-7b60684",
        "evidence-20261216T214500Z/evidence.redacted.json",
    ),
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_app_config_yaml(config_path: Path) -> AppConfig:
    raw_cfg = yaml.safe_load(config_path.read_text()) or {}
    return AppConfig.model_validate(raw_cfg)


def _resolve_audit_artifact_path(audit_root: Path, rel_path: str) -> Path:
    if len(audit_root.parents) >= 4 and audit_root.parents[2].name == "reports":
        return audit_root.parents[3] / rel_path
    marker = f"{audit_root.name}/"
    if marker in rel_path:
        return audit_root / rel_path.split(marker, 1)[1]
    return audit_root / rel_path


def verify_audit_manifest(audit_root: Path, repo_root: Path) -> dict[str, Any]:
    """Verify SHA-256 digests in ``reproducibility_manifest.json``.

    All ``audit_artifact_sha256`` entries are verified against ``audit_root``'s parent
    repository (raising ``ValueError`` on any missing file or hash mismatch).
    ``key_repo_sha256`` entries are checked against ``repo_root`` and reported
    separately as historical-vs-current mismatch metadata without raising.
    """
    audit_root = Path(audit_root)
    repo_root = Path(repo_root)
    manifest_path = audit_root / "reproducibility_manifest.json"
    if not manifest_path.exists():
        raise ValueError(f"reproducibility_manifest.json not found under {audit_root}")

    manifest = json.loads(manifest_path.read_text())
    audit_hashes: dict[str, str] = manifest.get("audit_artifact_sha256") or {}
    if not audit_hashes:
        raise ValueError("reproducibility_manifest.json missing audit_artifact_sha256 entries")

    for rel_path, expected_sha in sorted(audit_hashes.items()):
        target = _resolve_audit_artifact_path(audit_root, rel_path)
        if not target.exists():
            raise ValueError(f"missing audit artifact: {rel_path} (resolved {target})")
        actual_sha = _sha256_file(target)
        if actual_sha != expected_sha:
            raise ValueError(
                f"audit artifact sha256 mismatch for {rel_path}: "
                f"expected={expected_sha}, actual={actual_sha}"
            )

    key_repo_hashes: dict[str, str] = manifest.get("key_repo_sha256") or {}
    key_repo_mismatches: list[dict[str, str | None]] = []
    key_repo_matched = 0
    for rel_path, expected_sha in sorted(key_repo_hashes.items()):
        target = repo_root / rel_path
        if not target.exists():
            key_repo_mismatches.append(
                {
                    "path": rel_path,
                    "expected_sha256": expected_sha,
                    "actual_sha256": None,
                    "reason": "missing",
                }
            )
            continue
        actual_sha = _sha256_file(target)
        if actual_sha != expected_sha:
            key_repo_mismatches.append(
                {
                    "path": rel_path,
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                    "reason": "sha256_mismatch",
                }
            )
        else:
            key_repo_matched += 1

    return {
        "manifest_path": str(manifest_path),
        "run_id": manifest.get("run_id"),
        "git_head_sha": manifest.get("git_head_sha"),
        "audit_artifacts_verified": len(audit_hashes),
        "audit_artifacts_ok": True,
        "key_repo_checked": len(key_repo_hashes),
        "key_repo_matched": key_repo_matched,
        "key_repo_mismatches": key_repo_mismatches,
    }


def _profile_from_config(
    *,
    session_key: str,
    config: AppConfig,
    entry_pricing: Literal["ask", "mid_walk"] | None = None,
    exit_pricing: Literal["bid_ladder", "mid_capped_ladder", "mid_walk"] | None = None,
    commission_per_contract: float | None = None,
    live_test_max_debit: float | None = None,
    deployed_sha: str | None = None,
) -> SessionProfile:
    session_date = dt.date.fromisoformat(session_key)
    return SessionProfile(
        session_key=session_key,
        underlying=config.strategy.underlying,
        entry_pricing=entry_pricing or config.execution.entry_pricing,
        exit_pricing=exit_pricing or config.execution.exit_pricing,
        live_test_max_debit=(
            live_test_max_debit
            if live_test_max_debit is not None
            else float(config.execution.live_test_max_debit)
        ),
        paper_max_entry_debit=config.execution.paper_max_entry_debit,
        commission_per_contract=(
            float(commission_per_contract)
            if commission_per_contract is not None
            else float(config.execution.paper_commission_per_contract)
        ),
        entry_start_time=config.entry.start_time,
        entry_end_time=config.entry.end_time,
        entry_timezone=config.entry.timezone,
        market_close_et=market_close_for_date(session_date),
        price_ladder_step=float(config.execution.price_ladder_step),
        price_ladder_steps=int(config.execution.price_ladder_steps),
        retry_interval_seconds=int(config.execution.retry_interval_seconds),
        order_timeout_seconds=int(config.execution.order_timeout_seconds),
        entry_walk_interval_seconds=int(config.execution.entry_walk_interval_seconds),
        entry_walk_timeout_seconds=int(config.execution.entry_walk_timeout_seconds),
        live_test_quote_max_age_seconds=float(config.execution.live_test_quote_max_age_seconds),
        deployed_sha=deployed_sha,
    )


def _fly_from_trade_row(trade: Mapping[str, Any]) -> FlySpec:
    exp = dt.date.fromisoformat(str(trade["trade_date"])[:10])
    return FlySpec(
        underlying=str(trade.get("underlying") or "SPX"),
        expiration=exp,
        direction=trade["direction"],
        wing_width=int(trade["wing_width"]),
        lower_strike=float(trade["lower_strike"]),
        center_strike=float(trade["center_strike"]),
        upper_strike=float(trade["upper_strike"]),
        lower_symbol=str(trade.get("lower_symbol") or ""),
        center_symbol=str(trade.get("center_symbol") or ""),
        upper_symbol=str(trade.get("upper_symbol") or ""),
        quantity=int(trade.get("quantity") or 1),
    )


def _mark_only_leg(
    *,
    symbol: str,
    strike: float,
    fly: FlySpec,
    mark: float,
    ts: dt.datetime,
    source: str,
) -> LegQuote:
    return LegQuote(
        symbol=symbol,
        strike=strike,
        option_type=fly.direction,
        expiration=fly.expiration,
        bid=0.0,
        ask=0.0,
        mark=mark,
        snapshot_ts=ts,
        receipt_ts=ts,
        source=source,
        is_proxy=False,
    )


def _build_mark_only_fly_snapshots(
    rows: Sequence[Sequence[Any]],
    fly: FlySpec,
    source: str,
) -> tuple[FlyQuoteSnapshot, ...]:
    out: list[FlyQuoteSnapshot] = []
    for row in rows:
        ts_raw, lower_raw, center_raw, upper_raw = row
        ts = parse_utc(str(ts_raw))
        marks = (float(lower_raw), float(center_raw), float(upper_raw))
        reasons: list[str] = []
        for label, val in (("lower", marks[0]), ("center", marks[1]), ("upper", marks[2])):
            if not math.isfinite(val):
                reasons.append(f"non_finite_{label}_mark")
            elif val < 0.0:
                reasons.append(f"negative_{label}_mark")

        lower_leg = _mark_only_leg(
            symbol=fly.lower_symbol,
            strike=fly.lower_strike,
            fly=fly,
            mark=marks[0],
            ts=ts,
            source=source,
        )
        center_leg = _mark_only_leg(
            symbol=fly.center_symbol,
            strike=fly.center_strike,
            fly=fly,
            mark=marks[1],
            ts=ts,
            source=source,
        )
        upper_leg = _mark_only_leg(
            symbol=fly.upper_symbol,
            strike=fly.upper_strike,
            fly=fly,
            mark=marks[2],
            ts=ts,
            source=source,
        )
        out.append(
            FlyQuoteSnapshot(
                fly=fly,
                lower=lower_leg,
                center=center_leg,
                upper=upper_leg,
                event_ts=None,
                snapshot_ts=ts,
                receipt_ts=ts,
                source=source,
                spot_price=None,
                is_valid=len(reasons) == 0,
                rejection_reasons=tuple(reasons),
                is_proxy=False,
                selection_conditioned=True,
                has_bid_ask=False,
            )
        )
    out.sort(key=lambda s: s.receipt_ts)
    return tuple(out)


def load_dec01_fixture(
    evidence_path: Path,
    paths_path: Path,
    config_path: Path,
) -> tuple[RecordedSessionEvidence, dict[str, Any]]:
    """Load the 2026-12-01 fixture pair into ``RecordedSessionEvidence`` and parity metadata."""
    evidence = json.loads(Path(evidence_path).read_text())
    paths = json.loads(Path(paths_path).read_text())
    config = _load_app_config_yaml(Path(config_path))

    trade = dict(evidence["trades"][0])
    session_key = str(trade["trade_date"])[:10]
    fly = _fly_from_trade_row(trade)
    meta = trade.get("metadata") or {}
    if isinstance(meta, str):
        meta = json.loads(meta)

    entry_dt = parse_utc(trade["entry_time"])
    monitoring_stream = _build_mark_only_fly_snapshots(
        paths["monitoring"],
        fly,
        source="live_monitor_paths_fixture",
    )
    minute_db_stream = _build_mark_only_fly_snapshots(
        paths["minute"],
        fly,
        source="db_minute_paths_fixture",
    )

    first_monitor_poll_ts = next(
        (s.receipt_ts for s in monitoring_stream if s.receipt_ts > entry_dt),
        None,
    )
    pre_entry_monitor = sum(1 for s in monitoring_stream if s.receipt_ts <= entry_dt)
    pre_entry_minute = sum(1 for s in minute_db_stream if s.receipt_ts <= entry_dt)

    # Pre-2026-12-03 live commission was $1.15/contract (also recorded in fixture intents).
    fixture_comm = 1.15
    intents = tuple(evidence.get("intents") or ())
    if intents:
        obs0 = ((intents[0].get("candidate_snapshot") or {}).get("execution_observations") or [])
        if obs0 and obs0[0].get("paper_commission_per_contract") is not None:
            fixture_comm = float(obs0[0]["paper_commission_per_contract"])

    profile = _profile_from_config(
        session_key=session_key,
        config=config,
        entry_pricing="ask",
        exit_pricing="bid_ladder",
        commission_per_contract=fixture_comm,
        live_test_max_debit=4.00,
        deployed_sha="b7ee64a",
    )

    recorded = RecordedSessionEvidence(
        session_key=session_key,
        category="automated_pilot_filled",
        profile=profile,
        config=config,
        fly=fly,
        trade_row=trade,
        orders=tuple(evidence.get("orders") or ()),
        intents=intents,
        transactions=tuple(evidence.get("transactions") or ()),
        decision_log=(),
        daily_risk_state=None,
        monitoring_stream=monitoring_stream,
        post_exit_stream=(),
        minute_db_stream=minute_db_stream,
        official_close=None,
        selection_parity=meta.get("selection_parity"),
        first_monitor_poll_ts=first_monitor_poll_ts,
        broker_filled_at=entry_dt,
        coverage_notes=(
            "mark_only_paths_fixture_has_bid_ask_false",
            f"pre_entry_monitor_rows={pre_entry_monitor}",
            f"pre_entry_minute_rows={pre_entry_minute}",
        ),
    )

    parity_meta = {
        "session_key": session_key,
        "trade_id": trade["id"],
        "vix": meta.get("vix"),
        "entry_spot": meta.get("entry_spot"),
        "prev_close": meta.get("prev_close"),
        "per_width_bests": meta.get("per_width_bests"),
        "selection_parity": meta.get("selection_parity"),
        "exit_mark_parity": meta.get("exit_mark_parity"),
        "monitoring_rows_count": len(monitoring_stream),
        "minute_rows_count": len(minute_db_stream),
        "pre_entry_monitor_rows": pre_entry_monitor,
        "pre_entry_minute_rows": pre_entry_minute,
        "limitations": evidence.get("limitations", []),
    }
    return recorded, parity_meta


def _normalize_option_type(raw: str) -> Literal["CALL", "PUT"]:
    val = raw.strip().upper()
    if val in ("CALL", "C"):
        return "CALL"
    if val in ("PUT", "P"):
        return "PUT"
    raise ValueError(f"invalid option_type: {raw!r}")


def _opt_float_nan(value: Any) -> float:
    if value is None:
        return math.nan
    return float(value)


def _lookup_vix_le(
    vix_ts_list: list[dt.datetime],
    vix_series: list[tuple[dt.datetime, float, str]],
    target_ts: dt.datetime,
) -> tuple[float | None, dt.datetime | None]:
    if not vix_ts_list:
        return None, None
    idx = bisect_right(vix_ts_list, target_ts) - 1
    if idx < 0:
        return None, None
    ts, price, _ = vix_series[idx]
    return price, ts


def _parse_series(
    rows: Sequence[Any],
    default_source: str,
) -> tuple[tuple[dt.datetime, float, str], ...]:
    parsed: list[tuple[dt.datetime, float, str]] = []
    for row in rows:
        if isinstance(row, Mapping):
            ts = parse_utc(row["ts"])
            price = float(row["price"])
            source = str(row.get("source") or default_source)
        else:
            ts = parse_utc(row[0])
            price = float(row[1])
            source = str(row[2]) if len(row) > 2 and row[2] else default_source
        parsed.append((ts, price, source))
    parsed.sort(key=lambda item: item[0])
    return tuple(parsed)


def load_standalone_session_json(path: Path, config: AppConfig) -> SimulationInput:
    """Load a portable standalone historical session JSON bundle into ``SimulationInput``."""
    payload = json.loads(Path(path).read_text())

    raw_snaps = payload.get("chain_snapshots") or []
    session_key = payload.get("session_key")
    if not session_key:
        if not raw_snaps:
            raise ValueError("standalone session JSON missing session_key and chain_snapshots")
        first_ts = parse_utc(raw_snaps[0].get("snapshot_ts") or raw_snaps[0].get("snapshot_time"))
        session_key = session_date_et(first_ts).isoformat()
    session_date = dt.date.fromisoformat(str(session_key)[:10])

    prof_overrides = payload.get("profile") or {}
    profile = _profile_from_config(
        session_key=session_date.isoformat(),
        config=config,
        entry_pricing=prof_overrides.get("entry_pricing"),
        exit_pricing=prof_overrides.get("exit_pricing"),
        commission_per_contract=prof_overrides.get("commission_per_contract"),
        live_test_max_debit=prof_overrides.get("live_test_max_debit"),
        deployed_sha=prof_overrides.get("deployed_sha"),
    )
    if prof_overrides:
        allowed_fields = {
            "entry_start_time",
            "entry_end_time",
            "entry_timezone",
            "paper_max_entry_debit",
            "price_ladder_step",
            "price_ladder_steps",
            "retry_interval_seconds",
            "order_timeout_seconds",
            "entry_walk_interval_seconds",
            "entry_walk_timeout_seconds",
            "live_test_quote_max_age_seconds",
            "monitor_start_delay_s",
        }
        updates = {k: prof_overrides[k] for k in allowed_fields if k in prof_overrides}
        if updates:
            profile = SessionProfile(**{**profile.__dict__, **updates})

    raw_bars = payload.get("prev_close_bars") or []
    prev_bars_list: list[tuple[dt.date, float]] = []
    for item in raw_bars:
        if isinstance(item, Mapping):
            bar_d = dt.date.fromisoformat(str(item["date"])[:10])
            bar_c = float(item["close"])
        else:
            bar_d = dt.date.fromisoformat(str(item[0])[:10])
            bar_c = float(item[1])
        prev_bars_list.append((bar_d, bar_c))
    prev_bars_list.sort(key=lambda b: b[0])

    spot_series = _parse_series(payload.get("spot_series") or (), "standalone_spot")
    vix_series = _parse_series(payload.get("vix_series") or (), "standalone_vix")
    vix_ts_list = [item[0] for item in vix_series]

    snapshots: list[ChainSnapshot] = []
    coverage_notes: list[str] = list(payload.get("coverage_notes") or ())
    any_proxy = False

    for snap_raw in raw_snaps:
        raw_snap_ts = snap_raw.get("snapshot_ts") or snap_raw.get("snapshot_time")
        if raw_snap_ts is None:
            raise ValueError("chain snapshot missing snapshot_ts")
        snapshot_ts = parse_utc(raw_snap_ts)

        proxy_notes = list(snap_raw.get("proxy_notes") or ())
        if snap_raw.get("receipt_ts") is not None:
            receipt_ts = parse_utc(snap_raw["receipt_ts"])
            timing_basis = str(snap_raw.get("timing_basis") or "explicit_receipt_ts")
            is_proxy = bool(snap_raw.get("is_proxy", False))
        elif any(
            snap_raw.get(k) is not None
            for k in (
                "chain_fetch_completed_at",
                "spot_fetch_completed_at",
                "vix_fetch_completed_at",
            )
        ):
            _, receipt_ts, timing_basis, meta_notes = resolve_snapshot_availability(
                {**snap_raw, "snapshot_time": snapshot_ts}
            )
            is_proxy = timing_basis != "fetch_completed_max"
            proxy_notes.extend(meta_notes)
        else:
            receipt_ts = snapshot_ts
            timing_basis = str(snap_raw.get("timing_basis") or "snapshot_ts_proxy")
            is_proxy = bool(snap_raw.get("is_proxy", True))
            if "snapshot_ts_proxy_missing_receipt_ts" not in proxy_notes:
                proxy_notes.append("snapshot_ts_proxy_missing_receipt_ts")

        if is_proxy:
            any_proxy = True

        event_ts = parse_utc(snap_raw["event_ts"]) if snap_raw.get("event_ts") else None
        source = str(snap_raw.get("source") or "standalone_json")
        vix_price = (
            float(snap_raw["vix_price"]) if snap_raw.get("vix_price") is not None else None
        )
        vix_ts = parse_utc(snap_raw["vix_ts"]) if snap_raw.get("vix_ts") else None
        if vix_price is None and vix_series:
            vix_price, vix_ts = _lookup_vix_le(vix_ts_list, list(vix_series), snapshot_ts)

        quotes: list[LegQuote] = []
        for q in snap_raw.get("quotes") or ():
            q_exp = (
                dt.date.fromisoformat(str(q["expiration"])[:10])
                if q.get("expiration")
                else session_date
            )
            q_event_ts = parse_utc(q["event_ts"]) if q.get("event_ts") else event_ts
            q_snap_ts = parse_utc(q["snapshot_ts"]) if q.get("snapshot_ts") else snapshot_ts
            q_rec_ts = parse_utc(q["receipt_ts"]) if q.get("receipt_ts") else receipt_ts
            quotes.append(
                LegQuote(
                    symbol=str(q.get("symbol") or ""),
                    strike=float(q["strike"]),
                    option_type=_normalize_option_type(str(q["option_type"])),
                    expiration=q_exp,
                    bid=_opt_float_nan(q.get("bid")),
                    ask=_opt_float_nan(q.get("ask")),
                    mark=_opt_float_nan(q.get("mark")),
                    open_interest=int(q.get("open_interest") or 0),
                    volume=int(q.get("volume") or 0),
                    iv=float(q.get("iv") or 0.0),
                    event_ts=q_event_ts,
                    snapshot_ts=q_snap_ts,
                    receipt_ts=q_rec_ts,
                    source=str(q.get("source") or source),
                    is_proxy=bool(q.get("is_proxy", is_proxy)),
                )
            )

        snapshots.append(
            ChainSnapshot(
                session_key=session_date.isoformat(),
                snapshot_ts=snapshot_ts,
                receipt_ts=receipt_ts,
                event_ts=event_ts,
                spot_price=float(snap_raw["spot_price"]),
                vix_price=vix_price,
                vix_ts=vix_ts,
                quotes=tuple(quotes),
                source=source,
                timing_basis=timing_basis,
                has_gateway_ages=bool(snap_raw.get("has_gateway_ages", event_ts is not None)),
                is_proxy=is_proxy,
                proxy_notes=tuple(dict.fromkeys(proxy_notes)),
            )
        )

    snapshots.sort(key=lambda s: (s.receipt_ts, s.snapshot_ts))
    if any_proxy and "proxy_snapshot_ts_used" not in coverage_notes:
        coverage_notes.append("proxy_snapshot_ts_used")

    return SimulationInput(
        session_key=session_date.isoformat(),
        profile=profile,
        config=config,
        daily_open=float(payload["daily_open"]) if payload.get("daily_open") is not None else None,
        prev_close_bars=tuple(prev_bars_list),
        vix_prev_close=(
            float(payload["vix_prev_close"]) if payload.get("vix_prev_close") is not None else None
        ),
        official_close=(
            float(payload["official_close"]) if payload.get("official_close") is not None else None
        ),
        chain_snapshots=tuple(snapshots),
        spot_series=spot_series,
        vix_series=vix_series,
        coverage_notes=tuple(coverage_notes),
        optional_held_streams={},
    )


def _occ_symbol(
    root: str,
    expiration: dt.date,
    option_type: Literal["CALL", "PUT"],
    strike: float,
) -> str:
    cp = "C" if option_type == "CALL" else "P"
    return f"{root:<6}{expiration:%y%m%d}{cp}{round(strike * 1000):08d}"


def load_research_dataset_session(
    dataset_dir: Path,
    session_date: dt.date,
    config: AppConfig,
) -> SimulationInput:
    """Load one session from a ``Dataset`` Parquet directory into a pure ``SimulationInput``."""
    ds = Dataset(Path(dataset_dir))
    underlying = ds.manifest.underlying or config.strategy.underlying
    session_key = session_date.isoformat()

    bars_df = ds.daily_bars()
    u_bars = bars_df[bars_df["underlying"] == underlying]
    prev_close_bars = tuple(
        sorted(
            (
                (row.date, float(row.close))
                for row in u_bars.itertuples(index=False)
                if row.date < session_date and math.isfinite(float(row.close))
            ),
            key=lambda item: item[0],
        )
    )
    today_bar = u_bars[u_bars["date"] == session_date]
    daily_open = (
        float(today_bar["open"].iloc[0])
        if not today_bar.empty and math.isfinite(float(today_bar["open"].iloc[0]))
        else None
    )
    official_close = (
        float(today_bar["close"].iloc[0])
        if not today_bar.empty and math.isfinite(float(today_bar["close"].iloc[0]))
        else None
    )

    vix_bars = bars_df[bars_df["underlying"] == "$VIX"]
    vix_bar_pairs = [
        (row.date, float(row.close))
        for row in vix_bars.itertuples(index=False)
        if row.date < session_date and math.isfinite(float(row.close))
    ]
    vix_prev_close, _ = resolve_prev_close(session_date, vix_bar_pairs, "trading_day_only")
    if vix_prev_close is None and vix_bar_pairs:
        vix_prev_close, _ = resolve_prev_close(session_date, vix_bar_pairs, "latest_prior_row")

    spx_ts_us, spx_px = ds.spot_ticks(underlying)
    spot_series: list[tuple[dt.datetime, float, str]] = []
    for ts_us, px in zip(spx_ts_us.tolist(), spx_px.tolist(), strict=True):
        ts_utc = _EPOCH + dt.timedelta(microseconds=int(ts_us))
        if session_date_et(ts_utc) == session_date:
            spot_series.append((ts_utc, float(px), "dataset_spot_ticks"))

    vix_ts_us, vix_px = ds.spot_ticks("$VIX")
    vix_series: list[tuple[dt.datetime, float, str]] = []
    for ts_us, px in zip(vix_ts_us.tolist(), vix_px.tolist(), strict=True):
        ts_utc = _EPOCH + dt.timedelta(microseconds=int(ts_us))
        if session_date_et(ts_utc) == session_date:
            vix_series.append((ts_utc, float(px), "dataset_spot_ticks"))
    vix_series.sort(key=lambda item: item[0])
    vix_ts_list = [item[0] for item in vix_series]

    chain = ds.chain(session_date)
    expiration = chain.expiration or session_date
    opt_root = chain.option_root or ("SPXW" if underlying == "SPX" else underlying)
    has_quote_age = "C_quote_age_s" in chain.fields or "P_quote_age_s" in chain.fields
    has_oi = "C_open_interest" in chain.fields or "P_open_interest" in chain.fields

    strikes_list = [float(s) for s in chain.strikes.tolist()]
    sym_cache: dict[tuple[Literal["CALL", "PUT"], float], str] = {
        (opt_type, strike): _occ_symbol(opt_root, expiration, opt_type, strike)
        for opt_type in ("CALL", "PUT")
        for strike in strikes_list
    }

    snapshots: list[ChainSnapshot] = []
    n_ts = len(chain.ts)
    n_k = len(strikes_list)

    for ti in range(n_ts):
        ts_utc = _EPOCH + dt.timedelta(microseconds=int(chain.ts[ti]))
        spot_val = float(chain.spot[ti])
        vix_val, vix_ts_val = _lookup_vix_le(vix_ts_list, vix_series, ts_utc)

        legs: list[LegQuote] = []
        for short_type, opt_type in (("C", "CALL"), ("P", "PUT")):
            bids = chain.fields[f"{short_type}_bid"][ti]
            asks = chain.fields[f"{short_type}_ask"][ti]
            marks = chain.fields[f"{short_type}_mark"][ti]
            ivs = chain.fields[f"{short_type}_iv"][ti]
            ages = chain.fields.get(f"{short_type}_quote_age_s")
            ois = chain.fields.get(f"{short_type}_open_interest")

            for ki in range(n_k):
                bid_v = float(bids[ki])
                ask_v = float(asks[ki])
                mark_v = float(marks[ki])
                if math.isnan(bid_v) and math.isnan(ask_v) and math.isnan(mark_v):
                    continue
                iv_raw = float(ivs[ki])
                iv_v = iv_raw if math.isfinite(iv_raw) else 0.0
                oi_v = int(ois[ti, ki]) if (has_oi and ois is not None) else 0
                ev_ts: dt.datetime | None = None
                if ages is not None:
                    age_val = float(ages[ti, ki])
                    if math.isfinite(age_val) and age_val >= 0.0:
                        ev_ts = ts_utc - dt.timedelta(seconds=age_val)
                strike = strikes_list[ki]
                legs.append(
                    LegQuote(
                        symbol=sym_cache[(opt_type, strike)],
                        strike=strike,
                        option_type=opt_type,
                        expiration=expiration,
                        bid=bid_v,
                        ask=ask_v,
                        mark=mark_v,
                        open_interest=oi_v,
                        volume=0,
                        iv=iv_v,
                        event_ts=ev_ts,
                        snapshot_ts=ts_utc,
                        receipt_ts=ts_utc,
                        source=f"dataset:{ds.name}",
                        is_proxy=True,
                    )
                )

        snapshots.append(
            ChainSnapshot(
                session_key=session_key,
                snapshot_ts=ts_utc,
                receipt_ts=ts_utc,
                event_ts=None,
                spot_price=spot_val,
                vix_price=vix_val,
                vix_ts=vix_ts_val,
                quotes=tuple(legs),
                source=f"dataset:{ds.name}",
                timing_basis="snapshot_ts_proxy",
                has_gateway_ages=has_quote_age,
                is_proxy=True,
                proxy_notes=("dataset_parquet_no_fetch_completed_ts",),
            )
        )

    profile = _profile_from_config(session_key=session_key, config=config)
    return SimulationInput(
        session_key=session_key,
        profile=profile,
        config=config,
        daily_open=daily_open,
        prev_close_bars=prev_close_bars,
        vix_prev_close=vix_prev_close,
        official_close=official_close,
        chain_snapshots=tuple(snapshots),
        spot_series=tuple(spot_series),
        vix_series=tuple(vix_series),
        coverage_notes=(
            f"dataset_name={ds.name}",
            f"dataset_hash={ds.hash}",
            "proxy_snapshot_ts_used_no_fetch_completed_at",
        ),
        optional_held_streams={},
    )


def _extract_preopen_session_profile(
    session_key: str,
    manifest_session: Mapping[str, Any],
    release_entry: Mapping[str, Any],
    config: AppConfig,
) -> SessionProfile:
    ja = release_entry.get("json_artifacts") or {}
    sched = ja.get("scheduled-session.json") or ja.get("prepared-session.json") or {}
    scope = sched.get("scope") if isinstance(sched.get("scope"), Mapping) else sched

    entry_raw = str(scope.get("entry_rule") or manifest_session.get("entry_rule") or "ask").lower()
    entry_pricing: Literal["ask", "mid_walk"] = "mid_walk" if "mid_walk" in entry_raw else "ask"

    exit_raw = str(
        scope.get("exit_rule") or manifest_session.get("exit_rule") or "bid_ladder"
    ).lower()
    if "mid_walk" in exit_raw:
        exit_pricing: Literal["bid_ladder", "mid_capped_ladder", "mid_walk"] = "mid_walk"
    elif "mid_capped_ladder" in exit_raw:
        exit_pricing = "mid_capped_ladder"
    else:
        exit_pricing = "bid_ladder"

    max_debit_raw = scope.get("max_entry_debit_points")
    if max_debit_raw is None:
        max_debit_raw = manifest_session.get("live_test_max_debit", 4.00)

    default_comm = 1.15 if session_key < "2026-12-03" else 1.22
    comm = float(manifest_session.get("paper_commission_per_contract") or default_comm)
    deployed_sha = manifest_session.get("deployed_sha")

    return _profile_from_config(
        session_key=session_key,
        config=config,
        entry_pricing=entry_pricing,
        exit_pricing=exit_pricing,
        commission_per_contract=comm,
        live_test_max_debit=float(max_debit_raw),
        deployed_sha=str(deployed_sha) if deployed_sha else None,
    )


def _build_live_fly_stream(
    rows_by_ts: Mapping[str, Sequence[Mapping[str, Any]]],
    fly: FlySpec,
    source: str,
) -> tuple[FlyQuoteSnapshot, ...]:
    snaps: list[FlyQuoteSnapshot] = []
    for ts_str in sorted(rows_by_ts.keys(), key=parse_utc):
        ts_utc = parse_utc(ts_str)
        raw_rows = rows_by_ts[ts_str]
        spot_price = (
            float(raw_rows[0]["spot_price"])
            if raw_rows and raw_rows[0].get("spot_price") is not None
            else None
        )
        legs = [
            LegQuote(
                symbol=str(r.get("symbol") or ""),
                strike=float(r["strike"]),
                option_type=_normalize_option_type(str(r["option_type"])),
                expiration=dt.date.fromisoformat(str(r["expiration"])[:10]),
                bid=_opt_float_nan(r.get("bid")),
                ask=_opt_float_nan(r.get("ask")),
                mark=_opt_float_nan(r.get("mark")),
                snapshot_ts=ts_utc,
                receipt_ts=ts_utc,
                source=source,
                is_proxy=False,
            )
            for r in raw_rows
        ]
        snaps.append(
            build_fly_quote_snapshot(
                fly,
                legs,
                receipt_ts=ts_utc,
                snapshot_ts=ts_utc,
                event_ts=None,
                source=source,
                spot_price=spot_price,
                enforce_symbols=True,
                selection_conditioned=True,
            )
        )
    snaps.sort(key=lambda s: s.receipt_ts)
    return tuple(snaps)


def _dedupe_combined_stream(
    primary: Sequence[FlyQuoteSnapshot],
    secondary: Sequence[FlyQuoteSnapshot],
) -> tuple[FlyQuoteSnapshot, ...]:
    by_ts: dict[dt.datetime, FlyQuoteSnapshot] = {}
    for snap in primary:
        by_ts[snap.receipt_ts] = snap
    for snap in secondary:
        if snap.receipt_ts not in by_ts:
            by_ts[snap.receipt_ts] = snap
    return tuple(by_ts[k] for k in sorted(by_ts))


def load_pilot_audit_bundle(
    audit_root: Path,
    repo_root: Path,
    config: AppConfig,
) -> dict[str, Any]:
    """Load and verify the frozen 12-session SPX live-pilot audit bundle.

    Strictly separates Mode 1 ``recorded_evidence`` from sanitized Mode 2
    ``simulation_inputs`` (which contain zero live trades, orders, signals, or
    monitoring quotes) and keeps live held streams in ``opt_in_held_streams``.
    """
    audit_root = Path(audit_root)
    repo_root = Path(repo_root)
    manifest_verification = verify_audit_manifest(audit_root, repo_root)

    inputs_dir = audit_root / "inputs_helios_redacted"
    manifest_phase0 = json.loads((audit_root / "manifest_phase0.json").read_text())
    with gzip.open(inputs_dir / "helios_core_20261218.json.gz", "rt") as fh:
        helios_core = json.load(fh)
    with gzip.open(inputs_dir / "chains_full_pilot.json.gz", "rt") as fh:
        chains_full = json.load(fh)["chains_full_session_near_spot"]
    release_meta = json.loads((inputs_dir / "helios_release_metadata.json").read_text())
    accounting_json = json.loads((audit_root / "ws1_live_evidence" / "accounting.json").read_text())
    baseline_results = json.loads(
        (audit_root / "ws2_baseline_replay" / "baseline_results.json").read_text()
    )
    research_core_results = json.loads(
        (audit_root / "ws2_baseline_replay" / "research_core_results.json").read_text()
    )

    audit_session_comparison: dict[str, dict[str, Any]] = {}
    with (audit_root / "session_comparison.csv").open("r", newline="") as fh:
        for row in csv.DictReader(fh):
            audit_session_comparison[row["session_key"]] = dict(row)

    live_db = helios_core["butterfly_guy_spx_live"]
    paper_db = helios_core["butterfly_guy"]

    # Exclude live trade 415 (2026-11-16 pre-DB-split) from paper trades cleanly.
    paper_trades_by_date = {
        str(t["trade_date"])[:10]: t
        for t in paper_db["trades"]
        if int(t["id"]) != 415
    }
    _ = paper_trades_by_date  # retained only as deduplication guard verification

    live_trades_by_date = {str(t["trade_date"])[:10]: t for t in live_db["trades"]}
    live_risk_by_date = {str(r["trade_date"])[:10]: r for r in live_db["daily_risk_state"]}

    intents_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_intent_ids: set[int] = set()
    for intent in live_db["intents"]:
        iid = int(intent["id"])
        if iid not in seen_intent_ids:
            seen_intent_ids.add(iid)
            intents_by_date[str(intent["trade_date"])[:10]].append(intent)
    for d in intents_by_date:
        intents_by_date[d].sort(key=lambda item: int(item["id"]))

    live_dlog_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in live_db["decision_log"]:
        ts_utc = parse_utc(row["ts"])
        live_dlog_by_date[session_date_et(ts_utc).isoformat()].append(row)
    for d in live_dlog_by_date:
        live_dlog_by_date[d].sort(key=lambda r: (parse_utc(r["ts"]), int(r.get("id") or 0)))

    mon_by_tid: dict[int, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in live_db["monitoring_leg_quotes"]:
        mon_by_tid[int(row["trade_id"])][row["ts"]].append(row)

    post_by_tid: dict[int, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in live_db["post_exit_leg_quotes"]:
        post_by_tid[int(row["trade_id"])][row["ts"]].append(row)

    # Index pure market-data tables from paper_db (zero live trades/orders/signals).
    meta_by_date_snap: dict[str, dict[dt.datetime, dict[str, Any]]] = defaultdict(dict)
    for row in paper_db["chain_snapshot_meta"]:
        if row.get("underlying", "SPX") == "SPX":
            meta_by_date_snap[str(row["expiration"])[:10]][parse_utc(row["snapshot_time"])] = row

    spx_daily_bars: list[tuple[dt.date, float, float | None]] = []
    vix_daily_bars: list[tuple[dt.date, float]] = []
    for row in paper_db["daily_bars"]:
        d_val = dt.date.fromisoformat(str(row["date"])[:10])
        close_v = float(row["close"])
        open_v = float(row["open"]) if row.get("open") is not None else None
        if row["underlying"] == "SPX":
            spx_daily_bars.append((d_val, close_v, open_v))
        elif row["underlying"] == "$VIX":
            vix_daily_bars.append((d_val, close_v))
    spx_daily_bars.sort(key=lambda item: item[0])
    vix_daily_bars.sort(key=lambda item: item[0])

    spx_spot_by_date: dict[str, list[tuple[dt.datetime, float, str]]] = defaultdict(list)
    vix_spot_by_date: dict[str, list[tuple[dt.datetime, float, str]]] = defaultdict(list)
    for row in paper_db["spot_prices"]:
        ts_utc = parse_utc(row["ts"])
        d_key = session_date_et(ts_utc).isoformat()
        src = str(row.get("source") or "db_spot_prices")
        px = float(row["price"])
        if row["underlying"] == "SPX":
            spx_spot_by_date[d_key].append((ts_utc, px, src))
        elif row["underlying"] == "$VIX":
            vix_spot_by_date[d_key].append((ts_utc, px, src))
    for d in spx_spot_by_date:
        spx_spot_by_date[d].sort(key=lambda item: item[0])
    for d in vix_spot_by_date:
        vix_spot_by_date[d].sort(key=lambda item: item[0])

    manifest_sessions = {
        s["session_key"]: s
        for s in manifest_phase0["sessions"]
        if s.get("activated") and str(s.get("category", "")).startswith("automated_pilot")
    }
    if set(manifest_sessions.keys()) != set(ACTIVATED_PILOT_SESSIONS):
        raise ValueError(
            f"unexpected activated pilot sessions: {sorted(manifest_sessions.keys())}"
        )

    recorded_evidence: dict[str, RecordedSessionEvidence] = {}
    simulation_inputs: dict[str, SimulationInput] = {}
    opt_in_held_streams: dict[str, dict[tuple[str, str, str], tuple[FlyQuoteSnapshot, ...]]] = {}

    for session_key in ACTIVATED_PILOT_SESSIONS:
        session_date = dt.date.fromisoformat(session_key)
        m_sess = manifest_sessions[session_key]
        rel_key, ev_artifact_key = CANONICAL_RELEASE_BY_SESSION[session_key]
        rel_entry = release_meta[rel_key]
        profile = _extract_preopen_session_profile(session_key, m_sess, rel_entry, config)

        # Market-only data for Mode 2 SimulationInput
        daily_open = next(
            (open_v for d_val, _, open_v in spx_daily_bars if d_val == session_date),
            None,
        )
        official_close = next(
            (close_v for d_val, close_v, _ in spx_daily_bars if d_val == session_date),
            None,
        )
        prev_close_bars = tuple(
            (d_val, close_v) for d_val, close_v, _ in spx_daily_bars if d_val < session_date
        )
        vix_prev_close, _ = resolve_prev_close(session_date, vix_daily_bars, "trading_day_only")
        if vix_prev_close is None:
            vix_prev_close, _ = resolve_prev_close(session_date, vix_daily_bars, "latest_prior_row")

        spot_series = tuple(spx_spot_by_date.get(session_key, ()))
        vix_series = tuple(vix_spot_by_date.get(session_key, ()))
        vix_ts_list = [item[0] for item in vix_series]

        rows_by_snap: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in chains_full.get(session_key, ()):
            rows_by_snap[str(row["snapshot_time"])].append(row)

        chain_snapshots: list[ChainSnapshot] = []
        date_meta = meta_by_date_snap.get(session_key, {})
        proxy_count = 0
        for snap_str in sorted(rows_by_snap.keys(), key=parse_utc):
            snap_rows = rows_by_snap[snap_str]
            meta_row = date_meta.get(parse_utc(snap_str))
            if meta_row is not None:
                snapshot_ts, receipt_ts, timing_basis, meta_notes = resolve_snapshot_availability(
                    meta_row
                )
                chain_event_ts = (
                    parse_utc(meta_row["chain_event_ts"])
                    if meta_row.get("chain_event_ts")
                    else None
                )
                chain_source = str(meta_row.get("chain_source") or "db_option_chain_snapshots")
                is_proxy = timing_basis != "fetch_completed_max"
            else:
                snapshot_ts = parse_utc(snap_str)
                receipt_ts = snapshot_ts
                timing_basis = "snapshot_ts_proxy"
                meta_notes = ("missing_chain_snapshot_meta_row",)
                chain_event_ts = None
                chain_source = "db_option_chain_snapshots"
                is_proxy = True

            spot_val = float(snap_rows[0]["spot_price"])
            vix_val, vix_ts_val = _lookup_vix_le(vix_ts_list, list(vix_series), snapshot_ts)
            # VIX can come from an earlier pass whose fetch finished after this
            # pass began. Keep its recorded label for the historical comparator,
            # but delay the causal decision until that observation was received.
            if vix_ts_val is not None:
                vix_meta = date_meta.get(vix_ts_val, {})
                vix_completed = vix_meta.get("vix_fetch_completed_at")
                if vix_completed is None:
                    is_proxy = True
                    meta_notes += ("selected_vix_receipt_unknown",)
                else:
                    vix_receipt = parse_utc(vix_completed)
                    if vix_receipt < vix_ts_val:
                        is_proxy = True
                        meta_notes += ("selected_vix_receipt_before_snapshot",)
                    receipt_ts = max(receipt_ts, vix_receipt)
            if is_proxy:
                proxy_count += 1

            has_gw_ages = chain_event_ts is not None
            legs: list[LegQuote] = []
            for r in snap_rows:
                raw_ev = r.get("quote_event_ts")
                q_ev = parse_utc(raw_ev) if raw_ev else None
                if q_ev is not None:
                    has_gw_ages = True
                legs.append(
                    LegQuote(
                        symbol=str(r.get("symbol") or ""),
                        strike=float(r["strike"]),
                        option_type=_normalize_option_type(str(r["option_type"])),
                        expiration=session_date,
                        bid=_opt_float_nan(r.get("bid")),
                        ask=_opt_float_nan(r.get("ask")),
                        mark=_opt_float_nan(r.get("mark")),
                        open_interest=int(r.get("open_interest") or 0),
                        volume=int(r.get("volume") or 0),
                        iv=float(r["iv"]) if r.get("iv") is not None else 0.0,
                        event_ts=q_ev,
                        snapshot_ts=snapshot_ts,
                        receipt_ts=receipt_ts,
                        source=chain_source,
                        is_proxy=is_proxy,
                    )
                )

            chain_snapshots.append(
                ChainSnapshot(
                    session_key=session_key,
                    snapshot_ts=snapshot_ts,
                    receipt_ts=receipt_ts,
                    event_ts=chain_event_ts,
                    spot_price=spot_val,
                    vix_price=vix_val,
                    vix_ts=vix_ts_val,
                    quotes=tuple(legs),
                    source=chain_source,
                    timing_basis=timing_basis,
                    has_gateway_ages=has_gw_ages,
                    is_proxy=is_proxy,
                    proxy_notes=meta_notes,
                )
            )

        chain_snapshots.sort(key=lambda s: (s.receipt_ts, s.snapshot_ts))
        sim_notes: list[str] = [f"chain_snapshots={len(chain_snapshots)}"]
        if proxy_count:
            sim_notes.append(f"proxy_snapshots={proxy_count}")

        simulation_inputs[session_key] = SimulationInput(
            session_key=session_key,
            profile=profile,
            config=config,
            daily_open=daily_open,
            prev_close_bars=prev_close_bars,
            vix_prev_close=vix_prev_close,
            official_close=official_close,
            chain_snapshots=tuple(chain_snapshots),
            spot_series=spot_series,
            vix_series=vix_series,
            coverage_notes=tuple(sim_notes),
            optional_held_streams={},
        )

        # Mode 1 RecordedSessionEvidence
        trade = live_trades_by_date.get(session_key)
        ja = rel_entry.get("json_artifacts") or {}
        ev_doc = ja.get(ev_artifact_key)
        if ev_doc is None:
            ev_keys = sorted(k for k in ja if k.endswith("evidence.redacted.json"))
            ev_doc = (
                ja[ev_keys[-1]]
                if ev_keys
                else {"orders": [], "transactions": [], "intents": []}
            )

        orders = tuple(ev_doc.get("orders") or ())
        transactions = tuple(ev_doc.get("transactions") or ())
        intents_list = list(intents_by_date.get(session_key, ()))
        if not intents_list and ev_doc.get("intents"):
            intents_list = sorted(ev_doc["intents"], key=lambda item: int(item["id"]))
        dlog_rows = tuple(live_dlog_by_date.get(session_key, ()))
        risk_row = live_risk_by_date.get(session_key)

        if trade is None:
            recorded_evidence[session_key] = RecordedSessionEvidence(
                session_key=session_key,
                category=str(m_sess["category"]),
                profile=profile,
                config=config,
                fly=None,
                trade_row=None,
                orders=orders,
                intents=tuple(intents_list),
                transactions=transactions,
                decision_log=dlog_rows,
                daily_risk_state=risk_row,
                monitoring_stream=(),
                post_exit_stream=(),
                minute_db_stream=(),
                official_close=official_close,
                selection_parity=None,
                first_monitor_poll_ts=None,
                broker_filled_at=None,
                coverage_notes=("confirmed_no_entry",),
            )
            opt_in_held_streams[session_key] = {}
            continue

        tid = int(trade["id"])
        fly = _fly_from_trade_row(trade)
        entry_dt = parse_utc(trade["entry_time"])
        trade_meta = trade.get("metadata") or {}
        if isinstance(trade_meta, str):
            trade_meta = json.loads(trade_meta)

        monitoring_stream = _build_live_fly_stream(
            mon_by_tid.get(tid, {}),
            fly,
            source="live_monitoring_leg_quotes",
        )
        post_exit_stream = _build_live_fly_stream(
            post_by_tid.get(tid, {}),
            fly,
            source="live_post_exit_leg_quotes",
        )

        # Build DB minute stream for the live-selected fly from chain_snapshots.
        minute_db_list: list[FlyQuoteSnapshot] = []
        target_strikes = (fly.lower_strike, fly.center_strike, fly.upper_strike)
        for csnap in chain_snapshots:
            fly_legs = [
                q
                for q in csnap.quotes
                if q.option_type == fly.direction
                and q.expiration == fly.expiration
                and any(abs(q.strike - s) <= 1e-6 for s in target_strikes)
            ]
            if len(fly_legs) >= 3:
                minute_db_list.append(
                    build_fly_quote_snapshot(
                        fly,
                        fly_legs,
                        receipt_ts=csnap.receipt_ts,
                        snapshot_ts=csnap.snapshot_ts,
                        event_ts=csnap.event_ts,
                        source="db_minute_chain",
                        spot_price=csnap.spot_price,
                        enforce_symbols=True,
                        selection_conditioned=True,
                    )
                )
        minute_db_list.sort(key=lambda s: s.receipt_ts)

        first_monitor_poll_ts = next(
            (s.receipt_ts for s in monitoring_stream if s.receipt_ts > entry_dt),
            None,
        )

        sel_parity = trade_meta.get("selection_parity")
        if not (isinstance(sel_parity, Mapping) and sel_parity.get("available") is True):
            esp_rows = [r for r in dlog_rows if r.get("event_type") == "entry_selection_parity"]
            if esp_rows:
                esp_data = esp_rows[0].get("data")
                if isinstance(esp_data, str):
                    esp_data = json.loads(esp_data)
                sel_parity = esp_data

        rec_notes: list[str] = []
        if not post_exit_stream:
            rec_notes.append("no_post_exit_leg_quotes")
        if session_key == "2026-11-16":
            rec_notes.append("deduplicated_trade_415_from_release_evidence")

        recorded_evidence[session_key] = RecordedSessionEvidence(
            session_key=session_key,
            category=str(m_sess["category"]),
            profile=profile,
            config=config,
            fly=fly,
            trade_row=trade,
            orders=orders,
            intents=tuple(intents_list),
            transactions=transactions,
            decision_log=dlog_rows,
            daily_risk_state=risk_row,
            monitoring_stream=monitoring_stream,
            post_exit_stream=post_exit_stream,
            minute_db_stream=tuple(minute_db_list),
            official_close=official_close,
            selection_parity=sel_parity,
            first_monitor_poll_ts=first_monitor_poll_ts,
            broker_filled_at=entry_dt,
            coverage_notes=tuple(rec_notes),
        )

        combined_held = _dedupe_combined_stream(monitoring_stream, post_exit_stream)
        opt_in_held_streams[session_key] = {fly.symbols: combined_held}

    return {
        "recorded_evidence": recorded_evidence,
        "simulation_inputs": simulation_inputs,
        "opt_in_held_streams": opt_in_held_streams,
        "ws2_baseline": {row["session_key"]: row for row in baseline_results["sessions"]},
        "ws2_e0": {row["session_key"]: row for row in research_core_results["sessions"]},
        "audit_session_comparison": audit_session_comparison,
        "ws1_accounting": {row["session_key"]: row for row in accounting_json["live_trades"]},
        "manifest_verification": manifest_verification,
    }


def load_subminute_session(
    path_or_dir: Path,
    session_date: dt.date | None,
    config: AppConfig,
    *,
    prev_close_bars: Sequence[tuple[dt.date, float]] | None = None,
    daily_open: float | None = None,
    official_close: float | None = None,
    profile_overrides: Mapping[str, Any] | None = None,
    verify_manifest_hash: bool = True,
) -> SimulationInput:
    """Load an ``spx_subminute_v1`` JSONL (or ``.jsonl.zst``) session into ``SimulationInput``.

    Strictly pure causal market observations: zero live trade IDs, selected symbols,
    fills, or exit signals.
    """
    import zstandard

    target = Path(path_or_dir)
    if target.is_dir():
        if session_date is None:
            raise ValueError("session_date is required when path_or_dir is a directory")
        zst_path = target / f"{session_date.isoformat()}.jsonl.zst"
        plain_path = target / f"{session_date.isoformat()}.jsonl"
        if zst_path.exists():
            journal_file = zst_path
        elif plain_path.exists():
            journal_file = plain_path
        else:
            raise FileNotFoundError(
                f"no sub-minute journal found for {session_date.isoformat()} in {target}"
            )
        manifest_file = target / f"{session_date.isoformat()}.manifest.json"
    else:
        journal_file = target
        stem = target.name
        if stem.endswith(".jsonl.zst"):
            stem = stem[: -len(".jsonl.zst")]
        elif stem.endswith(".jsonl"):
            stem = stem[: -len(".jsonl")]
        file_date: dt.date | None = None
        try:
            file_date = dt.date.fromisoformat(stem)
        except ValueError:
            file_date = None
        if session_date is None:
            if file_date is None:
                raise ValueError(
                    f"could not determine session_date from filename {target.name!r}"
                )
            session_date = file_date
        elif file_date is not None and file_date != session_date:
            raise ValueError(
                f"sub-minute filename date {file_date.isoformat()} conflicts with "
                f"requested session_date {session_date.isoformat()}"
            )
        manifest_file = target.parent / f"{stem}.manifest.json"

    if session_date is None:
        raise ValueError("could not determine session_date")
    session_key = session_date.isoformat()

    manifest: dict[str, Any] = {}
    if manifest_file.exists():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if manifest.get("session_key") is not None and str(manifest["session_key"]) != session_key:
            raise ValueError(
                f"sub-minute manifest session_key {manifest['session_key']!r} conflicts "
                f"with session_date {session_key!r}"
            )

    if (
        verify_manifest_hash
        and journal_file.suffix == ".zst"
        and manifest.get("compressed_sha256")
    ):
        actual_sha = _sha256_file(journal_file)
        if actual_sha != manifest["compressed_sha256"]:
            raise ValueError(
                f"sub-minute archive SHA-256 mismatch for {journal_file}: "
                f"expected={manifest['compressed_sha256']}, actual={actual_sha}"
            )

    if journal_file.suffix == ".zst":
        decompressor = zstandard.ZstdDecompressor().decompressobj()
        raw_text = decompressor.decompress(journal_file.read_bytes()).decode("utf-8")
        if not decompressor.eof:
            raise zstandard.ZstdError(f"{journal_file}: truncated zstd frame")
        raw_lines = raw_text.splitlines()
    else:
        raw_lines = journal_file.read_text(encoding="utf-8").splitlines()

    prof_overrides = dict(profile_overrides or {})
    profile = _profile_from_config(
        session_key=session_key,
        config=config,
        entry_pricing=prof_overrides.get("entry_pricing"),
        exit_pricing=prof_overrides.get("exit_pricing"),
        commission_per_contract=prof_overrides.get("commission_per_contract"),
        live_test_max_debit=prof_overrides.get("live_test_max_debit"),
        deployed_sha=prof_overrides.get("deployed_sha"),
    )
    if prof_overrides:
        allowed_fields = {
            "entry_start_time",
            "entry_end_time",
            "entry_timezone",
            "paper_max_entry_debit",
            "price_ladder_step",
            "price_ladder_steps",
            "retry_interval_seconds",
            "order_timeout_seconds",
            "entry_walk_interval_seconds",
            "entry_walk_timeout_seconds",
            "live_test_quote_max_age_seconds",
            "monitor_start_delay_s",
        }
        updates = {k: prof_overrides[k] for k in allowed_fields if k in prof_overrides}
        if updates:
            profile = SessionProfile(**{**profile.__dict__, **updates})

    if prev_close_bars is not None:
        resolved_prev_bars = tuple(sorted(prev_close_bars, key=lambda pair: pair[0]))
    else:
        raw_prev = manifest.get("prev_close_bars") or ()
        parsed_prev: list[tuple[dt.date, float]] = []
        for item in raw_prev:
            if isinstance(item, Mapping):
                bar_date = dt.date.fromisoformat(str(item["date"])[:10])
                parsed_prev.append((bar_date, float(item["close"])))
            else:
                parsed_prev.append((dt.date.fromisoformat(str(item[0])[:10]), float(item[1])))
        parsed_prev.sort(key=lambda pair: pair[0])
        resolved_prev_bars = tuple(parsed_prev)

    resolved_open = (
        daily_open
        if daily_open is not None
        else (float(manifest["daily_open"]) if manifest.get("daily_open") is not None else None)
    )
    resolved_close = (
        official_close
        if official_close is not None
        else (
            float(manifest["official_close"])
            if manifest.get("official_close") is not None
            else None
        )
    )

    snapshots: list[ChainSnapshot] = []
    spot_series: list[tuple[dt.datetime, float, str]] = []
    vix_series: list[tuple[dt.datetime, float, str]] = []
    coverage_notes: list[str] = ["spx_subminute_v1"]
    truncated_skipped = 0

    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        try:
            tick = json.loads(line)
        except json.JSONDecodeError:
            truncated_skipped += 1
            continue
        spot_raw = tick.get("spot")
        if spot_raw is None:
            continue
        if tick.get("session_key") is not None and str(tick["session_key"]) != session_key:
            raise ValueError(
                f"sub-minute tick session_key {tick['session_key']!r} conflicts "
                f"with session_date {session_key!r}"
            )
        spot_price = float(spot_raw)
        receipt_ts = parse_utc(tick["receipt_ts"])
        tick_et_date = session_date_et(receipt_ts)
        if tick_et_date != session_date:
            raise ValueError(
                f"sub-minute tick receipt_ts ET date {tick_et_date.isoformat()} conflicts "
                f"with session_date {session_key}"
            )
        snapshot_ts = (
            parse_utc(tick["scheduled_ts"]) if tick.get("scheduled_ts") else receipt_ts
        )
        source = f"spx_subminute_{tick.get('transport') or 'unknown'}"
        spot_series.append((receipt_ts, spot_price, source))

        vix_price = float(tick["vix"]) if tick.get("vix") is not None else None
        vix_ts = (
            parse_utc(tick["vix_event_ts"])
            if tick.get("vix_event_ts")
            else (receipt_ts if vix_price is not None else None)
        )
        if vix_price is not None and vix_ts is not None:
            vix_series.append((vix_ts, vix_price, source))

        quotes: list[LegQuote] = []
        latest_event_ts: dt.datetime | None = None
        any_event_ts = False
        for q in tick.get("quotes") or ():
            q_event_ts = parse_utc(q["event_ts"]) if q.get("event_ts") else None
            if q_event_ts is not None:
                any_event_ts = True
                if latest_event_ts is None or q_event_ts > latest_event_ts:
                    latest_event_ts = q_event_ts
            quotes.append(
                LegQuote(
                    symbol=str(q.get("symbol") or ""),
                    strike=float(q["strike"]),
                    option_type=_normalize_option_type(str(q["option_type"])),
                    expiration=session_date,
                    bid=_opt_float_nan(q.get("bid")),
                    ask=_opt_float_nan(q.get("ask")),
                    mark=_opt_float_nan(q.get("mark")),
                    open_interest=int(q.get("open_interest") or 0),
                    volume=int(q.get("volume") or 0),
                    iv=float(q.get("iv") or 0.0),
                    event_ts=q_event_ts,
                    snapshot_ts=snapshot_ts,
                    receipt_ts=receipt_ts,
                    source=source,
                    is_proxy=False,
                )
            )

        snapshots.append(
            ChainSnapshot(
                session_key=session_key,
                snapshot_ts=snapshot_ts,
                receipt_ts=receipt_ts,
                event_ts=latest_event_ts,
                spot_price=spot_price,
                vix_price=vix_price,
                vix_ts=vix_ts,
                quotes=tuple(quotes),
                source=source,
                timing_basis="explicit_receipt_ts",
                has_gateway_ages=any_event_ts,
                is_proxy=False,
                proxy_notes=(),
            )
        )

    snapshots.sort(key=lambda s: (s.receipt_ts, s.snapshot_ts))
    spot_series.sort(key=lambda item: item[0])
    vix_series.sort(key=lambda item: item[0])
    if truncated_skipped:
        coverage_notes.append(f"truncated_lines_skipped={truncated_skipped}")
    if manifest.get("band_sides"):
        coverage_notes.append(f"band_sides={manifest['band_sides']}")
    if manifest.get("band_direction"):
        coverage_notes.append(f"band_direction={manifest['band_direction']}")

    return SimulationInput(
        session_key=session_key,
        profile=profile,
        config=config,
        daily_open=resolved_open,
        prev_close_bars=resolved_prev_bars,
        vix_prev_close=None,
        official_close=resolved_close,
        chain_snapshots=tuple(snapshots),
        spot_series=tuple(spot_series),
        vix_series=tuple(vix_series),
        coverage_notes=tuple(coverage_notes),
        optional_held_streams={},
    )
