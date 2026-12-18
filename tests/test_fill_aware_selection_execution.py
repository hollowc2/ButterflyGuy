"""Tests for causal fill-aware entry selection and execution simulation."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from butterfly_guy.core.config import AppConfig, load_config
from butterfly_guy.data.schemas import OptionQuote
from butterfly_guy.research.fill_aware.execution import (
    evaluate_step_fill,
    simulate_entry_lifecycle,
    simulate_exit_lifecycle,
)
from butterfly_guy.research.fill_aware.models import (
    ChainSnapshot,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    SessionProfile,
)
from butterfly_guy.research.fill_aware.selection import (
    evaluate_entry_snapshot,
    in_entry_window,
    reprice_locked_fly,
    rerank_shortlist,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "configs" / "config.yaml"
DEC1_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "execution" / "spx_live_20261201.json"


def _spx_config(*, paper_trading: bool = False) -> AppConfig:
    cfg = load_config(CONFIG_PATH)
    return cfg.model_copy(
        update={
            "execution": cfg.execution.model_copy(
                update={
                    "paper_trading": paper_trading,
                    "allow_live_trading": not paper_trading,
                    "record_live_execution": not paper_trading,
                    "live_test_date": dt.date(2026, 12, 1) if not paper_trading else None,
                    "live_test_max_debit": 4.0,
                }
            )
        }
    )


def _occ(exp: dt.date, direction: str, strike: float) -> str:
    cp = "C" if direction == "CALL" else "P"
    return f"SPXW  {exp:%y%m%d}{cp}{round(strike * 1000):08d}"


def _leg(
    *,
    exp: dt.date,
    direction: str,
    strike: float,
    bid: float,
    ask: float,
    mark: float | None = None,
    ts: dt.datetime | None = None,
    symbol: str | None = None,
) -> LegQuote:
    computed_mark = round((bid + ask) / 2.0, 4) if mark is None else mark
    return LegQuote(
        symbol=symbol if symbol is not None else _occ(exp, direction, strike),
        strike=strike,
        option_type=direction,  # type: ignore[arg-type]
        expiration=exp,
        bid=bid,
        ask=ask,
        mark=computed_mark,
        event_ts=ts,
        snapshot_ts=ts,
        receipt_ts=ts,
        source="test",
    )


def _fly_quote(
    fly: FlySpec,
    *,
    ts: dt.datetime,
    lower_bid: float,
    lower_ask: float,
    center_bid: float,
    center_ask: float,
    upper_bid: float,
    upper_ask: float,
    is_valid: bool = True,
) -> FlyQuoteSnapshot:
    return FlyQuoteSnapshot(
        fly=fly,
        lower=_leg(
            exp=fly.expiration,
            direction=fly.direction,
            strike=fly.lower_strike,
            bid=lower_bid,
            ask=lower_ask,
            ts=ts,
            symbol=fly.lower_symbol,
        ),
        center=_leg(
            exp=fly.expiration,
            direction=fly.direction,
            strike=fly.center_strike,
            bid=center_bid,
            ask=center_ask,
            ts=ts,
            symbol=fly.center_symbol,
        ),
        upper=_leg(
            exp=fly.expiration,
            direction=fly.direction,
            strike=fly.upper_strike,
            bid=upper_bid,
            ask=upper_ask,
            ts=ts,
            symbol=fly.upper_symbol,
        ),
        event_ts=ts,
        snapshot_ts=ts,
        receipt_ts=ts,
        source="test",
        is_valid=is_valid,
    )


def _build_chain_for_call_fly(
    *,
    session_key: str,
    snapshot_ts: dt.datetime,
    receipt_ts: dt.datetime,
    spot: float,
    vix: float,
    vix_ts: dt.datetime | None = None,
    flies: list[tuple[float, int, float, float, float, float, float, float]],
) -> ChainSnapshot:
    """Build a ChainSnapshot containing explicit legs for one or more CALL flies.

    Each tuple in *flies*:
    ``(center, width, lower_bid, lower_ask, center_bid, center_ask, upper_bid, upper_ask)``.
    """
    exp = dt.date.fromisoformat(session_key)
    quotes_by_strike: dict[float, LegQuote] = {}
    for center, width, lb, la, cb, ca, ub, ua in flies:
        lower = center - width
        upper = center + width
        quotes_by_strike[lower] = _leg(
            exp=exp, direction="CALL", strike=lower, bid=lb, ask=la, ts=snapshot_ts
        )
        quotes_by_strike[center] = _leg(
            exp=exp, direction="CALL", strike=center, bid=cb, ask=ca, ts=snapshot_ts
        )
        quotes_by_strike[upper] = _leg(
            exp=exp, direction="CALL", strike=upper, bid=ub, ask=ua, ts=snapshot_ts
        )
    return ChainSnapshot(
        session_key=session_key,
        snapshot_ts=snapshot_ts,
        receipt_ts=receipt_ts,
        event_ts=snapshot_ts,
        spot_price=spot,
        vix_price=vix,
        vix_ts=vix_ts if vix_ts is not None else snapshot_ts,
        quotes=tuple(quotes_by_strike[s] for s in sorted(quotes_by_strike)),
        source="test",
        timing_basis="receipt_ts",
    )


def test_dec1_shortlist_rerank_7465_vs_7470() -> None:
    fixture = json.loads(DEC1_FIXTURE.read_text())
    parity = fixture["trades"][0]["metadata"]["selection_parity"]
    meta = fixture["trades"][0]["metadata"]

    live_res = rerank_shortlist(
        parity["live_per_width"],
        spot=parity["live_spot"],
        vix=meta["vix"],
        direction="CALL",
        wing_width_for_anchor=40,
        sigma_fraction=0.75,
    )
    assert live_res["target_center"] == 7465.0
    assert live_res["selected_width"] == 40
    assert live_res["selected_center"] == 7465.0

    db_res = rerank_shortlist(
        parity["db_per_width"],
        spot=parity["db_spot"],
        vix=meta["vix"],
        direction="CALL",
        wing_width_for_anchor=40,
        sigma_fraction=0.75,
    )
    assert db_res["target_center"] == 7465.0
    assert db_res["selected_width"] == 40
    assert db_res["selected_center"] == 7470.0


def test_in_entry_window_boundaries() -> None:
    profile = SessionProfile(
        session_key="2026-12-01",
        entry_start_time="07:00",
        entry_end_time="07:45",
        entry_timezone="America/Los_Angeles",
    )
    # 07:00 PST == 15:00 UTC in December
    assert in_entry_window(dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.timezone.utc), profile)
    assert not in_entry_window(
        dt.datetime(2026, 12, 1, 14, 59, 59, tzinfo=dt.timezone.utc), profile
    )
    assert not in_entry_window(
        dt.datetime(2026, 12, 1, 15, 45, 0, tzinfo=dt.timezone.utc), profile
    )
    assert not in_entry_window(
        dt.datetime(2026, 12, 2, 15, 10, 0, tzinfo=dt.timezone.utc), profile
    )


def test_vix_availability_and_freshness_enforced() -> None:
    cfg = _spx_config()
    profile = SessionProfile(session_key="2026-12-01")
    ts = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.timezone.utc)
    snap_base = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=ts,
        receipt_ts=ts,
        spot=7392.18,
        vix=20.15,
        flies=[(7465.0, 40, 5.20, 5.60, 0.85, 1.00, 0.20, 0.40)],
    )

    missing_vix = ChainSnapshot(**{**snap_base.__dict__, "vix_price": None})
    eval_missing = evaluate_entry_snapshot(
        snapshot=missing_vix,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
    )
    assert not eval_missing.eligible
    assert eval_missing.block_reason == "vix_unavailable"

    stale_vix = ChainSnapshot(
        **{**snap_base.__dict__, "vix_ts": ts - dt.timedelta(seconds=301)}
    )
    eval_stale = evaluate_entry_snapshot(
        snapshot=stale_vix,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        max_vix_age_s=300.0,
    )
    assert not eval_stale.eligible
    assert eval_stale.block_reason == "vix_stale"


def test_mid_walk_permitted_when_mid_le_cap_lt_ask_and_blocked_when_limit_gt_cap() -> None:
    cfg = _spx_config()
    profile = SessionProfile(
        session_key="2026-12-01",
        entry_pricing="mid_walk",
        live_test_max_debit=4.00,
        price_ladder_steps=4,
    )
    ts = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.timezone.utc)
    # 40W fly at 7465: mark = 5.40 - 2*0.925 + 0.30 = 3.85 (RR = (40-3.85)/3.85 = 9.3896)
    # ask = 5.70 + 0.50 - 2*0.85 = 4.50 (> 4.00!)
    snap = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=ts,
        receipt_ts=ts,
        spot=7392.18,
        vix=20.15,
        flies=[(7465.0, 40, 5.10, 5.70, 0.85, 1.00, 0.10, 0.50)],
    )

    # Step 0: limit = 3.85 <= 4.00 even though ask = 4.50 > 4.00 -> ELIGIBLE
    ev0 = evaluate_entry_snapshot(
        snapshot=snap,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        step=0,
    )
    assert ev0.eligible
    assert ev0.block_reason is None
    assert ev0.limit_price == 3.85
    assert ev0.candidate is not None
    assert ev0.candidate.ask == 4.50

    # Step 1: unconstrained = 3.85 + (1/3)*(4.50 - 3.85) = 4.0667 -> capped at 4.00
    assert ev0.fly is not None
    ev1 = evaluate_entry_snapshot(
        snapshot=snap,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        step=1,
        locked_fly=ev0.fly,
    )
    assert ev1.eligible
    assert ev1.limit_price == 4.00

    # Now test a 50W fly (max_cost_per_width=5.00) where step 0 mid=3.85 <= 4.00,
    # and step 1 limit=4.05 > live_test_max_debit(4.00) -> BLOCKED on step 1, eligible on step 0!
    snap_50w = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=ts,
        receipt_ts=ts,
        spot=7392.18,
        vix=26.0,  # Goldilocks 2 bucket: [40, 45, 50]
        flies=[(7485.0, 50, 5.10, 5.70, 0.85, 1.00, 0.10, 0.50)],
    )
    ev50_0 = evaluate_entry_snapshot(
        snapshot=snap_50w,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        step=0,
    )
    assert ev50_0.eligible
    assert ev50_0.limit_price == 3.85
    assert ev50_0.fly is not None

    ev50_1 = evaluate_entry_snapshot(
        snapshot=snap_50w,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        step=1,
        locked_fly=ev50_0.fly,
    )
    assert not ev50_1.eligible
    assert ev50_1.block_reason == "entry_blocked_live_debit_cap"
    assert ev50_1.limit_price == 4.05

    # Without enforce_live_debit_cap, step 1 is permitted up to width cap (5.00)
    ev50_1_unblocked = evaluate_entry_snapshot(
        snapshot=snap_50w,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        step=1,
        locked_fly=ev50_0.fly,
        enforce_live_debit_cap=False,
    )
    assert ev50_1_unblocked.eligible
    assert ev50_1_unblocked.limit_price == 4.05


def test_tick_rounding_spx_debit_down_and_credit_up() -> None:
    cfg = _spx_config()
    profile = SessionProfile(
        session_key="2026-12-01",
        entry_pricing="ask",
        live_test_max_debit=4.00,
    )
    ts = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.timezone.utc)
    # 40W with ask = 3.83 (5.30+0.33-2*0.90 = 3.83) -> SPX debit rounds DOWN to 3.80
    snap = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=ts,
        receipt_ts=ts,
        spot=7392.18,
        vix=20.15,
        flies=[(7465.0, 40, 5.10, 5.30, 0.90, 0.96, 0.25, 0.33)],
    )
    ev = evaluate_entry_snapshot(
        snapshot=snap,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        step=0,
    )
    assert ev.eligible
    assert ev.unconstrained_limit == 3.83
    assert ev.limit_price == 3.80

    # Credit rounding in EXIT mid_cross_deterministic: composite_mid = 1.775 -> rounds UP to 1.80
    exp = dt.date(2026, 12, 1)
    fly = FlySpec(
        underlying="SPX",
        expiration=exp,
        direction="CALL",
        wing_width=40,
        lower_strike=7425.0,
        center_strike=7465.0,
        upper_strike=7505.0,
        lower_symbol=_occ(exp, "CALL", 7425.0),
        center_symbol=_occ(exp, "CALL", 7465.0),
        upper_symbol=_occ(exp, "CALL", 7505.0),
    )
    # composite_bid = 2.20 + 0.10 - 2*0.40 = 1.50
    # composite_ask = 2.40 + 0.35 - 2*0.35 = 2.05
    # composite_mid = 1.775 -> round_credit_limit(1.775, "SPX") = 1.80
    q = _fly_quote(
        fly,
        ts=ts,
        lower_bid=2.20,
        lower_ask=2.40,
        center_bid=0.35,
        center_ask=0.40,
        upper_bid=0.10,
        upper_ask=0.35,
    )
    res_spx = evaluate_step_fill(
        "EXIT",
        1.80,
        None,
        [q],
        fill_policy="mid_cross_deterministic",
        underlying="SPX",
    )
    assert res_spx["filled"] is True
    assert res_spx["fill_price"] == 1.80

    # On XSP ($0.01 tick), round_credit_limit(1.775, "XSP") == 1.78 < 1.80 -> no fill
    res_xsp = evaluate_step_fill(
        "EXIT",
        1.80,
        None,
        [q],
        fill_policy="mid_cross_deterministic",
        underlying="XSP",
    )
    assert res_xsp["filled"] is False


def test_locked_vs_reselected_retry_legs() -> None:
    cfg = _spx_config()
    exp = dt.date(2026, 12, 1)
    t0 = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.timezone.utc)
    t1 = t0 + dt.timedelta(seconds=20)

    # At t0, 7465 is best; at t1 spot jumps so 7485 would be selected if re-scanned.
    snap0 = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=t0,
        receipt_ts=t0,
        spot=7392.18,
        vix=20.15,
        flies=[
            (7465.0, 40, 5.10, 5.70, 0.85, 1.00, 0.10, 0.50),  # mark=3.85, ask=4.50
            (7485.0, 40, 4.90, 5.50, 0.80, 0.95, 0.10, 0.45),
        ],
    )
    snap1 = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=t1,
        receipt_ts=t1,
        spot=7415.0,
        vix=20.15,
        flies=[
            (7465.0, 40, 5.10, 5.70, 0.85, 1.00, 0.10, 0.50),
            (7485.0, 40, 5.10, 5.30, 0.85, 0.95, 0.25, 0.35),  # mark=3.70, ask=3.95
        ],
    )

    # mid_walk locks 7465 at step 0 and reprices 7465 at step 1 (even though spot moved to 7415)
    profile_walk = SessionProfile(
        session_key="2026-12-01",
        entry_pricing="mid_walk",
        entry_walk_interval_seconds=15,
        entry_walk_timeout_seconds=120,
        live_test_max_debit=4.00,
    )
    res_walk, _ = simulate_entry_lifecycle(
        snapshots=[snap0, snap1],
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile_walk,
        availability_policy="wait_for_complete",
        entry_policy_mode="mid_walk",
        enforce_live_debit_cap=True,
        fill_policy="touch_only",
        allow_submit_quote_immediate_fill=False,
    )
    assert res_walk.status == "unfilled_inadequate_coverage"
    assert len(res_walk.steps) == 2
    assert res_walk.fly is not None
    assert res_walk.fly.center_strike == 7465.0

    # ask mode re-selects on step 1 -> switches to 7485 and fills at 3.95 (or 4.00)!
    profile_ask = SessionProfile(
        session_key="2026-12-01",
        entry_pricing="ask",
        retry_interval_seconds=20,
        live_test_max_debit=4.00,
    )
    res_ask, _ = simulate_entry_lifecycle(
        snapshots=[snap0, snap1],
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile_ask,
        availability_policy="wait_for_complete",
        entry_policy_mode="ask",
        enforce_live_debit_cap=True,
        fill_policy="touch_only",
        allow_submit_quote_immediate_fill=True,
    )
    assert res_ask.status == "filled"
    assert res_ask.fly is not None
    assert res_ask.fly.center_strike == 7485.0

    # Direct reprice_locked_fly rejects symbol mismatch when match_symbols=True
    locked = FlySpec(
        underlying="SPX",
        expiration=exp,
        direction="CALL",
        wing_width=40,
        lower_strike=7425.0,
        center_strike=7465.0,
        upper_strike=7505.0,
        lower_symbol=_occ(exp, "CALL", 7425.0),
        center_symbol=_occ(exp, "CALL", 7465.0),
        upper_symbol=_occ(exp, "CALL", 7505.0),
    )
    bad_quotes = [
        OptionQuote(
            symbol="SPX   261201C07425000",  # AM root mismatch
            underlying="SPX",
            expiration=exp,
            strike=7425.0,
            option_type="CALL",
            bid=5.1,
            ask=5.3,
            mark=5.2,
        ),
        OptionQuote(
            symbol=_occ(exp, "CALL", 7465.0),
            underlying="SPX",
            expiration=exp,
            strike=7465.0,
            option_type="CALL",
            bid=0.85,
            ask=0.95,
            mark=0.9,
        ),
        OptionQuote(
            symbol=_occ(exp, "CALL", 7505.0),
            underlying="SPX",
            expiration=exp,
            strike=7505.0,
            option_type="CALL",
            bid=0.2,
            ask=0.3,
            mark=0.25,
        ),
    ]
    assert reprice_locked_fly(locked, bad_quotes, 7392.18, match_symbols=True) is None
    assert reprice_locked_fly(locked, bad_quotes, 7392.18, match_symbols=False) is not None


def test_dec11_style_blocked_then_eligible_filled_and_unfilled() -> None:
    cfg = _spx_config()
    profile = SessionProfile(
        session_key="2026-12-11",
        entry_pricing="mid_walk",
        entry_walk_interval_seconds=15,
        entry_walk_timeout_seconds=120,
        live_test_max_debit=4.00,
    )
    t_1500 = dt.datetime(2026, 12, 11, 15, 0, 0, tzinfo=dt.timezone.utc)
    t_1532 = dt.datetime(2026, 12, 11, 15, 32, 0, tzinfo=dt.timezone.utc)
    t_1532_10 = t_1532 + dt.timedelta(seconds=10)

    # 15:00: VIX 26 -> 50W fly with mark = 4.40 > 4.00 -> blocked
    snap_1500 = _build_chain_for_call_fly(
        session_key="2026-12-11",
        snapshot_ts=t_1500,
        receipt_ts=t_1500,
        spot=7300.0,
        vix=26.0,
        flies=[(7400.0, 50, 6.00, 6.40, 1.00, 1.20, 0.30, 0.50)],  # mark=4.40
    )
    # 15:32: VIX drops to 21 -> 30W fly with mark = 2.90 <= 4.00 -> eligible!
    snap_1532 = _build_chain_for_call_fly(
        session_key="2026-12-11",
        snapshot_ts=t_1532,
        receipt_ts=t_1532,
        spot=7300.0,
        vix=21.0,
        flies=[(7365.0, 30, 4.10, 4.40, 0.70, 0.80, 0.15, 0.25)],  # mark=2.90, ask=3.25
    )
    snap_1532_10_cross = _build_chain_for_call_fly(
        session_key="2026-12-11",
        snapshot_ts=t_1532_10,
        receipt_ts=t_1532_10,
        spot=7300.0,
        vix=21.0,
        flies=[(7365.0, 30, 4.00, 4.10, 0.75, 0.80, 0.15, 0.20)],  # ask = 2.80 <= 2.90
    )
    snap_1532_10_nocross = _build_chain_for_call_fly(
        session_key="2026-12-11",
        snapshot_ts=t_1532_10,
        receipt_ts=t_1532_10,
        spot=7300.0,
        vix=21.0,
        flies=[(7365.0, 30, 4.20, 4.50, 0.65, 0.75, 0.20, 0.30)],  # mid=3.15, ask=3.50 > 2.90
    )

    # Filled transition
    res_filled, events_filled = simulate_entry_lifecycle(
        snapshots=[snap_1500, snap_1532, snap_1532_10_cross],
        prev_close=7280.0,
        daily_open=7290.0,
        config=cfg,
        profile=profile,
        availability_policy="wait_for_complete",
        entry_policy_mode="mid_walk",
        enforce_live_debit_cap=True,
        fill_policy="touch_only",
        allow_submit_quote_immediate_fill=False,
    )
    assert res_filled.status == "filled"
    assert res_filled.fly is not None
    assert res_filled.fly.wing_width == 30
    assert res_filled.fill_ts == t_1532_10
    assert any(s.status == "BLOCKED" for s in res_filled.steps)
    assert any(e["category"] == "entry_blocked_live_debit_cap" for e in events_filled)

    # Unfilled transition (observed intra-window quote did not cross)
    res_unfilled, _ = simulate_entry_lifecycle(
        snapshots=[snap_1500, snap_1532, snap_1532_10_nocross],
        prev_close=7280.0,
        daily_open=7290.0,
        config=cfg,
        profile=profile,
        availability_policy="wait_for_complete",
        entry_policy_mode="mid_walk",
        enforce_live_debit_cap=True,
        fill_policy="mid_cross_deterministic",
        allow_submit_quote_immediate_fill=False,
    )
    assert res_unfilled.status == "unfilled_observed_no_cross"
    assert res_unfilled.filled_qty == 0
    assert res_unfilled.fly is not None
    assert res_unfilled.fly.wing_width == 30


def test_dec16_style_exhausted_debit_cap_block() -> None:
    cfg = _spx_config()
    profile = SessionProfile(
        session_key="2026-12-16",
        entry_pricing="ask",
        live_test_max_debit=4.00,
    )
    snaps = [
        _build_chain_for_call_fly(
            session_key="2026-12-16",
            snapshot_ts=dt.datetime(2026, 12, 16, 15, m, 0, tzinfo=dt.timezone.utc),
            receipt_ts=dt.datetime(2026, 12, 16, 15, m, 0, tzinfo=dt.timezone.utc),
            spot=7300.0,
            vix=26.0,
            flies=[(7400.0, 50, 6.00, 6.40, 1.00, 1.20, 0.30, 0.50)],  # mark=4.40, ask=4.90
        )
        for m in (0, 1, 2)
    ]

    res_all, events_all = simulate_entry_lifecycle(
        snapshots=snaps,
        prev_close=7280.0,
        daily_open=7290.0,
        config=cfg,
        profile=profile,
        availability_policy="wait_for_complete",
        entry_policy_mode="ask",
        enforce_live_debit_cap=True,
        fill_policy="mid_cross_deterministic",
    )
    assert res_all.status == "blocked_debit_cap"
    assert res_all.block_reason == "entry_blocked_live_debit_cap"
    assert res_all.filled_qty == 0
    assert len(res_all.steps) == 3
    assert all(s.status == "BLOCKED" for s in res_all.steps)
    assert len(events_all) == 3

    res_one, _ = simulate_entry_lifecycle(
        snapshots=snaps,
        prev_close=7280.0,
        daily_open=7290.0,
        config=cfg,
        profile=profile,
        availability_policy="wait_for_complete",
        entry_policy_mode="ask",
        enforce_live_debit_cap=True,
        fill_policy="mid_cross_deterministic",
        max_cycles_when_exhausted=1,
    )
    assert res_one.status == "blocked_debit_cap"
    assert len(res_one.steps) == 1


def test_inadequate_coverage_vs_observed_no_cross_and_negative_composite_bid_guard() -> None:
    exp = dt.date(2026, 12, 1)
    fly = FlySpec(
        underlying="SPX",
        expiration=exp,
        direction="CALL",
        wing_width=40,
        lower_strike=7425.0,
        center_strike=7465.0,
        upper_strike=7505.0,
        lower_symbol=_occ(exp, "CALL", 7425.0),
        center_symbol=_occ(exp, "CALL", 7465.0),
        upper_symbol=_occ(exp, "CALL", 7505.0),
    )
    signal_ts = dt.datetime(2026, 12, 1, 15, 9, 24, tzinfo=dt.timezone.utc)
    profile = SessionProfile(
        session_key="2026-12-01",
        exit_pricing="bid_ladder",
        price_ladder_step=0.10,
        price_ladder_steps=4,
        retry_interval_seconds=20,
        order_timeout_seconds=60,
    )
    sig_q = _fly_quote(
        fly,
        ts=signal_ts,
        lower_bid=2.20,
        lower_ask=2.25,
        center_bid=0.35,
        center_ask=0.40,
        upper_bid=0.10,
        upper_ask=0.15,
    )

    # 1. No subsequent quotes -> unfilled_inadequate_coverage with residual_qty == 1
    res_inadequate = simulate_exit_lifecycle(
        fly=fly,
        signal_ts=signal_ts,
        signal_mark=1.60,
        signal_quote=sig_q,
        subsequent_quotes=[],
        profile=profile,
        fill_policy="mid_cross_deterministic",
        allow_submit_quote_immediate_fill=False,
    )
    assert res_inadequate.status == "unfilled_inadequate_coverage"
    assert res_inadequate.filled_qty == 0
    assert res_inadequate.residual_qty == 1
    assert res_inadequate.steps[0].coverage_status == "submit_quote_only"
    assert res_inadequate.steps[1].coverage_status == "inadequate_coverage"

    # 2. Subsequent non-crossing quotes -> unfilled_observed_no_cross with residual_qty == 1
    sub_noncross = _fly_quote(
        fly,
        ts=signal_ts + dt.timedelta(seconds=5),
        lower_bid=1.80,
        lower_ask=1.90,
        center_bid=0.40,
        center_ask=0.50,
        upper_bid=0.10,
        upper_ask=0.15,  # bid=0.90, ask=1.25, mid=1.075 < step0 limit 1.80
    )
    res_nocross = simulate_exit_lifecycle(
        fly=fly,
        signal_ts=signal_ts,
        signal_mark=1.60,
        signal_quote=sig_q,
        subsequent_quotes=[sub_noncross],
        profile=profile,
        fill_policy="mid_cross_deterministic",
        allow_submit_quote_immediate_fill=False,
    )
    assert res_nocross.status == "unfilled_observed_no_cross"
    assert res_nocross.filled_qty == 0
    assert res_nocross.residual_qty == 1
    assert res_nocross.steps[0].coverage_status == "sufficient"

    # 3. Negative composite bid NEVER fills on EXIT (touch_only or mid_cross_deterministic)
    # composite_bid = 1.00 + 0.10 - 2*0.65 = -0.20 < 0
    # composite_ask = 1.50 + 0.60 - 2*0.15 = 1.80 -> composite_mid = 0.80 >= 0.05!
    neg_bid_q = _fly_quote(
        fly,
        ts=signal_ts + dt.timedelta(seconds=5),
        lower_bid=1.00,
        lower_ask=1.50,
        center_bid=0.15,
        center_ask=0.65,
        upper_bid=0.10,
        upper_ask=0.60,
    )
    assert neg_bid_q.composite_bid < 0
    assert neg_bid_q.composite_mid == 0.80

    step_touch = evaluate_step_fill(
        "EXIT",
        0.05,
        None,
        [neg_bid_q],
        fill_policy="touch_only",
        underlying="SPX",
    )
    assert step_touch["filled"] is False
    assert step_touch["negative_composite_bid_observed"] is True

    step_mid = evaluate_step_fill(
        "EXIT",
        0.10,
        None,
        [neg_bid_q],
        fill_policy="mid_cross_deterministic",
        underlying="SPX",
    )
    assert step_mid["filled"] is False
    assert step_mid["negative_composite_bid_observed"] is True

    res_neg_exit = simulate_exit_lifecycle(
        fly=fly,
        signal_ts=signal_ts,
        signal_mark=0.10,
        signal_quote=None,
        subsequent_quotes=[neg_bid_q],
        profile=SessionProfile(
            session_key="2026-12-01",
            exit_pricing="mid_walk",
            price_ladder_step=0.10,
            price_ladder_steps=4,
            retry_interval_seconds=20,
            order_timeout_seconds=40,
        ),
        fill_policy="mid_cross_deterministic",
        allow_submit_quote_immediate_fill=False,
    )
    assert res_neg_exit.status == "unfilled_observed_no_cross"
    assert res_neg_exit.filled_qty == 0
    assert res_neg_exit.residual_qty == 1
    assert res_neg_exit.steps[0].negative_composite_bid_observed is True


def test_fixed_clock_causal_falls_back_to_prior_completed_snapshot() -> None:
    """Finding 09: at 10:00:00.01 clock, 10:00 pass completing at 10:00:02 is not causal."""
    cfg = _spx_config()
    profile = SessionProfile(
        session_key="2026-12-01",
        entry_pricing="ask",
        live_test_max_debit=4.00,
    )
    snap_0959_ts = dt.datetime(2026, 12, 1, 14, 59, 0, 10_000, tzinfo=dt.timezone.utc)
    snap_0959_rec = dt.datetime(2026, 12, 1, 14, 59, 2, tzinfo=dt.timezone.utc)
    snap_1000_ts = dt.datetime(2026, 12, 1, 15, 0, 0, 10_000, tzinfo=dt.timezone.utc)
    snap_1000_rec = dt.datetime(2026, 12, 1, 15, 0, 2, tzinfo=dt.timezone.utc)

    # 09:59 selects center 7460 (ask=3.60); 10:00 selects 7470 (ask=3.70) and quotes 7460 too
    s0 = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=snap_0959_ts,
        receipt_ts=snap_0959_rec,
        spot=7388.0,
        vix=20.15,
        flies=[(7460.0, 40, 4.90, 5.05, 0.90, 0.95, 0.25, 0.35)],
    )
    s1 = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=snap_1000_ts,
        receipt_ts=snap_1000_rec,
        spot=7396.0,
        vix=20.15,
        flies=[
            (7460.0, 40, 4.90, 5.05, 0.90, 0.95, 0.25, 0.35),
            (7470.0, 40, 5.00, 5.15, 0.90, 0.95, 0.25, 0.35),
        ],
    )

    res_wait, _ = simulate_entry_lifecycle(
        snapshots=[s0, s1],
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        availability_policy="wait_for_complete",
        entry_policy_mode="ask",
        enforce_live_debit_cap=True,
        fill_policy="touch_only",
    )
    assert res_wait.status == "filled"
    assert res_wait.fly is not None
    assert res_wait.fly.center_strike == 7470.0
    assert res_wait.fill_ts == snap_1000_rec

    res_fixed, _ = simulate_entry_lifecycle(
        snapshots=[s0, s1],
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        availability_policy="fixed_clock_causal",
        entry_policy_mode="ask",
        enforce_live_debit_cap=True,
        fill_policy="touch_only",
    )
    assert res_fixed.status == "filled"
    assert res_fixed.fly is not None
    assert res_fixed.fly.center_strike == 7460.0
    # s0 is 58s old at 10:00:00.01 (> 10s max quote age), so fill occurs causally when s1 arrives
    assert res_fixed.fill_ts == snap_1000_rec
    assert res_fixed.steps[0].submitted_ts == snap_1000_ts


def test_fixed_clock_causal_stale_vix_and_stale_quote_blocks_immediate_fill() -> None:
    cfg = _spx_config()
    profile = SessionProfile(
        session_key="2026-12-01",
        entry_pricing="ask",
        live_test_max_debit=4.00,
        live_test_quote_max_age_seconds=10,
    )
    snap_ts = dt.datetime(2026, 12, 1, 14, 59, 0, tzinfo=dt.timezone.utc)
    snap_rec = dt.datetime(2026, 12, 1, 14, 59, 2, tzinfo=dt.timezone.utc)
    dec_ts = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.timezone.utc)
    late_rec = dt.datetime(2026, 12, 1, 15, 1, 0, tzinfo=dt.timezone.utc)
    s0 = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=snap_ts,
        receipt_ts=snap_rec,
        spot=7388.0,
        vix=20.15,
        flies=[(7460.0, 40, 4.90, 5.05, 0.90, 0.95, 0.25, 0.35)],
    )
    # 10:00 clock triggers evaluation of 58s-old s0; s1 arrives at 15:01 (after timeout)
    s1_late = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=dec_ts,
        receipt_ts=late_rec,
        spot=7396.0,
        vix=20.15,
        flies=[(7470.0, 40, 5.00, 5.15, 0.90, 0.95, 0.25, 0.35)],
    )
    res_no_followup, _ = simulate_entry_lifecycle(
        snapshots=[s0, s1_late],
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        availability_policy="fixed_clock_causal",
        entry_policy_mode="ask",
        enforce_live_debit_cap=True,
        fill_policy="touch_only",
    )
    assert res_no_followup.status == "unfilled_inadequate_coverage"

    # At decision_ts 301s after vix_ts (with fresh chain quotes), VIX is rejected as stale
    s_fresh_old_vix = _build_chain_for_call_fly(
        session_key="2026-12-01",
        snapshot_ts=dec_ts,
        receipt_ts=dec_ts,
        spot=7388.0,
        vix=20.15,
        flies=[(7460.0, 40, 4.90, 5.05, 0.90, 0.95, 0.25, 0.35)],
        vix_ts=dec_ts - dt.timedelta(seconds=301),
    )
    ev_stale = evaluate_entry_snapshot(
        snapshot=s_fresh_old_vix,
        prev_close=7344.73,
        daily_open=7350.0,
        config=cfg,
        profile=profile,
        decision_ts=dec_ts,
    )
    assert not ev_stale.eligible
    assert ev_stale.block_reason == "vix_stale"
