"""Adversarial regression tests for Phase 2 independent-review findings 01-05."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path

import pytest

from butterfly_guy.core.config import load_config
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.research.fill_aware.comparison import (
    _aggregate_sim,
    _cohort_record,
    _render_report,
)
from butterfly_guy.research.fill_aware.engine import run_independent_simulation
from butterfly_guy.research.fill_aware.execution import simulate_exit_lifecycle
from butterfly_guy.research.fill_aware.models import (
    CashLedger,
    ChainSnapshot,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    OrderLifecycleResult,
    OrderStepRecord,
    ScenarioConfig,
    SessionProfile,
    SessionReplayResult,
    SimulationInput,
)
from butterfly_guy.research.fill_aware.position import replay_position
from butterfly_guy.research.fill_aware.selection import (
    evaluate_entry_snapshot,
    reprice_locked_fly,
)
from butterfly_guy.research.fill_aware.timing import build_fly_quote_snapshot

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "configs" / "config.yaml"


def _occ(exp: dt.date, direction: str, strike: float) -> str:
    cp = "C" if direction == "CALL" else "P"
    return f"SPXW  {exp:%y%m%d}{cp}{round(strike * 1000):08d}"


def _build_put_snapshot(
    *,
    session_key: str = "2026-12-11",
    snap_ts: dt.datetime,
    receipt_ts: dt.datetime,
    vix_ts: dt.datetime | None = None,
    leg_event_ts: dt.datetime | None = None,
    leg_receipt_ts: dt.datetime | None = None,
    spot: float = 7070.0,
    vix: float = 24.34,
    specs: list[tuple[float, int, float, float, float, float, float, float]] | None = None,
) -> ChainSnapshot:
    exp = dt.date.fromisoformat(session_key)
    use_specs = specs or [(7015.0, 30, 0.45, 0.55, 1.35, 1.40, 4.95, 5.15)]
    quotes: list[LegQuote] = []
    seen: set[float] = set()
    for center, width, lb, la, cb, ca, ub, ua in use_specs:
        for strike, bid, ask in (
            (center - width, lb, la),
            (center, cb, ca),
            (center + width, ub, ua),
        ):
            if strike in seen:
                continue
            seen.add(strike)
            quotes.append(
                LegQuote(
                    symbol=_occ(exp, "PUT", strike),
                    strike=strike,
                    option_type="PUT",
                    expiration=exp,
                    bid=bid,
                    ask=ask,
                    mark=round((bid + ask) / 2.0, 4),
                    open_interest=500,
                    event_ts=leg_event_ts if leg_event_ts is not None else snap_ts,
                    snapshot_ts=snap_ts,
                    receipt_ts=leg_receipt_ts if leg_receipt_ts is not None else receipt_ts,
                    source="adversarial_test",
                )
            )
    return ChainSnapshot(
        session_key=session_key,
        snapshot_ts=snap_ts,
        receipt_ts=receipt_ts,
        event_ts=snap_ts,
        spot_price=spot,
        vix_price=vix,
        vix_ts=vix_ts if vix_ts is not None else snap_ts,
        quotes=tuple(quotes),
        source="adversarial_test",
        timing_basis="explicit_test",
    )


def _put_fly(session_key: str = "2026-12-11") -> FlySpec:
    exp = dt.date.fromisoformat(session_key)
    return FlySpec(
        underlying="SPX",
        expiration=exp,
        direction="PUT",
        wing_width=30,
        lower_strike=6985.0,
        center_strike=7015.0,
        upper_strike=7045.0,
        lower_symbol=_occ(exp, "PUT", 6985.0),
        center_symbol=_occ(exp, "PUT", 7015.0),
        upper_symbol=_occ(exp, "PUT", 7045.0),
    )


def _fly_obs(
    fly: FlySpec,
    *,
    ts: dt.datetime,
    mark_lower: float,
    mark_center: float,
    mark_upper: float,
    spread: float = 0.10,
) -> FlyQuoteSnapshot:
    half = spread / 2.0
    legs = tuple(
        LegQuote(
            symbol=sym,
            strike=strike,
            option_type=fly.direction,
            expiration=fly.expiration,
            bid=max(0.0, mark - half),
            ask=mark + half,
            mark=mark,
            event_ts=ts,
            snapshot_ts=ts,
            receipt_ts=ts,
            source="adversarial_monitor",
        )
        for sym, strike, mark in (
            (fly.lower_symbol, fly.lower_strike, mark_lower),
            (fly.center_symbol, fly.center_strike, mark_center),
            (fly.upper_symbol, fly.upper_strike, mark_upper),
        )
    )
    return FlyQuoteSnapshot(
        fly=fly,
        lower=legs[0],
        center=legs[1],
        upper=legs[2],
        event_ts=ts,
        snapshot_ts=ts,
        receipt_ts=ts,
        source="adversarial_monitor",
        is_valid=True,
        has_bid_ask=True,
    )


# ---------------------------------------------------------------------------
# Finding 01 — Lookahead & staleness causal enforcement
# ---------------------------------------------------------------------------


def test_future_vix_observation_rejected() -> None:
    """A ChainSnapshot referencing a future vix_ts must be rejected rather than filled."""
    cfg = load_config(CONFIG_PATH)
    t1500 = dt.datetime(2026, 12, 11, 15, 0, 2, tzinfo=dt.timezone.utc)
    future_vix_ts = t1500 + dt.timedelta(minutes=5)
    snap = _build_put_snapshot(
        snap_ts=t1500,
        receipt_ts=t1500,
        vix_ts=future_vix_ts,
    )
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        live_test_max_debit=4.00,
    )
    ev = evaluate_entry_snapshot(
        snapshot=snap,
        prev_close=7080.0,
        daily_open=7060.0,
        config=cfg,
        profile=profile,
        decision_ts=t1500,
    )
    assert not ev.eligible
    assert ev.block_reason == "vix_future_observation"

    sim_in = SimulationInput(
        session_key="2026-12-11",
        profile=profile,
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=7060.0,
        chain_snapshots=(snap,),
        spot_series=(),
        vix_series=(),
    )
    res = run_independent_simulation(sim_in, cfg)
    assert res.traded is False


def test_future_option_leg_receipt_and_event_ts_rejected() -> None:
    """Option legs with receipt_ts or event_ts in the future must never fill."""
    cfg = load_config(CONFIG_PATH)
    t1500 = dt.datetime(2026, 12, 11, 15, 0, 2, tzinfo=dt.timezone.utc)
    future_ts = t1500 + dt.timedelta(minutes=5)
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        live_test_max_debit=4.00,
    )

    for kwargs in (
        {"leg_receipt_ts": future_ts},
        {"leg_event_ts": future_ts},
    ):
        snap = _build_put_snapshot(
            snap_ts=t1500,
            receipt_ts=t1500,
            vix_ts=t1500,
            **kwargs,
        )
        ev = evaluate_entry_snapshot(
            snapshot=snap,
            prev_close=7080.0,
            daily_open=7060.0,
            config=cfg,
            profile=profile,
            decision_ts=t1500,
        )
        assert not ev.eligible
        assert ev.block_reason == "future_leg_quotes"

        sim_in = SimulationInput(
            session_key="2026-12-11",
            profile=profile,
            config=cfg,
            daily_open=7060.0,
            prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
            vix_prev_close=25.0,
            official_close=7060.0,
            chain_snapshots=(snap,),
            spot_series=(),
            vix_series=(),
        )
        res = run_independent_simulation(sim_in, cfg)
        assert res.traded is False

    # Also verify build_fly_quote_snapshot marks future leg event_ts invalid.
    fly = _put_fly("2026-12-11")
    future_legs = (
        LegQuote(
            symbol=fly.lower_symbol,
            strike=fly.lower_strike,
            option_type="PUT",
            expiration=fly.expiration,
            bid=0.45,
            ask=0.55,
            mark=0.50,
            event_ts=future_ts,
            snapshot_ts=t1500,
            receipt_ts=t1500,
            source="test",
        ),
        LegQuote(
            symbol=fly.center_symbol,
            strike=fly.center_strike,
            option_type="PUT",
            expiration=fly.expiration,
            bid=1.35,
            ask=1.40,
            mark=1.375,
            event_ts=t1500,
            snapshot_ts=t1500,
            receipt_ts=t1500,
            source="test",
        ),
        LegQuote(
            symbol=fly.upper_symbol,
            strike=fly.upper_strike,
            option_type="PUT",
            expiration=fly.expiration,
            bid=4.95,
            ask=5.15,
            mark=5.05,
            event_ts=t1500,
            snapshot_ts=t1500,
            receipt_ts=t1500,
            source="test",
        ),
    )
    fq = build_fly_quote_snapshot(
        fly,
        future_legs,
        receipt_ts=t1500,
        snapshot_ts=t1500,
        event_ts=t1500,
        source="test",
        decision_ts=t1500,
    )
    assert fq.is_valid is False
    assert "future_observation" in fq.rejection_reasons


def test_stale_option_quotes_one_hour_old_rejected() -> None:
    """Option quotes 1 hour old (exceeding max_chain_snapshot_age_seconds) must be rejected."""
    cfg = load_config(CONFIG_PATH)
    t1500 = dt.datetime(2026, 12, 11, 15, 0, 2, tzinfo=dt.timezone.utc)
    one_hour_ago = t1500 - dt.timedelta(hours=1)
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        live_test_max_debit=4.00,
    )
    snap = _build_put_snapshot(
        snap_ts=t1500,
        receipt_ts=t1500,
        vix_ts=t1500,
        leg_event_ts=one_hour_ago,
        leg_receipt_ts=t1500,
    )
    ev = evaluate_entry_snapshot(
        snapshot=snap,
        prev_close=7080.0,
        daily_open=7060.0,
        config=cfg,
        profile=profile,
        decision_ts=t1500,
    )
    assert not ev.eligible
    assert ev.block_reason == "stale_leg_quotes"

    sim_in = SimulationInput(
        session_key="2026-12-11",
        profile=profile,
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=7060.0,
        chain_snapshots=(snap,),
        spot_series=(),
        vix_series=(),
    )
    res = run_independent_simulation(sim_in, cfg)
    assert res.traded is False


# ---------------------------------------------------------------------------
# Finding 02 — Session close enforcement in execution & monitoring
# ---------------------------------------------------------------------------


def test_exit_lifecycle_cannot_fill_after_market_close() -> None:
    """Exit order submitted 5s before 16:00 ET close must NOT fill on a 21:00:02Z quote."""
    fly = _put_fly("2026-12-11")
    close_utc = dt.datetime(2026, 12, 11, 16, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    signal_ts = close_utc - dt.timedelta(seconds=5)
    after_close_ts = close_utc + dt.timedelta(seconds=2)

    signal_q = _fly_obs(fly, ts=signal_ts, mark_lower=0.2, mark_center=0.5, mark_upper=3.0)
    # Deep executable quote arriving 2s after market close
    post_close_q = _fly_obs(fly, ts=after_close_ts, mark_lower=0.2, mark_center=0.1, mark_upper=8.0)

    profile = SessionProfile(
        session_key="2026-12-11",
        exit_pricing="mid_walk",
        order_timeout_seconds=300,
        retry_interval_seconds=20,
    )
    res = simulate_exit_lifecycle(
        fly=fly,
        signal_ts=signal_ts,
        signal_mark=2.20,
        signal_quote=signal_q,
        subsequent_quotes=[post_close_q],
        profile=profile,
        fill_policy="mid_cross_deterministic",
        allow_submit_quote_immediate_fill=False,
    )
    assert res.status != "filled"
    assert res.fill_ts is None
    assert all(step.working_until_ts <= close_utc for step in res.steps)


def test_monitoring_excludes_post_close_observations_and_does_not_backdate_settlement() -> None:
    """Post-close monitoring quotes must be excluded from peaks and EOD coverage detection."""
    cfg = load_config(CONFIG_PATH)
    fly = _put_fly("2026-12-11")
    profile = SessionProfile(session_key="2026-12-11")
    entry_ts = dt.datetime(2026, 12, 11, 15, 0, 14, tzinfo=dt.timezone.utc)
    close_utc = dt.datetime(2026, 12, 11, 16, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    after_close_ts = close_utc + dt.timedelta(seconds=2)

    # High-mark observation strictly after market close
    post_close_obs = _fly_obs(
        fly,
        ts=after_close_ts,
        mark_lower=0.10,
        mark_center=0.10,
        mark_upper=7.00,
    )
    res, _ = replay_position(
        fly=fly,
        entry_debit=2.80,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=[post_close_obs],
        config=cfg,
        profile=profile,
        official_close=7060.0,
    )
    assert res.evaluated_obs_count == 0
    assert res.peak_value == 2.80
    assert res.ever_in_profit is False
    assert res.status == "open"
    assert res.settlement_value is None
    assert "post_close_observations_excluded" in res.coverage_notes


# ---------------------------------------------------------------------------
# Finding 03 — Inadequate coverage vs confirmed non-fill cash/aggregation
# ---------------------------------------------------------------------------


def test_inadequate_coverage_is_unknown_not_zero_pnl_while_observed_no_cross_is_zero() -> None:
    """Missing intra-window quotes stay unknown/None; observed non-crossing stays unfilled/$0."""
    cfg = load_config(CONFIG_PATH)
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        live_test_max_debit=4.00,
    )
    t1500 = dt.datetime(2026, 12, 11, 15, 0, 2, tzinfo=dt.timezone.utc)
    t1500_08 = t1500 + dt.timedelta(seconds=8)
    s0 = _build_put_snapshot(snap_ts=t1500, receipt_ts=t1500)

    # Restrict simulation snapshots via direct simulation with single snapshot
    # (window runs 15:00..15:45 with step intervals of 15s, no intra-window quotes)
    sim_missing = SimulationInput(
        session_key="2026-12-11",
        profile=profile,
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=7060.0,
        chain_snapshots=(s0,),
        spot_series=(),
        vix_series=(),
    )
    res_missing = run_independent_simulation(
        sim_missing,
        cfg,
        ScenarioConfig(
            scenario_id="missing_cov",
            fill_policy="touch_only",
            allow_submit_quote_immediate_fill=False,
        ),
    )
    assert res_missing.traded is False
    assert res_missing.exit_reason == "unfilled_inadequate_coverage"
    assert res_missing.outcome_status == "unknown"
    assert res_missing.cash_ledger.net_pnl_usd is None
    assert res_missing.cash_ledger.gross_pnl_usd is None
    assert res_missing.cash_ledger.fees_usd is None
    assert res_missing.cash_ledger.fee_status == "unavailable"

    # Now provide an intra-window non-crossing quote (ask = 3.20 > 2.80 limit)
    s_nocross = _build_put_snapshot(
        snap_ts=t1500_08,
        receipt_ts=t1500_08,
        specs=[(7015.0, 30, 0.50, 0.60, 1.30, 1.35, 5.10, 5.30)],
    )
    sim_observed = SimulationInput(
        **{**sim_missing.__dict__, "chain_snapshots": (s0, s_nocross)},
    )
    res_observed = run_independent_simulation(
        sim_observed,
        cfg,
        ScenarioConfig(
            scenario_id="obs_no_cross",
            fill_policy="touch_only",
            allow_submit_quote_immediate_fill=False,
        ),
    )
    assert res_observed.traded is False
    assert res_observed.exit_reason == "unfilled_observed_no_cross"
    assert res_observed.outcome_status == "unfilled"
    assert res_observed.cash_ledger.net_pnl_usd == 0.0
    assert res_observed.cash_ledger.fee_status == "none"


def test_aggregate_sim_and_cohort_never_coalesce_unresolved_to_zero() -> None:
    """Aggregate and cohort totals must stay incomplete (None) rather than coercing None -> $0."""
    fly = _put_fly("2026-12-11")
    r_closed = SessionReplayResult(
        session_key="2026-12-10",
        mode="independent_simulation",
        scenario_id="s",
        category="independent_simulation",
        outcome_status="closed",
        traded=True,
        fly=fly,
        entry_ts=dt.datetime(2026, 12, 10, 15, 0, tzinfo=dt.timezone.utc),
        entry_price=2.80,
        exit_ts=dt.datetime(2026, 12, 10, 16, 0, tzinfo=dt.timezone.utc),
        exit_price=1.80,
        exit_reason="drawdown_morning",
        cash_ledger=CashLedger(
            gross_pnl_usd=-90.0,
            fees_usd=10.0,
            net_pnl_usd=-100.0,
            fee_status="estimated",
        ),
    )
    r_no_entry = SessionReplayResult(
        session_key="2026-12-16",
        mode="independent_simulation",
        scenario_id="s",
        category="independent_simulation",
        outcome_status="confirmed_no_entry",
        traded=False,
        fly=fly,
        entry_ts=None,
        entry_price=None,
        exit_ts=None,
        exit_price=None,
        exit_reason="blocked_debit_cap",
        cash_ledger=CashLedger(gross_pnl_usd=0.0, fees_usd=0.0, net_pnl_usd=0.0, fee_status="none"),
    )
    r_unknown = SessionReplayResult(
        session_key="2026-12-11",
        mode="independent_simulation",
        scenario_id="s",
        category="independent_simulation",
        outcome_status="unknown",
        traded=False,
        fly=fly,
        entry_ts=None,
        entry_price=None,
        exit_ts=None,
        exit_price=None,
        exit_reason="unfilled_inadequate_coverage",
        cash_ledger=CashLedger(
            gross_pnl_usd=None,
            fees_usd=None,
            net_pnl_usd=None,
            fee_status="unavailable",
        ),
    )

    agg = _aggregate_sim(
        {"2026-12-10": r_closed, "2026-12-16": r_no_entry, "2026-12-11": r_unknown}
    )
    assert agg["sessions"] == 3
    assert agg["traded_count"] == 1
    assert agg["resolved_count"] == 2
    assert agg["unresolved_count"] == 1
    assert agg["inadequate_coverage_count"] == 1
    assert agg["net_pnl_usd"] is None
    assert agg["resolved_net_pnl_usd"] == -100.0

    cohort = _cohort_record(
        "c",
        "d",
        "p",
        [
            {
                "session_key": "2026-12-10",
                "rec_net_usd": -50.0,
                "db_net_usd": -60.0,
                "e0_midpoint_net_usd": -60.0,
                "sim_mid_cross_net_usd": -100.0,
                "sim_touch_net_usd": -100.0,
            },
            {
                "session_key": "2026-12-11",
                "rec_net_usd": -120.0,
                "db_net_usd": -400.0,
                "e0_midpoint_net_usd": -400.0,
                "sim_mid_cross_net_usd": -150.0,
                "sim_touch_net_usd": None,
            },
        ],
    )
    assert cohort["sim_touch_net_total_usd"] is None
    assert cohort["sim_touch_unresolved_n"] == 1
    assert cohort["sim_touch_resolved_net_total_usd"] == -100.0


# ---------------------------------------------------------------------------
# Finding 04 — Order event chronology causality
# ---------------------------------------------------------------------------


def test_entry_order_events_are_strictly_causal_when_future_fill_quote_added() -> None:
    """Adding a fill quote at T+10s must not mutate events recorded at <= T."""
    cfg = load_config(CONFIG_PATH)
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        live_test_max_debit=4.00,
        entry_walk_interval_seconds=15,
        entry_walk_timeout_seconds=120,
    )
    t0 = dt.datetime(2026, 12, 11, 15, 0, 2, tzinfo=dt.timezone.utc)
    t_fill = t0 + dt.timedelta(seconds=10)
    s0 = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    s_fill = _build_put_snapshot(
        snap_ts=t_fill,
        receipt_ts=t_fill,
        specs=[(7015.0, 30, 0.45, 0.50, 1.40, 1.45, 4.90, 5.05)],  # ask=2.75 <= 2.80
    )

    sim_unfilled = SimulationInput(
        session_key="2026-12-11",
        profile=profile,
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=None,
        chain_snapshots=(s0,),
        spot_series=(),
        vix_series=(),
    )
    sim_filled = SimulationInput(
        **{**sim_unfilled.__dict__, "chain_snapshots": (s0, s_fill)},
    )
    scen = ScenarioConfig(
        scenario_id="chronology",
        fill_policy="touch_only",
        allow_submit_quote_immediate_fill=False,
    )
    res1 = run_independent_simulation(sim_unfilled, cfg, scen)
    res2 = run_independent_simulation(sim_filled, cfg, scen)

    early1 = [e.to_dict() for e in res1.events if e.decision_ts_utc <= t0]
    early2 = [e.to_dict() for e in res2.events if e.decision_ts_utc <= t0]
    assert early1 == early2
    assert any(e["category"] == "entry_step_submitted" for e in early1)

    unfilled_evs = [e for e in res1.events if e.category == "entry_step_unfilled"]
    assert unfilled_evs
    assert unfilled_evs[0].decision_ts_utc == t0 + dt.timedelta(seconds=15)

    filled_evs = [e for e in res2.events if e.category == "entry_filled"]
    assert len(filled_evs) == 1
    assert filled_evs[0].decision_ts_utc == t_fill


def test_exit_attempt_disposition_timestamp_is_causal() -> None:
    """Exit attempt disposition timestamp must equal fill_ts or step expiration, not signal_ts."""
    cfg = load_config(CONFIG_PATH)
    fly = _put_fly("2026-12-11")
    profile = SessionProfile(session_key="2026-12-11")
    entry_ts = dt.datetime(2026, 12, 11, 15, 0, 14, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 12, 11, 15, 1, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 11, 15, 2, 0, tzinfo=dt.timezone.utc)
    obs = [
        _fly_obs(fly, ts=t1, mark_lower=0.50, mark_center=1.00, mark_upper=4.80),  # 3.30 > 2.80
        _fly_obs(fly, ts=t2, mark_lower=0.30, mark_center=1.20, mark_upper=3.30),  # 1.20 exit sig
    ]

    def _exec_unfilled(
        cb_fly: FlySpec,
        signal_ts: dt.datetime,
        signal_mark: float,
        signal_quote: FlyQuoteSnapshot,
        subsequent_quotes: list[FlyQuoteSnapshot] | tuple[FlyQuoteSnapshot, ...],
        remaining_qty: int,
    ) -> OrderLifecycleResult:
        end_ts = signal_ts + dt.timedelta(seconds=60)
        return OrderLifecycleResult(
            side="EXIT",
            fly=cb_fly,
            status="unfilled_inadequate_coverage",
            requested_qty=remaining_qty,
            filled_qty=0,
            residual_qty=remaining_qty,
            fill_price=None,
            fill_ts=None,
            signal_mark=signal_mark,
            hypothetical=True,
            fill_certainty="no_fill",
            steps=(
                OrderStepRecord(
                    step=0,
                    side="EXIT",
                    rule="mid_walk",
                    submitted_ts=signal_ts,
                    working_until_ts=end_ts,
                    limit_price=1.20,
                    unconstrained_limit=1.20,
                    requested_qty=remaining_qty,
                    filled_qty=0,
                    residual_qty=remaining_qty,
                    status="INADEQUATE_COVERAGE",
                    coverage_status="inadequate_coverage",
                    intra_window_obs_count=0,
                ),
            ),
        )

    def _exec_filled(
        cb_fly: FlySpec,
        signal_ts: dt.datetime,
        signal_mark: float,
        signal_quote: FlyQuoteSnapshot,
        subsequent_quotes: list[FlyQuoteSnapshot] | tuple[FlyQuoteSnapshot, ...],
        remaining_qty: int,
    ) -> OrderLifecycleResult:
        fill_ts = signal_ts + dt.timedelta(seconds=10)
        return OrderLifecycleResult(
            side="EXIT",
            fly=cb_fly,
            status="filled",
            requested_qty=remaining_qty,
            filled_qty=remaining_qty,
            residual_qty=0,
            fill_price=1.20,
            fill_ts=fill_ts,
            signal_mark=signal_mark,
            hypothetical=True,
            fill_certainty="modeled_not_observed",
        )

    _, ev_unfilled = replay_position(
        fly=fly,
        entry_debit=2.80,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs,
        config=cfg,
        profile=profile,
        exit_executor=_exec_unfilled,
    )
    _, ev_filled = replay_position(
        fly=fly,
        entry_debit=2.80,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs,
        config=cfg,
        profile=profile,
        exit_executor=_exec_filled,
    )

    pre1 = [e for e in ev_unfilled if e["decision_ts_utc"] <= t2]
    pre2 = [e for e in ev_filled if e["decision_ts_utc"] <= t2]
    assert pre1 == pre2
    attempt1 = [e for e in ev_unfilled if e["category"] == "exit_attempt"][0]
    attempt2 = [e for e in ev_filled if e["category"] == "exit_attempt"][0]
    assert attempt1["decision_ts_utc"] == t2 + dt.timedelta(seconds=60)
    assert attempt2["decision_ts_utc"] == t2 + dt.timedelta(seconds=10)


# ---------------------------------------------------------------------------
# Finding 05 — Monitoring must exclude the observation at entry_fill_ts
# ---------------------------------------------------------------------------


def test_monitoring_excludes_entry_fill_observation_at_same_timestamp() -> None:
    """Observation at exact entry_fill_ts (mark > fill_price) must not arm profit trailing."""
    cfg = load_config(CONFIG_PATH)
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
        live_test_max_debit=4.00,
    )
    t1500 = dt.datetime(2026, 12, 11, 15, 0, 2, tzinfo=dt.timezone.utc)
    t1501 = dt.datetime(2026, 12, 11, 15, 1, 2, tzinfo=dt.timezone.utc)
    t1502 = dt.datetime(2026, 12, 11, 15, 2, 2, tzinfo=dt.timezone.utc)

    # At 15:00:02: bid+ask gives mid=2.65 (fills at 2.65) while composite mark=2.95 (> 2.65)
    # and within 30W max_cost_per_width (3.00), so s0 is eligible at 15:00:02Z and fills at 2.65.
    s0 = ChainSnapshot(
        session_key="2026-12-11",
        snapshot_ts=t1500,
        receipt_ts=t1500,
        event_ts=t1500,
        spot_price=7070.0,
        vix_price=24.34,
        vix_ts=t1500,
        quotes=tuple(
            LegQuote(
                symbol=_occ(dt.date(2026, 12, 11), "PUT", strike),
                strike=strike,
                option_type="PUT",
                expiration=dt.date(2026, 12, 11),
                bid=bid,
                ask=ask,
                mark=mark,
                open_interest=500,
                event_ts=t1500,
                snapshot_ts=t1500,
                receipt_ts=t1500,
                source="adversarial",
            )
            for strike, bid, ask, mark in (
                (6985.0, 0.45, 0.50, 0.52),
                (7015.0, 1.40, 1.45, 1.35),
                (7045.0, 5.00, 5.05, 5.13),
            )
        ),
        source="adversarial",
        timing_basis="explicit_test",
    )
    # Subsequent marks strictly below fill debit (<= 2.40) -> should never arm
    s1 = _build_put_snapshot(
        snap_ts=t1501,
        receipt_ts=t1501,
        specs=[(7015.0, 30, 0.35, 0.45, 1.35, 1.45, 4.75, 4.85)],  # mark = 2.40
    )
    s2 = _build_put_snapshot(
        snap_ts=t1502,
        receipt_ts=t1502,
        specs=[(7015.0, 30, 0.25, 0.35, 1.40, 1.50, 4.15, 4.25)],  # mark = 1.60
    )
    sim_in = SimulationInput(
        session_key="2026-12-11",
        profile=profile,
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=None,
        chain_snapshots=(s0, s1, s2),
        spot_series=(),
        vix_series=(),
    )
    res = run_independent_simulation(sim_in, cfg)
    assert res.traded is True
    assert res.entry_ts == t1500
    assert res.position_result is not None
    assert res.position_result.excluded_pre_entry_count >= 1
    assert res.position_result.ever_in_profit is False
    assert res.position_result.first_signal_ts is None
    assert res.position_result.peak_value == res.entry_price


# ---------------------------------------------------------------------------
# Phase 3 — Causal minute polling, duplicate invariance, invalid coverage, chronology
# ---------------------------------------------------------------------------


def _review_snap(
    base_ts: dt.datetime,
    offset_s: int,
    mark: float,
    *,
    specs: list[tuple[float, int, float, float, float, float, float, float]] | None = None,
) -> ChainSnapshot:
    at = base_ts + dt.timedelta(seconds=offset_s)
    use_specs = specs or [(7015.0, 30, 0.45, 0.55, 1.35, 1.40, mark + 2.20, mark + 2.30)]
    return _build_put_snapshot(
        session_key="2026-12-11",
        snap_ts=at,
        receipt_ts=at,
        specs=use_specs,
    )


def _review_sim(*series: ChainSnapshot, **kw: object) -> SessionReplayResult:
    cfg = load_config(CONFIG_PATH)
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
    )
    inputs = SimulationInput(
        session_key="2026-12-11",
        profile=profile,
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=7060.0,
        chain_snapshots=series,
        spot_series=(),
        vix_series=(),
    )
    return run_independent_simulation(
        inputs, cfg, ScenarioConfig(scenario_id="phase3_review", **kw)  # type: ignore[arg-type]
    )


def test_minute_poll_cannot_rewrite_a_previous_exit() -> None:
    """Adding a 15:33:37 quote under downsample_1m_le must not rewrite decisions <= 15:33:22."""
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    s = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    path = (s, _review_snap(t0, 58, 4.0), _review_snap(t0, 70, 1.35))
    a = _review_sim(*path, _review_snap(t0, 130, 3.0), monitor_cadence="downsample_1m_le")
    b = _review_sim(
        *path,
        _review_snap(t0, 95, 3.0),
        _review_snap(t0, 130, 3.0),
        monitor_cadence="downsample_1m_le",
    )
    cutoff = t0 + dt.timedelta(seconds=80)
    exits_a = [
        e.to_dict() for e in a.events if e.decision_ts_utc <= cutoff and e.stage == "exit"
    ]
    exits_b = [
        e.to_dict() for e in b.events if e.decision_ts_utc <= cutoff and e.stage == "exit"
    ]
    assert exits_a == exits_b == []


def test_minute_poll_regime_boundary_and_separate_execution_stream() -> None:
    """Poll clock governs 11:30 ET regime transition while execution uses un-downsampled stream."""
    cfg = load_config(CONFIG_PATH)
    t_entry = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    # 11:30 ET on 2026-12-11 is 16:30:00 UTC (morning 0.60 drawdown -> late_morning 0.90)
    t_1629_50 = dt.datetime.fromisoformat("2026-12-11T16:29:50+00:00")
    t_1630_10 = dt.datetime.fromisoformat("2026-12-11T16:30:10+00:00")
    t_1630_25 = dt.datetime.fromisoformat("2026-12-11T16:30:25+00:00")

    s0 = _build_put_snapshot(snap_ts=t_entry, receipt_ts=t_entry)
    # 15:33:00Z sets peak 4.0 (morning threshold 0.60 -> exit <= 1.60; late_morning 0.90 -> <= 0.40)
    s_peak = _review_snap(t_entry, 58, 4.0)
    # At 16:29:50 (10s before 11:30 ET), mark drops to 1.50 (triggers morning 0.625, NOT late 0.90)
    s_drop = _build_put_snapshot(
        snap_ts=t_1629_50,
        receipt_ts=t_1629_50,
        specs=[(7015.0, 30, 0.45, 0.55, 1.35, 1.40, 1.50 + 2.20, 1.50 + 2.30)],
    )
    # Sub-minute execution fill arrives 10s after 16:30:00 poll; 16:30:25 closes minute grid
    s_exec_fill = _build_put_snapshot(
        snap_ts=t_1630_10,
        receipt_ts=t_1630_10,
        specs=[(7015.0, 30, 0.45, 0.55, 1.35, 1.40, 1.50 + 2.20, 1.50 + 2.30)],
    )
    s_tail = _build_put_snapshot(
        snap_ts=t_1630_25,
        receipt_ts=t_1630_25,
        specs=[(7015.0, 30, 0.45, 0.55, 1.35, 1.40, 2.00 + 2.20, 2.00 + 2.30)],
    )
    sim_in = SimulationInput(
        session_key="2026-12-11",
        profile=SessionProfile(
            session_key="2026-12-11",
            entry_pricing="mid_walk",
            exit_pricing="mid_walk",
        ),
        config=cfg,
        daily_open=7060.0,
        prev_close_bars=((dt.date(2026, 12, 10), 7080.0),),
        vix_prev_close=25.0,
        official_close=None,
        chain_snapshots=(s0, s_peak, s_drop, s_exec_fill, s_tail),
        spot_series=(),
        vix_series=(),
    )
    res_1m = run_independent_simulation(
        sim_in,
        cfg,
        ScenarioConfig(
            scenario_id="regime_boundary_1m",
            monitor_cadence="downsample_1m_le",
        ),
    )
    # 16:29:50Z is sampled by the 16:30:00Z poll, where time_regime is late_morning (0.90),
    # so 62.5% drawdown does NOT fire (whereas at raw 16:29:50Z in morning regime it DOES fire).
    assert res_1m.outcome_status == "open"
    res_raw = run_independent_simulation(
        sim_in,
        cfg,
        ScenarioConfig(
            scenario_id="regime_boundary_raw",
            monitor_cadence="raw",
        ),
    )
    assert res_raw.outcome_status == "closed"
    assert res_raw.exit_reason == "drawdown_morning"
    assert res_raw.exit_ts == t_1629_50

    # When mark crosses threshold at 15:34:00Z poll, sub-minute 15:34:10Z fills exit causally
    s_1533_10 = _review_snap(t_entry, 70, 1.35)
    s_1534_12 = _review_snap(t_entry, 130, 1.35)
    res_sep_exec = _review_sim(
        s0,
        s_peak,
        s_1533_10,
        s_1534_12,
        monitor_cadence="downsample_1m_le",
        fill_policy="mid_cross_deterministic",
    )
    assert res_sep_exec.outcome_status == "closed"
    assert res_sep_exec.exit_ts == t_entry + dt.timedelta(seconds=130)


def test_duplicate_conflicts_must_not_fill_in_either_order() -> None:
    """Conflicting duplicate leg quotes on a working step fail identically regardless of order."""
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    s = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    cross = _review_snap(t0, 10, 2.4)
    high = _review_snap(t0, 10, 3.5).quotes[-1]
    attempts = [
        _review_sim(s, dataclasses.replace(cross, quotes=q), fill_policy="touch_only")
        for q in (cross.quotes + (high,), (high,) + cross.quotes)
    ]
    assert [r.traded for r in attempts] == [False, False]
    assert all(r.cash_ledger.net_pnl_usd is None for r in attempts)


def test_duplicate_order_invariance_across_selection_retry_monitor_and_exit() -> None:
    """Conflicting duplicate legs/quotes stay rejected & order-invariant across all stages."""
    cfg = load_config(CONFIG_PATH)
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        exit_pricing="mid_walk",
    )
    clean = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    conflict_upper = _review_snap(t0, 0, 3.5).quotes[-1]
    fly = _put_fly("2026-12-11")

    # (a) Selection & (b) Locked-fly retry invariance
    for q_order in (clean.quotes + (conflict_upper,), (conflict_upper,) + clean.quotes):
        dup_snap = dataclasses.replace(clean, quotes=q_order)
        ev_sel = evaluate_entry_snapshot(
            snapshot=dup_snap,
            prev_close=7080.0,
            daily_open=7060.0,
            config=cfg,
            profile=profile,
            decision_ts=t0,
        )
        assert not ev_sel.eligible
        assert ev_sel.block_reason == "duplicate_leg_quotes"

        ev_retry = evaluate_entry_snapshot(
            snapshot=dup_snap,
            prev_close=7080.0,
            daily_open=7060.0,
            config=cfg,
            profile=profile,
            step=1,
            locked_fly=fly,
            decision_ts=t0,
        )
        assert not ev_retry.eligible
        assert ev_retry.block_reason == "duplicate_leg_quotes"
        assert (
            reprice_locked_fly(
                fly,
                [q.to_option_quote("SPX") for q in q_order],
                dup_snap.spot_price,
            )
            is None
        )

    # (c) Monitoring & (d) Exit conflicting same-timestamp FlyQuoteSnapshots
    t1 = t0 + dt.timedelta(minutes=1)
    t2 = t0 + dt.timedelta(minutes=2)
    q_peak = _fly_obs(fly, ts=t1, mark_lower=0.50, mark_center=1.375, mark_upper=6.20)
    q_drop = _fly_obs(fly, ts=t1, mark_lower=0.50, mark_center=1.375, mark_upper=3.40)
    q_sig = _fly_obs(fly, ts=t2, mark_lower=0.30, mark_center=1.20, mark_upper=3.30)

    mon_res = [
        replay_position(
            fly=fly,
            entry_debit=2.80,
            entry_fill_ts=t0,
            filled_qty=1,
            observations=obs_pair,
            config=cfg,
            profile=profile,
        )[0]
        for obs_pair in ((q_peak, q_drop, q_sig), (q_drop, q_peak, q_sig))
    ]
    assert [r.rejected_obs_count for r in mon_res] == [1, 1]
    assert [r.ever_in_profit for r in mon_res] == [False, False]

    t_exit = t2 + dt.timedelta(seconds=10)
    exit_fill_q = _fly_obs(fly, ts=t_exit, mark_lower=0.30, mark_center=1.00, mark_upper=4.00)
    exit_miss_q = _fly_obs(fly, ts=t_exit, mark_lower=0.30, mark_center=1.50, mark_upper=3.30)
    exit_res = [
        simulate_exit_lifecycle(
            fly=fly,
            signal_ts=t2,
            signal_mark=1.20,
            signal_quote=q_sig,
            subsequent_quotes=sub_q,
            profile=profile,
            fill_policy="touch_only",
            allow_submit_quote_immediate_fill=False,
        )
        for sub_q in ((exit_fill_q, exit_miss_q), (exit_miss_q, exit_fill_q))
    ]
    assert [r.status for r in exit_res] == [
        "unfilled_inadequate_coverage",
        "unfilled_inadequate_coverage",
    ]


def test_only_invalid_working_quote_has_no_coverage() -> None:
    """An invalid working quote must not turn missing coverage into observed $0.00."""
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    later = t0 + dt.timedelta(minutes=5)
    s = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    bad = _review_snap(t0, 10, 2.0)
    bad = dataclasses.replace(
        bad, quotes=tuple(dataclasses.replace(q, receipt_ts=later) for q in bad.quotes)
    )
    r = _review_sim(s, bad, fill_policy="touch_only")
    assert not r.traded
    assert r.cash_ledger.net_pnl_usd is None


@pytest.mark.parametrize(
    "bad_kind",
    ["future_vix", "future_legs", "stale_legs"],
)
def test_invalid_only_entry_data_cannot_confirm_zero_cash(bad_kind: str) -> None:
    """Invalid-only entry windows map to invalid_market_data / unknown (never $0.00)."""
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    later = t0 + dt.timedelta(minutes=5)
    s = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    if bad_kind == "future_vix":
        bad = dataclasses.replace(s, vix_ts=later)
    elif bad_kind == "future_legs":
        bad = dataclasses.replace(
            s, quotes=tuple(dataclasses.replace(q, receipt_ts=later) for q in s.quotes)
        )
    else:
        bad = dataclasses.replace(
            s,
            quotes=tuple(
                dataclasses.replace(q, event_ts=t0 - dt.timedelta(hours=1)) for q in s.quotes
            ),
        )
    r = _review_sim(bad)
    assert not r.traded
    assert r.outcome_status == "unknown"
    assert r.exit_reason == "invalid_market_data"
    assert r.cash_ledger.net_pnl_usd is None
    assert r.cash_ledger.fee_status == "unavailable"


def test_partial_mixed_coverage_and_valid_zero_controls_with_reporting() -> None:
    """Mixed/partial windows stay unknown/None; genuine controls book $0; reports reflect None."""
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    t_next = t0 + dt.timedelta(seconds=20)
    later = t0 + dt.timedelta(minutes=5)
    s_valid = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    s_cap = _build_put_snapshot(
        snap_ts=t0,
        receipt_ts=t0,
        spot=7020.0,
        vix=26.09,
        specs=[(6935.0, 50, 0.25, 0.35, 1.50, 1.55, 7.45, 7.75)],
    )
    s_invalid = dataclasses.replace(
        _build_put_snapshot(snap_ts=t_next, receipt_ts=t_next),
        vix_ts=later,
    )

    # Mixed debit-cap + invalid snapshot -> unknown / None (cannot claim confirmed_no_entry)
    r_mixed = _review_sim(s_cap, s_invalid, fill_policy="touch_only")
    assert not r_mixed.traded
    assert r_mixed.outcome_status == "unknown"
    assert r_mixed.cash_ledger.net_pnl_usd is None

    # Genuine debit-cap control -> confirmed_no_entry / $0.00
    r_cap_only = _review_sim(s_cap)
    assert not r_cap_only.traded
    assert r_cap_only.outcome_status == "confirmed_no_entry"
    assert r_cap_only.cash_ledger.net_pnl_usd == 0.0

    # Partial step coverage (step 0 has non-crossing quote at +10s; step 1 has zero quotes)
    s_nocross = _build_put_snapshot(
        snap_ts=t0 + dt.timedelta(seconds=10),
        receipt_ts=t0 + dt.timedelta(seconds=10),
        specs=[(7015.0, 30, 0.50, 0.60, 1.30, 1.35, 5.10, 5.30)],
    )
    s_step1 = _build_put_snapshot(
        snap_ts=t0 + dt.timedelta(seconds=15),
        receipt_ts=t0 + dt.timedelta(seconds=15),
        specs=[(7015.0, 30, 0.50, 0.60, 1.30, 1.35, 5.10, 5.30)],
    )
    r_partial = _review_sim(
        s_valid,
        s_nocross,
        s_step1,
        fill_policy="touch_only",
        allow_submit_quote_immediate_fill=False,
    )
    assert r_partial.exit_reason == "unfilled_inadequate_coverage"
    assert r_partial.outcome_status == "unknown"
    assert r_partial.cash_ledger.net_pnl_usd is None

    # Genuine observed non-cross control (single step covered inside 15s window) -> unfilled / $0
    r_obs_ctrl = _review_sim(
        s_valid,
        s_nocross,
        fill_policy="touch_only",
        allow_submit_quote_immediate_fill=False,
    )
    assert r_obs_ctrl.exit_reason == "unfilled_observed_no_cross"
    assert r_obs_ctrl.outcome_status == "unfilled"
    assert r_obs_ctrl.cash_ledger.net_pnl_usd == 0.0

    # Aggregation & Markdown propagation keep invalid-only / partial evidence incomplete (None)
    agg = _aggregate_sim({"2026-12-11": r_mixed, "2026-12-16": r_cap_only})
    assert agg["unresolved_count"] == 1
    assert agg["invalid_data_count"] == 1
    assert agg["net_pnl_usd"] is None
    assert agg["resolved_net_pnl_usd"] == 0.0

    row_invalid = {
        "session_key": "2026-12-11",
        "rec_net_usd": -100.0,
        "db_net_usd": -120.0,
        "e0_midpoint_net_usd": -120.0,
        "sim_mid_cross_net_usd": None,
        "sim_touch_net_usd": None,
        "live_disposition": "automated_intraday_exit",
        "rec_traded": True,
        "rec_width": 30,
        "rec_direction": "PUT",
        "rec_strikes": "6985/7015/7045",
        "rec_exit_reason": "drawdown_morning",
        "db_traded": True,
        "db_width": 30,
        "db_direction": "PUT",
        "db_strikes": "6985/7015/7045",
        "db_exit_reason": "drawdown_morning",
        "sim_mid_cross_traded": False,
        "sim_mid_cross_outcome": r_mixed.outcome_status,
        "sim_mid_cross_exit_reason": r_mixed.exit_reason,
        "first_divergence_stage": "sim_no_fill",
    }
    cohort = _cohort_record("all_activated_sessions", "desc", "pred", [row_invalid])
    assert cohort["sim_mid_cross_net_total_usd"] is None
    assert cohort["sim_mid_cross_unresolved_n"] == 1
    report_md = _render_report(
        {
            "summary": {
                "schema_version": "fill_aware_v1",
                "audit_manifest": {"run_id": "test", "audit_artifacts_verified": 0},
                "disposition_counts": {
                    "activated_sessions": 1,
                    "actual_entries": 1,
                    "confirmed_no_entry": 0,
                    "bot_intraday_exits": 1,
                    "operator_manual_closes": 0,
                    "halted_cash_settled": 0,
                },
                "reconstruction_cash_totals": {
                    "gross_pnl_usd": -90.0,
                    "fees_usd": 10.0,
                    "net_pnl_usd": -100.0,
                },
                "cohorts": [
                    cohort,
                    {**cohort, "cohort": "common_db_and_live_automated_intraday_exits"},
                    {**cohort, "cohort": "common_db_and_live_automated_intraday_exits_same_fly"},
                ],
                "sim_ablations": {"sim_test": {"aggregate": agg}},
                "dec01_spot_check": {
                    "rec_raw": {
                        "computed_peak": 4.1,
                        "computed_signal_mark": 1.6,
                        "computed_signal_reason": "drawdown_morning",
                        "computed_signal_ts": "ts",
                    },
                    "rec_downsampled_1m_le": {"computed_peak": 4.1, "computed_signal_ts": "ts"},
                    "rec_db_1m": {"computed_signal_ts": "ts"},
                    "fill_basis": {},
                },
                "dec08_spot_check": {
                    "rec_raw": {
                        "computed_peak": 4.02,
                        "computed_signal_reason": "drawdown_morning",
                        "computed_signal_ts": "ts",
                    },
                    "rec_downsampled_1m_le": {
                        "ever_in_profit": False,
                        "computed_signal_reason": None,
                    },
                    "rec_db_1m": {"computed_peak": 3.65, "ever_in_profit": False},
                },
            },
            "session_rows": [row_invalid],
        },
        Path("/tmp"),
    )
    assert "incomplete ($0.00 on 1/12)" in report_md
    assert "unknown (`invalid_market_data`)" in report_md


def test_later_exit_cannot_change_entry_time_ledger() -> None:
    """Open end-of-evidence accounting/unresolved records sit at close cutoff, not entry time."""
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    s = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    start = (s, _review_snap(t0, 62, 4.0))
    r_open = _review_sim(*start)
    r_closed = _review_sim(*start, _review_snap(t0, 122, 1.35))
    pre_open = [e.to_dict() for e in r_open.events if e.decision_ts_utc <= t0]
    pre_closed = [e.to_dict() for e in r_closed.events if e.decision_ts_utc <= t0]
    assert pre_open == pre_closed


def test_accounting_follows_its_exit_fill() -> None:
    """At timestamp ties, accounting events must sort strictly after exit or settlement."""
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    s = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    r = _review_sim(s, _review_snap(t0, 62, 4.0), _review_snap(t0, 122, 1.35))
    assert r.outcome_status == "closed"
    stages = [e.stage for e in r.events if e.decision_ts_utc == r.exit_ts]
    assert stages[-1] == "accounting"


@pytest.mark.parametrize("defect", ["future", "stale", "crossed"])
def test_single_invalid_leg_prevents_confirmed_no_entry(defect: str) -> None:
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    snap = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    leg = snap.quotes[0]
    if defect == "future":
        leg = dataclasses.replace(leg, receipt_ts=t0 + dt.timedelta(seconds=5))
    elif defect == "stale":
        leg = dataclasses.replace(leg, event_ts=t0 - dt.timedelta(hours=1))
    else:
        leg = dataclasses.replace(leg, bid=leg.ask + 0.05)
    result = _review_sim(dataclasses.replace(snap, quotes=(leg, *snap.quotes[1:])))
    assert result.outcome_status == "unknown"
    assert result.cash_ledger.net_pnl_usd is None


@pytest.mark.parametrize("policy", ["wait_for_complete", "fixed_clock_causal"])
def test_conflicting_full_snapshots_do_not_depend_on_input_order(policy: str) -> None:
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    eligible = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    conflicting = _review_snap(t0, 0, 4.0)
    for pair in ((eligible, conflicting), (conflicting, eligible)):
        result = _review_sim(*pair, availability_policy=policy)
        assert not result.traded
        assert result.outcome_status == "unknown"
        assert result.cash_ledger.net_pnl_usd is None
    assert _review_sim(eligible, eligible, availability_policy=policy).traded


def test_leg_expires_between_receipt_and_minute_poll() -> None:
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    entry = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    peak = _review_snap(t0, 10, 4.0)
    tail = _review_snap(t0, 70, 1.35)
    max_age = load_config(CONFIG_PATH).entry.max_chain_snapshot_age_seconds
    old = dataclasses.replace(
        peak.quotes[0], event_ts=peak.receipt_ts - dt.timedelta(seconds=max_age - 20)
    )
    aged = dataclasses.replace(peak, quotes=(old, *peak.quotes[1:]))
    for stream, armed in ((peak, True), (aged, False)):
        result = _review_sim(entry, stream, tail, monitor_cadence="downsample_1m_le")
        assert result.position_result is not None
        assert result.position_result.ever_in_profit is armed


@pytest.mark.parametrize("defect", ["missing", "stale", "future", "crossed"])
def test_locked_retry_invalid_or_missing_leg_prevents_confirmed_zero(defect: str) -> None:
    t0 = dt.datetime.fromisoformat("2026-12-11T15:32:02+00:00")
    submit = _build_put_snapshot(snap_ts=t0, receipt_ts=t0)
    intra = _review_snap(t0, 5, 3.6)
    retry_ts = t0 + dt.timedelta(seconds=16)
    retry_base = _build_put_snapshot(snap_ts=retry_ts, receipt_ts=retry_ts)
    extra_leg = dataclasses.replace(retry_base.quotes[0], strike=6900.0, symbol="")
    target = retry_base.quotes[0]
    if defect == "missing":
        retry_quotes = (*retry_base.quotes[1:], extra_leg)
    elif defect == "stale":
        mutated = dataclasses.replace(target, event_ts=t0 - dt.timedelta(hours=1))
        retry_quotes = (mutated, *retry_base.quotes[1:], extra_leg)
    elif defect == "future":
        mutated = dataclasses.replace(target, receipt_ts=t0 + dt.timedelta(seconds=25))
        retry_quotes = (mutated, *retry_base.quotes[1:], extra_leg)
    else:
        mutated = dataclasses.replace(target, bid=target.ask + 0.05)
        retry_quotes = (mutated, *retry_base.quotes[1:], extra_leg)
    retry = dataclasses.replace(retry_base, quotes=retry_quotes)
    result = _review_sim(submit, intra, retry, fill_policy="touch_only")
    assert not result.traded
    assert result.outcome_status == "unknown"
    assert result.cash_ledger.net_pnl_usd is None
    assert result.cash_ledger.fee_status == "unavailable"
