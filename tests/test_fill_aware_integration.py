"""End-to-end acceptance, anti-leakage, and CLI determinism tests for fill-aware replay."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest

from butterfly_guy.core.config import load_config
from butterfly_guy.research.fill_aware.cli import main as fill_aware_cli_main
from butterfly_guy.research.fill_aware.engine import (
    run_independent_simulation,
    run_recorded_reconstruction,
)
from butterfly_guy.research.fill_aware.evidence import (
    load_dec01_fixture,
    load_research_dataset_session,
)
from butterfly_guy.research.fill_aware.models import (
    ChainSnapshot,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    RecordedSessionEvidence,
    ScenarioConfig,
    SessionProfile,
    SimulationInput,
)
from butterfly_guy.research.fill_aware.selection import rerank_shortlist

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "configs" / "config.yaml"
DEC01_EVIDENCE = REPO_ROOT / "tests" / "fixtures" / "execution" / "spx_live_20261201.json"
DEC01_PATHS = REPO_ROOT / "tests" / "fixtures" / "execution" / "spx_live_20261201_paths.json"
MINI_SPX_DIR = REPO_ROOT / "tests" / "fixtures" / "research" / "mini_spx"
AUDIT_ROOT = (
    REPO_ROOT.parent
    / "Butterflyguy"
    / "reports"
    / "research"
    / "spx-live-replay-audit"
    / "20261218T0500Z"
)


def _occ(exp: dt.date, direction: str, strike: float) -> str:
    cp = "C" if direction == "CALL" else "P"
    return f"SPXW  {exp.strftime('%y%m%d')}{cp}{int(round(strike * 1000)):08d}"


def _make_chain_snap(
    *,
    session_key: str,
    snap_ts: dt.datetime,
    receipt_ts: dt.datetime,
    spot: float,
    vix: float,
    direction: str,
    specs: list[tuple[float, int, float, float, float, float, float, float]],
) -> ChainSnapshot:
    exp = dt.date.fromisoformat(session_key)
    quotes: list[LegQuote] = []
    seen: set[tuple[str, float]] = set()
    for center, width, lb, la, cb, ca, ub, ua in specs:
        for strike, bid, ask in (
            (center - width, lb, la),
            (center, cb, ca),
            (center + width, ub, ua),
        ):
            key = (direction, strike)
            if key in seen:
                continue
            seen.add(key)
            quotes.append(
                LegQuote(
                    symbol=_occ(exp, direction, strike),
                    strike=strike,
                    option_type=direction,  # type: ignore[arg-type]
                    expiration=exp,
                    bid=bid,
                    ask=ask,
                    mark=round((bid + ask) / 2.0, 4),
                    open_interest=500,
                    event_ts=snap_ts,
                    snapshot_ts=snap_ts,
                    receipt_ts=receipt_ts,
                    source="synthetic_chain",
                )
            )
    return ChainSnapshot(
        session_key=session_key,
        snapshot_ts=snap_ts,
        receipt_ts=receipt_ts,
        event_ts=snap_ts,
        spot_price=spot,
        vix_price=vix,
        vix_ts=snap_ts,
        quotes=tuple(quotes),
        source="synthetic_chain",
        timing_basis="explicit_test",
    )


def _fly_quote_snap(
    fly: FlySpec,
    *,
    ts: dt.datetime,
    mark_lower: float,
    mark_center: float,
    mark_upper: float,
    spread: float = 0.10,
) -> FlyQuoteSnapshot:
    half = spread / 2.0
    lo = LegQuote(
        symbol=fly.lower_symbol,
        strike=fly.lower_strike,
        option_type=fly.direction,
        expiration=fly.expiration,
        bid=max(0.0, round(mark_lower - half, 4)),
        ask=round(mark_lower + half, 4),
        mark=mark_lower,
        snapshot_ts=ts,
        receipt_ts=ts,
        source="synthetic_monitor",
    )
    ce = LegQuote(
        symbol=fly.center_symbol,
        strike=fly.center_strike,
        option_type=fly.direction,
        expiration=fly.expiration,
        bid=max(0.0, round(mark_center - half, 4)),
        ask=round(mark_center + half, 4),
        mark=mark_center,
        snapshot_ts=ts,
        receipt_ts=ts,
        source="synthetic_monitor",
    )
    up = LegQuote(
        symbol=fly.upper_symbol,
        strike=fly.upper_strike,
        option_type=fly.direction,
        expiration=fly.expiration,
        bid=max(0.0, round(mark_upper - half, 4)),
        ask=round(mark_upper + half, 4),
        mark=mark_upper,
        snapshot_ts=ts,
        receipt_ts=ts,
        source="synthetic_monitor",
    )
    return FlyQuoteSnapshot(
        fly=fly,
        lower=lo,
        center=ce,
        upper=up,
        event_ts=ts,
        snapshot_ts=ts,
        receipt_ts=ts,
        source="synthetic_monitor",
        is_valid=True,
        has_bid_ask=True,
    )


def test_dec01_calibration_shortlist_paths_and_cash() -> None:
    """Dec 1: 7465 vs 7470 shortlist, 4.10 peak / 1.60 mark, minute miss, -$214.22 net."""
    cfg = load_config(CONFIG_PATH)
    ev, parity = load_dec01_fixture(DEC01_EVIDENCE, DEC01_PATHS, CONFIG_PATH)

    sel_parity = parity["selection_parity"]
    live_sel = rerank_shortlist(
        sel_parity["live_per_width"],
        sel_parity["live_spot"],
        vix=20.15,
        direction="CALL",
    )
    db_sel = rerank_shortlist(
        sel_parity["db_per_width"],
        sel_parity["db_spot"],
        vix=20.15,
        direction="CALL",
    )
    assert live_sel["selected_center"] == 7465.0
    assert db_sel["selected_center"] == 7470.0
    assert live_sel["target_center"] == 7465.0
    assert db_sel["target_center"] == 7465.0

    # Raw 191-poll live monitor reconstruction
    res_raw = run_recorded_reconstruction(
        ev, cfg, ScenarioConfig(scenario_id="dec01_raw")
    )
    assert res_raw.traded is True
    assert res_raw.entry_price == 3.85
    assert res_raw.metadata["computed_peak"] == 4.10
    assert res_raw.metadata["computed_signal_mark"] == 1.60
    assert res_raw.metadata["computed_signal_reason"] == "drawdown_morning"
    assert res_raw.metadata["computed_signal_ts"] == "2026-12-01T15:09:24.763410+00:00"
    assert res_raw.cash_ledger.gross_pnl_usd == -205.00
    assert res_raw.cash_ledger.fees_usd == 9.22
    assert res_raw.cash_ledger.net_pnl_usd == -214.22
    assert res_raw.cash_ledger.fee_status == "confirmed"

    # Short 10-row minute fixture excludes 15:00:00Z, misses signal, stays open
    res_min = run_recorded_reconstruction(
        ev,
        cfg,
        ScenarioConfig(scenario_id="dec01_min", monitor_cadence="db_1m"),
        use_minute_stream=True,
    )
    assert res_min.metadata["excluded_pre_entry_count"] == 1
    assert res_min.metadata["evaluated_obs_count"] == 9
    assert res_min.metadata["ever_in_profit"] is False
    assert res_min.metadata["computed_peak"] == 3.85
    assert res_min.metadata["computed_signal_reason"] is None


def test_dec08_cadence_and_baseline_basis_coincidence() -> None:
    """Dec 8: 3.65 debit hits 4.02 peak; 1-min downsampled maxes at 3.42 and never arms."""
    cfg = load_config(CONFIG_PATH)
    exp = dt.date(2026, 12, 8)
    fly = FlySpec(
        underlying="SPX",
        expiration=exp,
        direction="CALL",
        wing_width=40,
        lower_strike=7280.0,
        center_strike=7320.0,
        upper_strike=7360.0,
        lower_symbol=_occ(exp, "CALL", 7280.0),
        center_symbol=_occ(exp, "CALL", 7320.0),
        upper_symbol=_occ(exp, "CALL", 7360.0),
    )
    entry_ts = dt.datetime(2026, 12, 8, 15, 0, 8, tzinfo=dt.timezone.utc)
    # Minute marks stay <= 3.42, while intra-minute spikes to 4.02 then drops to 1.59
    t0 = dt.datetime(2026, 12, 8, 15, 1, 0, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 12, 8, 15, 1, 30, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 8, 15, 2, 0, tzinfo=dt.timezone.utc)
    t3 = dt.datetime(2026, 12, 8, 15, 31, 0, tzinfo=dt.timezone.utc)
    t4 = dt.datetime(2026, 12, 8, 15, 31, 13, 813621, tzinfo=dt.timezone.utc)
    t5 = dt.datetime(2026, 12, 8, 15, 32, 0, tzinfo=dt.timezone.utc)
    stream = (
        _fly_quote_snap(fly, ts=t0, mark_lower=4.42, mark_center=0.60, mark_upper=0.20),
        _fly_quote_snap(fly, ts=t1, mark_lower=5.02, mark_center=0.60, mark_upper=0.20),
        _fly_quote_snap(fly, ts=t2, mark_lower=4.35, mark_center=0.60, mark_upper=0.20),
        _fly_quote_snap(fly, ts=t3, mark_lower=4.00, mark_center=0.60, mark_upper=0.20),
        _fly_quote_snap(fly, ts=t4, mark_lower=2.59, mark_center=0.60, mark_upper=0.20),
        _fly_quote_snap(fly, ts=t5, mark_lower=2.20, mark_center=0.60, mark_upper=0.20),
    )
    profile = SessionProfile(
        session_key="2026-12-08",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        commission_per_contract=1.22,
    )
    trade_row = {
        "id": 100005,
        "trade_date": "2026-12-08",
        "direction": "CALL",
        "wing_width": 40,
        "center_strike": 7320.0,
        "lower_strike": 7280.0,
        "upper_strike": 7360.0,
        "entry_price": 3.65,
        "entry_time": entry_ts.isoformat(),
        "exit_price": 1.55,
        "exit_time": "2026-12-08T15:31:16+00:00",
        "exit_reason": "drawdown_morning",
        "quantity": 1,
        "lower_symbol": fly.lower_symbol,
        "center_symbol": fly.center_symbol,
        "upper_symbol": fly.upper_symbol,
        "pnl": -2.10,
        "metadata": {},
    }
    ev_live = RecordedSessionEvidence(
        session_key="2026-12-08",
        category="automated_pilot_filled",
        profile=profile,
        config=cfg,
        fly=fly,
        trade_row=trade_row,
        orders=(),
        intents=(),
        transactions=(),
        decision_log=(),
        daily_risk_state=None,
        monitoring_stream=stream,
        post_exit_stream=(),
        minute_db_stream=(),
        official_close=None,
    )

    res_raw = run_recorded_reconstruction(ev_live, cfg, ScenarioConfig(scenario_id="raw"))
    assert res_raw.metadata["ever_in_profit"] is True
    assert res_raw.metadata["computed_peak"] == 4.02
    assert res_raw.metadata["computed_signal_reason"] == "drawdown_morning"

    # Downsampled 1-minute from the SAME stream misses 4.02 and stays unarmed at 3.65!
    res_1m = run_recorded_reconstruction(
        ev_live,
        cfg,
        ScenarioConfig(scenario_id="1m_le", monitor_cadence="downsample_1m_le"),
    )
    assert res_1m.metadata["ever_in_profit"] is False
    assert res_1m.metadata["computed_peak"] == 3.65
    assert res_1m.metadata["computed_signal_reason"] is None

    # With lower baseline entry basis (3.3188 < 3.42), the 1-min stream arms drawdown_morning
    ev_baseline_basis = RecordedSessionEvidence(
        **{
            **ev_live.__dict__,
            "trade_row": {**trade_row, "entry_price": 3.3188},
        }
    )
    res_1m_low_basis = run_recorded_reconstruction(
        ev_baseline_basis,
        cfg,
        ScenarioConfig(scenario_id="1m_le_low", monitor_cadence="downsample_1m_le"),
    )
    assert res_1m_low_basis.metadata["ever_in_profit"] is True
    assert res_1m_low_basis.metadata["computed_peak"] == 3.42
    assert res_1m_low_basis.metadata["computed_signal_reason"] == "drawdown_morning"


def test_dec11_blocked_then_eligible_and_dec16_exhausted() -> None:
    """Dec 11: blocked first -> later eligible (filled vs unfilled); Dec 16: exhausted block."""
    cfg = load_config(CONFIG_PATH)
    profile_11 = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        live_test_max_debit=4.00,
        commission_per_contract=1.22,
    )
    # 15:00 VIX=26.09 (> 24.5 -> 50W PUT, mark=4.72 > 4.00 -> blocked)
    # 15:32 VIX=24.34 (<= 24.5 -> 30W PUT, mark=2.73, ask=2.90 -> eligible)
    t1500 = dt.datetime(2026, 12, 11, 15, 0, 2, tzinfo=dt.timezone.utc)
    t1532 = dt.datetime(2026, 12, 11, 15, 32, 2, tzinfo=dt.timezone.utc)
    t1532_15 = dt.datetime(2026, 12, 11, 15, 32, 17, tzinfo=dt.timezone.utc)
    t2100 = dt.datetime(2026, 12, 11, 21, 0, 0, tzinfo=dt.timezone.utc)

    s1500 = _make_chain_snap(
        session_key="2026-12-11",
        snap_ts=t1500,
        receipt_ts=t1500,
        spot=7020.0,
        vix=26.09,
        direction="PUT",
        specs=[(6935.0, 50, 0.25, 0.35, 1.50, 1.55, 7.45, 7.75)],
    )
    # 30W PUT at 15:32: mark = 2.75, ask = 2.95 -> step 0 limit = 2.75
    s1532 = _make_chain_snap(
        session_key="2026-12-11",
        snap_ts=t1532,
        receipt_ts=t1532,
        spot=7070.0,
        vix=24.34,
        direction="PUT",
        specs=[(7015.0, 30, 0.45, 0.55, 1.35, 1.40, 4.95, 5.15)],
    )
    s1532_ask_cross = _make_chain_snap(
        session_key="2026-12-11",
        snap_ts=t1532_15,
        receipt_ts=t1532_15,
        spot=7070.0,
        vix=24.34,
        direction="PUT",
        specs=[(7015.0, 30, 0.45, 0.50, 1.40, 1.45, 4.90, 5.05)],  # ask = 2.75 <= 2.75
    )
    s2100 = _make_chain_snap(
        session_key="2026-12-11",
        snap_ts=t2100,
        receipt_ts=t2100,
        spot=7060.0,
        vix=24.0,
        direction="PUT",
        specs=[(7015.0, 30, 0.00, 0.05, 0.00, 0.05, 0.00, 0.05)],
    )

    sim_filled = SimulationInput(
        session_key="2026-12-11",
        profile=profile_11,
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=7060.0,
        chain_snapshots=(s1500, s1532, s1532_ask_cross, s2100),
        spot_series=(),
        vix_series=(),
    )
    res_filled = run_independent_simulation(
        sim_filled,
        cfg,
        ScenarioConfig(
            scenario_id="dec11_touch_fill",
            fill_policy="touch_only",
            allow_submit_quote_immediate_fill=False,
        ),
    )
    assert res_filled.traded is True
    assert res_filled.fly is not None
    assert res_filled.fly.wing_width == 30
    assert res_filled.fly.center_strike == 7015.0
    assert res_filled.entry_price == 2.80

    # Eligible order under touch_only without subsequent intra-window quotes is inadequate_coverage
    sim_inadequate = SimulationInput(
        **{**sim_filled.__dict__, "chain_snapshots": (s1500, s1532, s2100)}
    )
    res_inadequate = run_independent_simulation(
        sim_inadequate,
        cfg,
        ScenarioConfig(
            scenario_id="dec11_touch_inadequate",
            fill_policy="touch_only",
            allow_submit_quote_immediate_fill=False,
        ),
    )
    assert res_inadequate.traded is False
    assert res_inadequate.exit_reason == "unfilled_inadequate_coverage"
    assert res_inadequate.outcome_status == "unknown"
    assert res_inadequate.cash_ledger.net_pnl_usd is None
    assert res_inadequate.cash_ledger.fee_status == "unavailable"
    assert res_inadequate.entry_lifecycle is not None
    assert len(res_inadequate.entry_lifecycle.steps) >= 1

    # Adding an observed non-crossing quote inside the window yields confirmed non-fill ($0)
    t1532_08 = t1532 + dt.timedelta(seconds=8)
    s1532_nocross = _make_chain_snap(
        session_key="2026-12-11",
        snap_ts=t1532_08,
        receipt_ts=t1532_08,
        spot=7070.0,
        vix=24.34,
        direction="PUT",
        specs=[(7015.0, 30, 0.50, 0.60, 1.30, 1.35, 5.10, 5.30)],  # ask=3.20 > 2.80
    )
    sim_observed_unfilled = SimulationInput(
        **{**sim_filled.__dict__, "chain_snapshots": (s1500, s1532, s1532_nocross, s2100)}
    )
    res_unfilled = run_independent_simulation(
        sim_observed_unfilled,
        cfg,
        ScenarioConfig(
            scenario_id="dec11_touch_unfilled",
            fill_policy="touch_only",
            allow_submit_quote_immediate_fill=False,
        ),
    )
    assert res_unfilled.traded is False
    assert res_unfilled.exit_reason == "unfilled_observed_no_cross"
    assert res_unfilled.outcome_status == "unfilled"
    assert res_unfilled.cash_ledger.net_pnl_usd == 0.0
    assert res_unfilled.cash_ledger.fee_status == "none"

    # Dec 16-style exhausted eligibility -> confirmed_no_entry / blocked_debit_cap
    t16 = dt.datetime(2026, 12, 16, 15, 0, 2, tzinfo=dt.timezone.utc)
    s16 = _make_chain_snap(
        session_key="2026-12-16",
        snap_ts=t16,
        receipt_ts=t16,
        spot=6930.0,
        vix=25.03,
        direction="CALL",
        specs=[(6995.0, 50, 7.20, 7.50, 1.55, 1.60, 0.25, 0.35)],  # mark=4.37 > 4.00
    )
    sim_16 = SimulationInput(
        session_key="2026-12-16",
        profile=SessionProfile(
            session_key="2026-12-16",
            entry_pricing="mid_walk",
            exit_pricing="mid_walk",
            live_test_max_debit=4.00,
        ),
        config=cfg,
        daily_open=6930.0,
        prev_close_bars=((dt.date(2026, 12, 15), 6910.0),),
        vix_prev_close=25.0,
        official_close=6930.0,
        chain_snapshots=(s16,),
        spot_series=(),
        vix_series=(),
    )
    res_16 = run_independent_simulation(sim_16, cfg)
    assert res_16.traded is False
    assert res_16.outcome_status == "confirmed_no_entry"
    assert res_16.exit_reason == "blocked_debit_cap"
    assert res_16.cash_ledger.net_pnl_usd == 0.0


def test_nov19_halted_exit_settlement_and_dec02_manual_separation() -> None:
    """Nov 19 halted settlement and Dec 2 manual close stay distinct from bot exits."""
    cfg = load_config(CONFIG_PATH)

    # Nov 19 synthetic halt + OTM settlement
    exp19 = dt.date(2026, 11, 19)
    fly19 = FlySpec(
        underlying="SPX",
        expiration=exp19,
        direction="CALL",
        wing_width=40,
        lower_strike=7435.0,
        center_strike=7475.0,
        upper_strike=7515.0,
        lower_symbol=_occ(exp19, "CALL", 7435.0),
        center_symbol=_occ(exp19, "CALL", 7475.0),
        upper_symbol=_occ(exp19, "CALL", 7515.0),
    )
    txns19 = (
        {
            "activityId": 1,
            "time": "2026-11-19T15:00:18+0000",
            "type": "TRADE",
            "status": "VALID",
            "netAmount": -379.79,
            "transferItems": [
                {"feeType": "COMMISSION", "cost": -2.60, "instrument": {"assetType": "CURRENCY"}},
                {
                    "feeType": "INDEX_OPTION_FEE",
                    "cost": -2.15,
                    "instrument": {"assetType": "CURRENCY"},
                },
                {"feeType": "OPT_REG_FEE", "cost": -0.04, "instrument": {"assetType": "CURRENCY"}},
                {
                    "positionEffect": "OPENING",
                    "amount": 1.0,
                    "cost": -500.0,
                    "instrument": {"assetType": "OPTION", "symbol": fly19.lower_symbol},
                },
                {
                    "positionEffect": "OPENING",
                    "amount": -2.0,
                    "cost": 200.0,
                    "instrument": {"assetType": "OPTION", "symbol": fly19.center_symbol},
                },
                {
                    "positionEffect": "OPENING",
                    "amount": 1.0,
                    "cost": -75.0,
                    "instrument": {"assetType": "OPTION", "symbol": fly19.upper_symbol},
                },
            ],
        },
    )
    ev19 = RecordedSessionEvidence(
        session_key="2026-11-19",
        category="automated_pilot_filled",
        profile=SessionProfile(session_key="2026-11-19", commission_per_contract=1.15),
        config=cfg,
        fly=fly19,
        trade_row={
            "id": 100000,
            "trade_date": "2026-11-19",
            "direction": "CALL",
            "wing_width": 40,
            "center_strike": 7475.0,
            "lower_strike": 7435.0,
            "upper_strike": 7515.0,
            "entry_price": 3.75,
            "entry_time": "2026-11-19T15:00:18+00:00",
            "exit_price": 0.0,
            "exit_time": "2026-11-19T21:00:00+00:00",
            "exit_reason": "cash_settled",
            "pnl": -3.7979,
            "quantity": 1,
            "lower_symbol": fly19.lower_symbol,
            "center_symbol": fly19.center_symbol,
            "upper_symbol": fly19.upper_symbol,
            "metadata": {
                "pending_exit": {
                    "reason": "drawdown_morning",
                    "signal_time": "2026-11-19T15:19:53.958012+00:00",
                }
            },
        },
        orders=(),
        intents=(),
        transactions=txns19,
        decision_log=(
            {
                "ts": "2026-11-19T15:20:18.100000+00:00",
                "event_type": "monitor_stopped_unknown_broker_state",
            },
        ),
        daily_risk_state=None,
        monitoring_stream=(
            _fly_quote_snap(
                fly19,
                ts=dt.datetime(2026, 11, 19, 15, 19, 50, tzinfo=dt.timezone.utc),
                mark_lower=5.0,
                mark_center=0.5,
                mark_upper=0.2,
            ),
        ),
        post_exit_stream=(),
        minute_db_stream=(),
        official_close=7175.84,
    )
    res19 = run_recorded_reconstruction(ev19, cfg)
    assert res19.outcome_status == "settled"
    assert res19.exit_reason == "cash_settled"
    assert res19.cash_ledger.gross_pnl_usd == -375.00
    assert res19.cash_ledger.fees_usd == 4.79
    assert res19.cash_ledger.net_pnl_usd == -379.79
    assert any(e.stage == "halt" for e in res19.events)

    # Dec 2 manual close separation
    ev02 = RecordedSessionEvidence(
        session_key="2026-12-02",
        category="automated_pilot_filled",
        profile=SessionProfile(session_key="2026-12-02", commission_per_contract=1.15),
        config=cfg,
        fly=FlySpec(
            underlying="SPX",
            expiration=dt.date(2026, 12, 2),
            direction="PUT",
            wing_width=30,
            lower_strike=7330.0,
            center_strike=7360.0,
            upper_strike=7390.0,
        ),
        trade_row={
            "id": 100002,
            "trade_date": "2026-12-02",
            "direction": "PUT",
            "wing_width": 30,
            "center_strike": 7360.0,
            "lower_strike": 7330.0,
            "upper_strike": 7390.0,
            "entry_price": 3.00,
            "entry_time": "2026-12-02T15:00:18+00:00",
            "exit_price": 5.40,
            "exit_time": "2026-12-02T15:45:29+00:00",
            "exit_reason": "manual_close",
            "pnl": 2.40,
            "quantity": 1,
            "metadata": {},
        },
        orders=(),
        intents=(),
        transactions=(),
        decision_log=(),
        daily_risk_state=None,
        monitoring_stream=(),
        post_exit_stream=(),
        minute_db_stream=(),
        official_close=None,
    )
    res02 = run_recorded_reconstruction(ev02, cfg)
    assert res02.exit_reason == "manual_close"
    assert any(e.stage == "intervention" and e.status == "manual_close" for e in res02.events)


def test_standalone_mini_spx_simulation_and_anti_leakage() -> None:
    """Mode 2 runs on mini_spx without audit rows, and future edits do not alter past decisions."""
    cfg = load_config(CONFIG_PATH)
    sim_in = load_research_dataset_session(MINI_SPX_DIR, dt.date(2026, 4, 16), cfg)
    res = run_independent_simulation(sim_in, cfg)
    assert res.mode == "independent_simulation"
    assert res.traded is True
    assert res.fly is not None
    assert res.entry_ts is not None
    assert res.cash_ledger.fee_status == "estimated"

    # Anti-leakage 1: mutating snapshots strictly after cutoff T must NOT alter events <= T
    cutoff_ts = res.entry_ts + dt.timedelta(minutes=5)
    mutated_snaps = []
    for cs in sim_in.chain_snapshots:
        if cs.receipt_ts <= cutoff_ts:
            mutated_snaps.append(cs)
        else:
            corrupted_quotes = tuple(
                LegQuote(
                    **{**q.__dict__, "bid": 0.01, "ask": 99.0, "mark": 49.5}
                )
                for q in cs.quotes
            )
            mutated_snaps.append(
                ChainSnapshot(
                    **{
                        **cs.__dict__,
                        "quotes": corrupted_quotes,
                        "spot_price": 9999.0,
                        "vix_price": 80.0,
                    }
                )
            )
    mutated_input = SimulationInput(
        **{
            **sim_in.__dict__,
            "chain_snapshots": tuple(mutated_snaps),
            "official_close": 1234.56,
        }
    )
    res_mut = run_independent_simulation(mutated_input, cfg)

    orig_early = [e.to_dict() for e in res.events if e.decision_ts_utc <= cutoff_ts]
    mut_early = [e.to_dict() for e in res_mut.events if e.decision_ts_utc <= cutoff_ts]
    assert orig_early == mut_early
    assert res_mut.fly == res.fly
    assert res_mut.entry_price == res.entry_price
    assert res_mut.entry_ts == res.entry_ts

    # Anti-leakage 2: optional_held_streams without opt-in flag has zero effect
    dummy_held = {
        res.fly.symbols: (
            _fly_quote_snap(
                res.fly,
                ts=res.entry_ts + dt.timedelta(seconds=5),
                mark_lower=99.0,
                mark_center=0.1,
                mark_upper=0.1,
            ),
        )
    }
    res_with_ignored_held = run_independent_simulation(
        SimulationInput(**{**sim_in.__dict__, "optional_held_streams": dummy_held}),
        cfg,
    )
    assert [e.to_dict() for e in res_with_ignored_held.events] == [
        e.to_dict() for e in res.events
    ]


def test_cli_determinism_reconstruct_and_simulate(tmp_path: Path) -> None:
    """Running CLI twice into clean directories yields byte-identical deterministic outputs."""
    out1 = tmp_path / "run_a"
    out2 = tmp_path / "run_b"

    for out_dir, run_id in ((out1, "r1"), (out2, "r2")):
        rc = fill_aware_cli_main(
            [
                "reconstruct",
                "--fixture-evidence",
                str(DEC01_EVIDENCE),
                "--fixture-paths",
                str(DEC01_PATHS),
                "--config",
                str(CONFIG_PATH),
                "--out",
                str(out_dir),
                "--run-id",
                run_id,
            ]
        )
        assert rc == 0

    for fname in ("result.json", "event_ledger.jsonl"):
        assert (out1 / "r1" / fname).read_bytes() == (out2 / "r2" / fname).read_bytes()

    sim1 = tmp_path / "sim_a"
    sim2 = tmp_path / "sim_b"
    for out_dir, run_id in ((sim1, "s1"), (sim2, "s2")):
        rc = fill_aware_cli_main(
            [
                "simulate",
                "--dataset-dir",
                str(MINI_SPX_DIR),
                "--date",
                "2026-03-19",
                "--config",
                str(CONFIG_PATH),
                "--out",
                str(out_dir),
                "--run-id",
                run_id,
            ]
        )
        assert rc == 0

    for fname in ("result.json", "event_ledger.jsonl"):
        assert (sim1 / "s1" / fname).read_bytes() == (sim2 / "s2" / fname).read_bytes()


@pytest.mark.skipif(
    not AUDIT_ROOT.exists(),
    reason="private pilot audit directory not present",
)
def test_pilot_12_sessions_reconciliation_cohorts_and_determinism(tmp_path: Path) -> None:
    """Opt-in 12-session reconciliation against the frozen pilot audit."""
    out1 = tmp_path / "cmp_a"
    out2 = tmp_path / "cmp_b"

    for out_dir, run_id in ((out1, "c1"), (out2, "c2")):
        rc = fill_aware_cli_main(
            [
                "compare",
                "--audit-root",
                str(AUDIT_ROOT),
                "--config",
                str(CONFIG_PATH),
                "--out",
                str(out_dir),
                "--run-id",
                run_id,
            ]
        )
        assert rc == 0

    for fname in ("session_comparison.csv", "event_ledger.jsonl", "summary.json", "report.md"):
        h1 = hashlib.sha256((out1 / "c1" / fname).read_bytes()).hexdigest()
        h2 = hashlib.sha256((out2 / "c2" / fname).read_bytes()).hexdigest()
        assert h1 == h2, f"non-deterministic output in {fname}"

    summary = json.loads((out1 / "c1" / "summary.json").read_text())
    dc = summary["disposition_counts"]
    assert dc == {
        "activated_sessions": 12,
        "actual_entries": 11,
        "confirmed_no_entry": 1,
        "bot_intraday_exits": 8,
        "operator_manual_closes": 2,
        "halted_cash_settled": 1,
    }
    rct = summary["reconstruction_cash_totals"]
    assert rct["gross_pnl_usd"] == -810.00
    assert rct["fees_usd"] == 100.59
    assert rct["net_pnl_usd"] == -910.59

    cohorts = {c["cohort"]: c for c in summary["cohorts"]}
    c7 = cohorts["common_db_and_live_automated_intraday_exits"]
    assert c7["denominator"] == 7
    assert c7["sessions"] == [
        "2026-11-16",
        "2026-12-01",
        "2026-12-03",
        "2026-12-08",
        "2026-12-10",
        "2026-12-11",
        "2026-12-14",
    ]
    assert c7["live_minus_db"]["sum"] == 506.65

    c2 = cohorts["common_db_and_live_automated_intraday_exits_same_fly"]
    assert c2["denominator"] == 2
    assert c2["sessions"] == ["2026-12-03", "2026-12-08"]
    assert c2["live_minus_db"]["sum"] == -14.37

    # Verify Nov 19 halted settlement event and settled outcome in exported artifacts
    ledger_lines = [
        json.loads(line)
        for line in (out1 / "c1" / "event_ledger.jsonl").read_text().splitlines()
        if line.strip()
    ]
    nov19_rec_events = [
        ev
        for ev in ledger_lines
        if ev["session_key"] == "2026-11-19" and ev["mode"] == "recorded_reconstruction"
    ]
    assert any(ev["stage"] == "halt" for ev in nov19_rec_events)
    assert any(
        ev["stage"] == "settlement" and ev["status"] == "settled"
        for ev in nov19_rec_events
    )
    with (out1 / "c1" / "session_comparison.csv").open(newline="") as fh:
        csv_rows = list(csv.DictReader(fh))
    nov19_row = next(r for r in csv_rows if r["session_key"] == "2026-11-19")
    assert nov19_row["live_disposition"] == "halted_cash_settled"
    assert nov19_row["rec_exit_reason"] == "cash_settled"

    # Verify Finding 03 unresolved coverage handling in sim_touch_only
    touch_agg = summary["sim_ablations"]["sim_touch_only"]["aggregate"]
    assert touch_agg["unresolved_count"] == 6
    assert touch_agg["inadequate_coverage_count"] == 6
    assert touch_agg["resolved_count"] == 6
    assert touch_agg["net_pnl_usd"] is None
    assert touch_agg["resolved_net_pnl_usd"] == -946.56

    # Verify accounting follows exit/settlement on all 11 primary simulated pilot trades
    sim_by_sk: dict[str, list[dict[str, object]]] = {}
    for ev in ledger_lines:
        if ev["mode"] == "independent_simulation":
            sim_by_sk.setdefault(ev["session_key"], []).append(ev)
    traded_sim_sessions = [
        r["session_key"] for r in csv_rows if r["sim_mid_cross_traded"] == "True"
    ]
    assert len(traded_sim_sessions) == 11
    for sk in traded_sim_sessions:
        sevs = sim_by_sk[sk]
        final_ts = sevs[-1]["decision_ts_utc"]
        at_final = [e["stage"] for e in sevs if e["decision_ts_utc"] == final_ts]
        assert at_final[-1] == "accounting"

    # Fixed-clock causal availability must differ from wait_for_complete on at least one session
    sim_wait = summary["sim_ablations"]["sim_primary_mid_cross"]["per_session"]
    sim_fixed = summary["sim_ablations"]["sim_fixed_clock_causal"]["per_session"]
    assert any(sim_wait[d]["strikes"] != sim_fixed[d]["strikes"] for d in sim_wait)
