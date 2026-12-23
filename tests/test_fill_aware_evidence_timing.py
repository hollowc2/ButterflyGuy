"""Unit tests for fill-aware replay timing, causal validation, and evidence loaders."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from pathlib import Path

import pytest
import yaml

from butterfly_guy.core.config import AppConfig
from butterfly_guy.research.fill_aware.evidence import (
    ACTIVATED_PILOT_SESSIONS,
    load_dec01_fixture,
    load_pilot_audit_bundle,
    load_research_dataset_session,
    load_standalone_session_json,
    verify_audit_manifest,
)
from butterfly_guy.research.fill_aware.models import (
    ChainSnapshot,
    FlySpec,
    LegQuote,
    SimulationInput,
)
from butterfly_guy.research.fill_aware.timing import (
    build_fly_quote_snapshot,
    downsample_fly_stream,
    et_datetime,
    is_trading_day,
    market_close_for_date,
    minutes_since_open_at,
    minutes_to_close_at,
    parse_utc,
    previous_trading_day,
    resolve_prev_close,
    resolve_snapshot_availability,
    select_causal_chain_snapshots,
    session_date_et,
    validate_leg_quote,
)

UTC = dt.timezone.utc
REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "configs" / "config.yaml"
AUDIT_ROOT = Path(
    "/mnt/Repos/Trading/Butterflyguy/reports/research/spx-live-replay-audit/20261218T0500Z"
)


def _load_config() -> AppConfig:
    return AppConfig.model_validate(yaml.safe_load(CONFIG_PATH.read_text()))


def _make_fly(exp: dt.date = dt.date(2026, 12, 1)) -> FlySpec:
    return FlySpec(
        underlying="SPX",
        expiration=exp,
        direction="CALL",
        wing_width=40,
        lower_strike=7425.0,
        center_strike=7465.0,
        upper_strike=7505.0,
        lower_symbol=f"SPXW  {exp:%y%m%d}C07425000",
        center_symbol=f"SPXW  {exp:%y%m%d}C07465000",
        upper_symbol=f"SPXW  {exp:%y%m%d}C07505000",
    )


def _make_leg(
    *,
    strike: float,
    bid: float,
    ask: float,
    mark: float,
    exp: dt.date = dt.date(2026, 12, 1),
    option_type: str = "CALL",
    symbol: str | None = None,
    event_ts: dt.datetime | None = None,
    snapshot_ts: dt.datetime | None = None,
    receipt_ts: dt.datetime | None = None,
) -> LegQuote:
    cp = "C" if option_type == "CALL" else "P"
    sym = symbol if symbol is not None else f"SPXW  {exp:%y%m%d}{cp}{round(strike * 1000):08d}"
    return LegQuote(
        symbol=sym,
        strike=strike,
        option_type=option_type,  # type: ignore[arg-type]
        expiration=exp,
        bid=bid,
        ask=ask,
        mark=mark,
        event_ts=event_ts,
        snapshot_ts=snapshot_ts,
        receipt_ts=receipt_ts,
        source="unit_test",
    )


# ---------------------------------------------------------------------------
# Timing & Calendar Tests
# ---------------------------------------------------------------------------


def test_parse_utc_formats_and_naive_rejection() -> None:
    expected = dt.datetime(2026, 12, 1, 15, 0, 14, tzinfo=UTC)
    assert parse_utc("2026-12-01T15:00:14Z") == expected
    assert parse_utc("2026-12-01T15:00:14+00:00") == expected
    assert parse_utc("2026-12-01T15:00:14+0000") == expected
    assert parse_utc("2026-12-01 15:00:14+00") == expected
    assert parse_utc("2026-12-01T10:00:14-05:00") == expected
    est_tz = dt.timezone(dt.timedelta(hours=-5))
    assert parse_utc(dt.datetime(2026, 12, 1, 10, 0, 14, tzinfo=est_tz)) == expected

    with pytest.raises(ValueError, match="naive"):
        parse_utc("2026-12-01T15:00:14")
    with pytest.raises(ValueError, match="naive"):
        parse_utc("2026-12-01 15:00:14")
    with pytest.raises(ValueError, match="naive"):
        parse_utc(dt.datetime(2026, 12, 1, 15, 0, 14))
    with pytest.raises(ValueError):
        parse_utc("   ")


def test_calendar_and_early_close_helpers() -> None:
    # Regular session
    assert is_trading_day(dt.date(2026, 12, 1))
    assert market_close_for_date(dt.date(2026, 12, 1)) == dt.time(16, 0)

    # Early closes: day after Thanksgiving (2026-11-27), Jul 3 (2025), Dec 24 (2026)
    assert market_close_for_date(dt.date(2026, 11, 27)) == dt.time(13, 0)
    assert market_close_for_date(dt.date(2025, 7, 3)) == dt.time(13, 0)
    assert market_close_for_date(dt.date(2026, 12, 24)) == dt.time(13, 0)

    # Weekend / holiday
    assert not is_trading_day(dt.date(2026, 12, 6))  # Sunday
    assert not is_trading_day(dt.date(2026, 7, 3))   # Jul 4 2026 observed Friday
    assert previous_trading_day(dt.date(2026, 12, 7)) == dt.date(2026, 12, 4)

    # ET session date & open/close minutes (early close 2026-11-27 is EST = UTC-5)
    ts_utc = parse_utc("2026-11-27T17:30:00Z")  # 12:30 ET
    assert session_date_et(ts_utc) == dt.date(2026, 11, 27)
    assert et_datetime(dt.date(2026, 11, 27), dt.time(9, 30)).utcoffset() == dt.timedelta(hours=-5)
    assert minutes_since_open_at(ts_utc, dt.date(2026, 11, 27)) == pytest.approx(180.0)
    assert minutes_to_close_at(ts_utc, dt.date(2026, 11, 27)) == pytest.approx(30.0)


def test_resolve_snapshot_availability() -> None:
    snap_ts, rec_ts, basis, notes = resolve_snapshot_availability(
        {
            "snapshot_time": "2026-12-01 15:00:00.015000+00:00",
            "chain_fetch_completed_at": "2026-12-01 15:00:00.851000+00:00",
            "spot_fetch_completed_at": "2026-12-01 15:00:01.200000+00:00",
            "vix_fetch_completed_at": None,
        }
    )
    assert snap_ts == parse_utc("2026-12-01T15:00:00.015000Z")
    assert rec_ts == parse_utc("2026-12-01T15:00:01.200000Z")
    assert basis == "partial_fetch_completed_proxy"
    assert "missing_vix_fetch_completed_at" in notes

    snap_ts2, rec_ts2, basis2, notes2 = resolve_snapshot_availability(
        {
            "snapshot_time": "2026-12-01 15:00:00.015000+00:00",
            "chain_fetch_completed_at": None,
            "spot_fetch_completed_at": None,
            "vix_fetch_completed_at": None,
        }
    )
    assert snap_ts2 == rec_ts2
    assert basis2 == "snapshot_ts_proxy"
    assert "all_fetch_completed_at_missing_snapshot_ts_proxy" in notes2

    _, rec_ts3, basis3, notes3 = resolve_snapshot_availability({
        "snapshot_time": "2026-12-01T15:00:00Z",
        "chain_fetch_completed_at": "2026-12-01T15:00:01Z",
        "spot_fetch_completed_at": "2026-12-01T15:00:02Z",
        "vix_fetch_completed_at": "2026-12-01T15:00:03Z",
    })
    assert rec_ts3 == parse_utc("2026-12-01T15:00:03Z")
    assert basis3 == "fetch_completed_max"
    assert not notes3

    stamp, receipt, basis, notes = resolve_snapshot_availability({
        "snapshot_time": "2026-12-01T15:00:00Z",
        "chain_fetch_completed_at": "2026-12-01T14:59:59Z",
        "spot_fetch_completed_at": "2026-12-01T14:59:58Z",
        "vix_fetch_completed_at": "2026-12-01T14:59:57Z",
    })
    assert receipt == stamp
    assert basis == "partial_fetch_completed_proxy"
    assert "fetch_completed_before_snapshot" in notes


def test_build_fly_quote_snapshot_rejections_and_negative_composite_bid() -> None:
    fly = _make_fly()
    t0 = parse_utc("2026-12-01T15:00:00Z")
    t_rec = parse_utc("2026-12-01T15:00:02Z")
    t_dec = parse_utc("2026-12-01T15:00:05Z")

    lower = _make_leg(strike=7425.0, bid=5.3, ask=5.5, mark=5.4)
    center = _make_leg(strike=7465.0, bid=0.9, ask=0.95, mark=0.93)
    upper = _make_leg(strike=7505.0, bid=0.2, ask=0.3, mark=0.25)

    ok = build_fly_quote_snapshot(
        fly,
        [lower, center, upper],
        receipt_ts=t_rec,
        snapshot_ts=t0,
        event_ts=t0,
        source="test",
        decision_ts=t_dec,
        max_age_s=10.0,
    )
    assert ok.is_valid
    assert ok.rejection_reasons == ()
    assert ok.composite_mark == pytest.approx(5.4 - 2 * 0.93 + 0.25)

    # 1. Missing leg
    miss = build_fly_quote_snapshot(
        fly, [lower, center], receipt_ts=t_rec, snapshot_ts=t0, event_ts=t0, source="test"
    )
    assert not miss.is_valid
    assert "missing_upper_leg" in miss.rejection_reasons
    assert not miss.has_bid_ask

    # 2. Duplicate leg for strike
    dup = build_fly_quote_snapshot(
        fly,
        [lower, center, center, upper],
        receipt_ts=t_rec,
        snapshot_ts=t0,
        event_ts=t0,
        source="test",
    )
    assert not dup.is_valid
    assert "duplicate_leg_quote_center" in dup.rejection_reasons

    # 3. NaN & negative prices
    nan_leg = _make_leg(strike=7465.0, bid=math.nan, ask=0.95, mark=0.93)
    neg_leg = _make_leg(strike=7505.0, bid=-0.05, ask=0.3, mark=0.25)
    bad_px = build_fly_quote_snapshot(
        fly, [lower, nan_leg, neg_leg], receipt_ts=t_rec, snapshot_ts=t0, event_ts=t0, source="test"
    )
    assert not bad_px.is_valid
    assert "non_finite_bid" in bad_px.rejection_reasons
    assert "negative_bid" in bad_px.rejection_reasons

    # 4. Crossed individual leg (bid > ask)
    crossed = _make_leg(strike=7465.0, bid=1.05, ask=0.95, mark=1.0)
    bad_cross = build_fly_quote_snapshot(
        fly, [lower, crossed, upper], receipt_ts=t_rec, snapshot_ts=t0, event_ts=t0, source="test"
    )
    assert not bad_cross.is_valid
    assert "crossed_leg_quote" in bad_cross.rejection_reasons

    # 5. Wrong expiration / option_type / strike
    wrong_exp = _make_leg(
        strike=7465.0, bid=0.9, ask=0.95, mark=0.93, exp=dt.date(2026, 12, 2), symbol=""
    )
    res_exp = build_fly_quote_snapshot(
        fly, [lower, wrong_exp, upper], receipt_ts=t_rec, snapshot_ts=t0, event_ts=t0, source="test"
    )
    assert not res_exp.is_valid
    assert "wrong_expiration" in res_exp.rejection_reasons

    wrong_type = _make_leg(
        strike=7465.0, bid=0.9, ask=0.95, mark=0.93, option_type="PUT", symbol=""
    )
    res_type = build_fly_quote_snapshot(
        fly,
        [lower, wrong_type, upper],
        receipt_ts=t_rec,
        snapshot_ts=t0,
        event_ts=t0,
        source="test",
    )
    assert not res_type.is_valid
    assert "wrong_option_type" in res_type.rejection_reasons

    wrong_strike = _make_leg(strike=7470.0, bid=0.9, ask=0.95, mark=0.93, symbol="")
    res_strike = build_fly_quote_snapshot(
        fly,
        [lower, wrong_strike, upper],
        receipt_ts=t_rec,
        snapshot_ts=t0,
        event_ts=t0,
        source="test",
    )
    assert not res_strike.is_valid
    assert "wrong_strike" in res_strike.rejection_reasons

    # 6. Symbol mismatch enforced vs ignored
    mismatched_sym = _make_leg(
        strike=7425.0, bid=5.3, ask=5.5, mark=5.4, symbol="SPXW  261201C07430000"
    )
    res_sym = build_fly_quote_snapshot(
        fly,
        [mismatched_sym, center, upper],
        receipt_ts=t_rec,
        snapshot_ts=t0,
        event_ts=t0,
        source="test",
        enforce_symbols=True,
    )
    assert not res_sym.is_valid
    assert "symbol_mismatch" in res_sym.rejection_reasons

    # Non-OCC custom symbol passes when enforce_symbols=False
    custom_sym = _make_leg(strike=7425.0, bid=5.3, ask=5.5, mark=5.4, symbol="CUSTOM_L")
    res_no_sym = build_fly_quote_snapshot(
        fly,
        [custom_sym, center, upper],
        receipt_ts=t_rec,
        snapshot_ts=t0,
        event_ts=t0,
        source="test",
        enforce_symbols=False,
    )
    assert res_no_sym.is_valid

    # 7. Future observation (receipt_ts > decision_ts)
    res_future = build_fly_quote_snapshot(
        fly,
        [lower, center, upper],
        receipt_ts=parse_utc("2026-12-01T15:00:06Z"),
        snapshot_ts=t0,
        event_ts=t0,
        source="test",
        decision_ts=t_dec,
    )
    assert not res_future.is_valid
    assert "future_observation" in res_future.rejection_reasons

    # 8. Stale observation (decision_ts - ref_ts > max_age_s)
    res_stale = build_fly_quote_snapshot(
        fly,
        [lower, center, upper],
        receipt_ts=t_rec,
        snapshot_ts=t0,
        event_ts=parse_utc("2026-12-01T14:59:40Z"),
        source="test",
        decision_ts=t_dec,
        max_age_s=10.0,
    )
    assert not res_stale.is_valid
    assert "stale_observation" in res_stale.rejection_reasons

    # 9. Negative composite bid on valid individual legs remains is_valid=True!
    deep_l = _make_leg(strike=7425.0, bid=40.0, ask=42.0, mark=41.0)
    deep_c = _make_leg(strike=7465.0, bid=19.0, ask=21.0, mark=20.0)
    deep_u = _make_leg(strike=7505.0, bid=0.5, ask=1.5, mark=1.0)
    # composite_bid = 40.0 + 0.5 - 2*21.0 = -1.5 < 0, composite_mark = 41 - 40 + 1 = 2.0
    neg_comp = build_fly_quote_snapshot(
        fly, [deep_l, deep_c, deep_u], receipt_ts=t_rec, snapshot_ts=t0, event_ts=t0, source="test"
    )
    assert neg_comp.is_valid
    assert neg_comp.has_bid_ask
    assert neg_comp.negative_composite_bid
    assert neg_comp.composite_bid == pytest.approx(-1.5)
    assert neg_comp.composite_mark == pytest.approx(2.0)

    # Direct validate_leg_quote check
    assert validate_leg_quote(lower, expected_strike=7425.0, expected_symbol=fly.lower_symbol) == ()


def test_select_causal_chain_snapshots_policies() -> None:
    s1 = ChainSnapshot(
        session_key="2026-12-01",
        snapshot_ts=parse_utc("2026-12-01T14:59:00Z"),
        receipt_ts=parse_utc("2026-12-01T14:59:03Z"),
        event_ts=None,
        spot_price=7390.0,
        vix_price=20.0,
        vix_ts=parse_utc("2026-12-01T14:59:00Z"),
        quotes=(),
        source="test",
        timing_basis="fetch_completed_max",
    )
    s2 = ChainSnapshot(
        session_key="2026-12-01",
        snapshot_ts=parse_utc("2026-12-01T15:00:00Z"),
        receipt_ts=parse_utc("2026-12-01T15:00:03Z"),
        event_ts=None,
        spot_price=7392.0,
        vix_price=20.1,
        vix_ts=parse_utc("2026-12-01T15:00:00Z"),
        quotes=(),
        source="test",
        timing_basis="fetch_completed_max",
    )

    decision_ts = parse_utc("2026-12-01T15:00:00Z")

    # fixed_clock_causal cannot see s2 at 15:00:00Z because receipt_ts=15:00:03Z > decision_ts
    got_fixed = select_causal_chain_snapshots([s1, s2], decision_ts, "fixed_clock_causal")
    assert got_fixed is not None
    assert got_fixed.snapshot_ts == s1.snapshot_ts

    # wait_for_complete picks s2 (triggered at 15:00:00Z, waits until 15:00:03Z)
    got_wait = select_causal_chain_snapshots([s1, s2], decision_ts, "wait_for_complete")
    assert got_wait is not None
    assert got_wait.snapshot_ts == s2.snapshot_ts
    assert not got_wait.is_proxy

    # recorded_snapshot_ts picks s2 and marks it non-causal proxy
    got_rec = select_causal_chain_snapshots([s1, s2], decision_ts, "recorded_snapshot_ts")
    assert got_rec is not None
    assert got_rec.snapshot_ts == s2.snapshot_ts
    assert got_rec.is_proxy
    assert "non_causal_recorded_snapshot_ts_policy" in got_rec.proxy_notes


def test_resolve_prev_close_sunday_20261206_policies() -> None:
    session_d = dt.date(2026, 12, 7)
    bars = [
        (dt.date(2026, 12, 3), 7405.98),
        (dt.date(2026, 12, 4), 7297.07),
        (dt.date(2026, 12, 6), 7297.99),  # Sunday bogus row
    ]

    val_td, reason_td = resolve_prev_close(session_d, bars, "trading_day_only")
    assert val_td == pytest.approx(7297.07)
    assert reason_td is None

    val_strict, reason_strict = resolve_prev_close(
        session_d, bars, "strict_prev_trading_day_reject"
    )
    assert val_strict is None
    assert reason_strict is not None and "2026-12-06" in reason_strict

    val_latest, reason_latest = resolve_prev_close(session_d, bars, "latest_prior_row")
    assert val_latest == pytest.approx(7297.99)
    assert reason_latest is None


def test_downsample_fly_stream_never_fabricates_and_is_causal() -> None:
    fly = _make_fly()
    lower = _make_leg(strike=7425.0, bid=5.3, ask=5.5, mark=5.4)
    center = _make_leg(strike=7465.0, bid=0.9, ask=0.95, mark=0.93)
    upper = _make_leg(strike=7505.0, bid=0.2, ask=0.3, mark=0.25)

    # Sub-minute stream across 2 minutes
    sub_times = [
        "2026-12-01T15:00:20Z",
        "2026-12-01T15:00:40Z",
        "2026-12-01T15:00:58Z",
        "2026-12-01T15:01:05Z",
        "2026-12-01T15:01:55Z",
    ]
    sub_snaps = [
        build_fly_quote_snapshot(
            fly,
            [lower, center, upper],
            receipt_ts=parse_utc(t),
            snapshot_ts=parse_utc(t),
            event_ts=None,
            source="sub_min",
        )
        for t in sub_times
    ]

    first_ds = downsample_fly_stream(sub_snaps, "first_in_minute")
    assert [s.receipt_ts for s in first_ds] == [
        parse_utc("2026-12-01T15:00:20Z"),
        parse_utc("2026-12-01T15:01:05Z"),
    ]
    assert [s.decision_ts for s in first_ds] == [s.receipt_ts for s in first_ds]

    # Trailing incomplete minute (15:01:55Z without reaching 15:02:00Z) is excluded by default
    le_ds = downsample_fly_stream(sub_snaps, "le_minute")
    assert [s.receipt_ts for s in le_ds] == [parse_utc("2026-12-01T15:00:58Z")]
    assert [s.decision_ts for s in le_ds] == [parse_utc("2026-12-01T15:01:00Z")]

    # Including trailing incomplete minute boundary or reaching >= 15:02:00Z emits the 15:02 poll
    le_ds_full = downsample_fly_stream(
        sub_snaps, "le_minute", include_incomplete_final_minute=True
    )
    assert [s.receipt_ts for s in le_ds_full] == [
        parse_utc("2026-12-01T15:00:58Z"),
        parse_utc("2026-12-01T15:01:55Z"),
    ]
    assert [s.decision_ts for s in le_ds_full] == [
        parse_utc("2026-12-01T15:01:00Z"),
        parse_utc("2026-12-01T15:02:00Z"),
    ]

    # Poll-time staleness invalidates a quote that was fresh at source arrival but stale at poll
    le_ds_stale = downsample_fly_stream(
        sub_snaps,
        "le_minute",
        max_age_s=1.0,
        include_incomplete_final_minute=True,
    )
    assert all(not s.is_valid and "stale_observation" in s.rejection_reasons for s in le_ds_stale)

    # Minute-level DB stream: never fabricates sub-minute quotes, preserves all minute rows
    min_times = [
        "2026-12-01T15:00:00.005387Z",
        "2026-12-01T15:01:00.006477Z",
        "2026-12-01T15:02:00.010380Z",
    ]
    min_snaps = [
        build_fly_quote_snapshot(
            fly,
            [lower, center, upper],
            receipt_ts=parse_utc(t),
            snapshot_ts=parse_utc(t),
            event_ts=None,
            source="db_1m",
        )
        for t in min_times
    ]
    assert [s.receipt_ts for s in downsample_fly_stream(min_snaps, "first_in_minute")] == [
        parse_utc(t) for t in min_times
    ]
    assert [
        s.receipt_ts
        for s in downsample_fly_stream(
            min_snaps, "le_minute", include_incomplete_final_minute=True
        )
    ] == [parse_utc(t) for t in min_times]


# ---------------------------------------------------------------------------
# Evidence & Manifest Verification Tests
# ---------------------------------------------------------------------------


def test_verify_audit_manifest_synthetic_and_real(tmp_path: Path) -> None:
    # 1. Synthetic valid & tampered manifest tests
    fake_repo = tmp_path / "repo"
    fake_audit = fake_repo / "reports" / "research" / "spx-live-replay-audit" / "20261218T0500Z"
    fake_audit.mkdir(parents=True)
    art = fake_audit / "artifact.txt"
    art.write_text("hello audit\n")
    art_sha = hashlib.sha256(art.read_bytes()).hexdigest()

    key_file = fake_repo / "configs" / "config.yaml"
    key_file.parent.mkdir(parents=True)
    key_file.write_text("current_config\n")

    manifest_obj = {
        "run_id": "20261218T0500Z",
        "git_head_sha": "deadbeef",
        "audit_artifact_sha256": {
            "reports/research/spx-live-replay-audit/20261218T0500Z/artifact.txt": art_sha,
        },
        "key_repo_sha256": {
            "configs/config.yaml": "0" * 64,  # historical mismatch
        },
    }
    (fake_audit / "reproducibility_manifest.json").write_text(json.dumps(manifest_obj))

    res = verify_audit_manifest(fake_audit, fake_repo)
    assert res["audit_artifacts_ok"] is True
    assert res["audit_artifacts_verified"] == 1
    assert len(res["key_repo_mismatches"]) == 1
    assert res["key_repo_mismatches"][0]["path"] == "configs/config.yaml"

    # Tamper audit artifact -> must raise ValueError
    art.write_text("tampered\n")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        verify_audit_manifest(fake_audit, fake_repo)

    # 2. Real audit directory if available on host
    if AUDIT_ROOT.exists():
        real_res = verify_audit_manifest(AUDIT_ROOT, REPO_ROOT)
        assert real_res["audit_artifacts_ok"] is True
        assert real_res["audit_artifacts_verified"] == 38


def test_load_dec01_fixture() -> None:
    ev_path = REPO_ROOT / "tests" / "fixtures" / "execution" / "spx_live_20261201.json"
    paths_path = REPO_ROOT / "tests" / "fixtures" / "execution" / "spx_live_20261201_paths.json"
    recorded, parity = load_dec01_fixture(ev_path, paths_path, CONFIG_PATH)

    assert recorded.session_key == "2026-12-01"
    assert recorded.fly is not None
    assert recorded.fly.strikes_label == "7425/7465/7505"
    assert len(recorded.monitoring_stream) == 191
    assert len(recorded.minute_db_stream) == 10
    assert recorded.broker_filled_at == parse_utc("2026-12-01T15:00:14Z")
    pre_entry = [s for s in recorded.minute_db_stream if s.receipt_ts <= recorded.broker_filled_at]
    assert len(pre_entry) == 1
    assert recorded.first_monitor_poll_ts == parse_utc("2026-12-01T15:00:20.562116Z")
    assert all(not s.has_bid_ask and s.is_valid for s in recorded.monitoring_stream)
    assert parity["monitoring_rows_count"] == 191
    assert parity["minute_rows_count"] == 10
    assert parity["pre_entry_minute_rows"] == 1
    assert parity["selection_parity"]["available"] is True


def test_load_standalone_session_json(tmp_path: Path) -> None:
    cfg = _load_config()
    bundle = {
        "session_key": "2026-12-04",
        "daily_open": 7351.69,
        "prev_close_bars": [["2026-12-03", 7405.98]],
        "vix_prev_close": 18.46,
        "official_close": 7297.07,
        "spot_series": [["2026-12-04T15:00:00Z", 7350.0, "test_spot"]],
        "vix_series": [["2026-12-04T15:00:00Z", 21.5, "test_vix"]],
        "chain_snapshots": [
            {
                "snapshot_ts": "2026-12-04T15:00:00Z",
                "chain_fetch_completed_at": "2026-12-04T15:00:01Z",
                "spot_fetch_completed_at": "2026-12-04T15:00:02Z",
                "spot_price": 7350.0,
                "quotes": [
                    {
                        "symbol": "SPXW  261204P07300000",
                        "strike": 7300.0,
                        "option_type": "PUT",
                        "bid": 1.1,
                        "ask": 1.2,
                        "mark": 1.15,
                    }
                ],
            }
        ],
    }
    p = tmp_path / "standalone_20261204.json"
    p.write_text(json.dumps(bundle))
    sim_in = load_standalone_session_json(p, cfg)

    assert isinstance(sim_in, SimulationInput)
    assert sim_in.session_key == "2026-12-04"
    assert sim_in.daily_open == pytest.approx(7351.69)
    assert sim_in.official_close == pytest.approx(7297.07)
    assert sim_in.optional_held_streams == {}
    assert len(sim_in.chain_snapshots) == 1
    snap = sim_in.chain_snapshots[0]
    assert snap.receipt_ts == parse_utc("2026-12-04T15:00:02Z")
    assert snap.vix_price == pytest.approx(21.5)
    assert snap.is_proxy
    assert snap.timing_basis == "partial_fetch_completed_proxy"
    assert "missing_vix_fetch_completed_at" in snap.proxy_notes


def test_load_research_dataset_session_mini_spx() -> None:
    cfg = _load_config()
    mini_dir = REPO_ROOT / "tests" / "fixtures" / "research" / "mini_spx"
    sim_in = load_research_dataset_session(mini_dir, dt.date(2026, 3, 19), cfg)

    assert isinstance(sim_in, SimulationInput)
    assert sim_in.session_key == "2026-03-19"
    assert sim_in.daily_open == pytest.approx(6583.12)
    assert sim_in.official_close == pytest.approx(6606.49)
    assert len(sim_in.prev_close_bars) > 0
    assert sim_in.vix_prev_close is not None
    assert len(sim_in.chain_snapshots) == 753
    assert sim_in.optional_held_streams == {}
    first_snap = sim_in.chain_snapshots[0]
    assert first_snap.is_proxy
    assert first_snap.timing_basis == "snapshot_ts_proxy"
    # First chain snapshot (13:30:13Z) precedes the first same-day VIX tick (13:30:20Z)
    assert first_snap.vix_price is None
    vix_snaps = [s for s in sim_in.chain_snapshots if s.vix_price is not None]
    assert len(vix_snaps) > 0
    assert vix_snaps[0].vix_ts is not None
    assert vix_snaps[0].vix_ts <= vix_snaps[0].receipt_ts
    assert len(first_snap.quotes) > 0
    assert first_snap.quotes[0].symbol.startswith("SPXW  260319")


def test_load_pilot_audit_bundle_sanitized_and_deduped() -> None:
    if not AUDIT_ROOT.exists():
        pytest.skip("audit root not present on this machine")

    cfg = _load_config()
    bundle = load_pilot_audit_bundle(AUDIT_ROOT, REPO_ROOT, cfg)

    expected_keys = tuple(sorted(ACTIVATED_PILOT_SESSIONS))
    assert bundle["manifest_verification"]["audit_artifacts_ok"] is True
    assert tuple(sorted(bundle["recorded_evidence"].keys())) == expected_keys
    assert tuple(sorted(bundle["simulation_inputs"].keys())) == expected_keys
    assert tuple(sorted(bundle["opt_in_held_streams"].keys())) == expected_keys

    # 2026-11-16 trade 415 deduped cleanly from release evidence
    ev_1116 = bundle["recorded_evidence"]["2026-11-16"]
    assert ev_1116.trade_row is not None
    assert int(ev_1116.trade_row["id"]) == 415
    assert len(ev_1116.orders) == 2
    assert len(ev_1116.transactions) == 6
    assert ev_1116.profile.entry_pricing == "ask"
    assert ev_1116.profile.exit_pricing == "bid_ladder"
    assert ev_1116.profile.commission_per_contract == pytest.approx(1.15)
    assert ev_1116.profile.live_test_max_debit == pytest.approx(4.0)

    # Pre-open deployment config checks across cohorts
    assert bundle["simulation_inputs"]["2026-12-01"].profile.exit_pricing == "bid_ladder"
    p_1202 = bundle["simulation_inputs"]["2026-12-02"].profile
    assert p_1202.exit_pricing == "mid_walk"
    assert p_1202.commission_per_contract == pytest.approx(1.15)
    p_1203 = bundle["simulation_inputs"]["2026-12-03"].profile
    assert p_1203.entry_pricing == "ask"
    assert p_1203.exit_pricing == "mid_walk"
    assert p_1203.commission_per_contract == pytest.approx(1.22)
    assert bundle["simulation_inputs"]["2026-12-07"].profile.entry_pricing == "mid_walk"
    assert bundle["simulation_inputs"]["2026-12-16"].profile.entry_pricing == "mid_walk"

    # Strict Mode 2 isolation: zero opt-in held streams inside SimulationInput
    for sk in ACTIVATED_PILOT_SESSIONS:
        sim_in = bundle["simulation_inputs"][sk]
        assert sim_in.optional_held_streams == {}
        assert len(sim_in.chain_snapshots) >= 389

    # Sunday 2026-12-06 row preserved in prev_close_bars for policy testing
    bars_1207 = bundle["simulation_inputs"]["2026-12-07"].prev_close_bars
    assert any(d == dt.date(2026, 12, 6) for d, _ in bars_1207)

    # 2026-12-16 no-entry session
    ev_1216 = bundle["recorded_evidence"]["2026-12-16"]
    assert ev_1216.fly is None
    assert ev_1216.trade_row is None
    assert ev_1216.monitoring_stream == ()
    assert bundle["opt_in_held_streams"]["2026-12-16"] == {}

    # 2026-12-01 opt-in held stream kept outside SimulationInput
    ev_1201 = bundle["recorded_evidence"]["2026-12-01"]
    assert len(ev_1201.monitoring_stream) == 191
    assert ev_1201.fly is not None
    assert ev_1201.fly.symbols in bundle["opt_in_held_streams"]["2026-12-01"]
