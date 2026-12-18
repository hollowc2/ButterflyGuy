"""Tests for fill-aware position monitoring, settlement, and cash accounting."""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.research.fill_aware.accounting import (
    book_simulated_cash,
    reconcile_posted_cash,
)
from butterfly_guy.research.fill_aware.models import (
    CashLedger,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    OrderLifecycleResult,
    OrderStepRecord,
    SessionProfile,
)
from butterfly_guy.research.fill_aware.position import replay_position

ROOT = Path(__file__).resolve().parents[1]


def _load_app_config() -> AppConfig:
    raw = yaml.safe_load((ROOT / "configs" / "config.yaml").read_text())
    return AppConfig.model_validate(raw)


def _dec1_evidence() -> dict[str, Any]:
    path = ROOT / "tests" / "fixtures" / "execution" / "spx_live_20261201.json"
    return json.loads(path.read_text())


def _dec1_paths() -> dict[str, Any]:
    return json.loads(
        (ROOT / "tests" / "fixtures" / "execution" / "spx_live_20261201_paths.json").read_text()
    )


def _dec1_fly() -> FlySpec:
    return FlySpec(
        underlying="SPX",
        expiration=dt.date(2026, 12, 1),
        direction="CALL",
        wing_width=40,
        lower_strike=7425.0,
        center_strike=7465.0,
        upper_strike=7505.0,
        lower_symbol="SPXW  261201C07425000",
        center_symbol="SPXW  261201C07465000",
        upper_symbol="SPXW  261201C07505000",
        quantity=1,
    )


def _make_fly_obs(
    fly: FlySpec,
    receipt_ts: dt.datetime,
    lower_mark: float,
    center_mark: float,
    upper_mark: float,
    *,
    bid_pad: float = 0.05,
    ask_pad: float = 0.05,
    has_bid_ask: bool = True,
    is_valid: bool = True,
    source: str = "test_stream",
) -> FlyQuoteSnapshot:
    def _leg(sym: str, strike: float, mark: float) -> LegQuote:
        bid = max(0.0, round(mark - bid_pad, 4)) if has_bid_ask else 0.0
        ask = round(mark + ask_pad, 4) if has_bid_ask else 0.0
        return LegQuote(
            symbol=sym,
            strike=strike,
            option_type=fly.direction,
            expiration=fly.expiration,
            bid=bid,
            ask=ask,
            mark=mark,
            event_ts=receipt_ts,
            snapshot_ts=receipt_ts,
            receipt_ts=receipt_ts,
            source=source,
        )

    return FlyQuoteSnapshot(
        fly=fly,
        lower=_leg(fly.lower_symbol, fly.lower_strike, lower_mark),
        center=_leg(fly.center_symbol, fly.center_strike, center_mark),
        upper=_leg(fly.upper_symbol, fly.upper_strike, upper_mark),
        event_ts=receipt_ts,
        snapshot_ts=receipt_ts,
        receipt_ts=receipt_ts,
        source=source,
        is_valid=is_valid,
        has_bid_ask=has_bid_ask,
    )


def _make_opening_txn(
    *,
    time_iso: str,
    symbol: str,
    amount: float,
    price: float,
    commission: float,
    index_fee: float,
    reg_fee: float,
    activity_id: str | None = None,
    effect: str = "OPENING",
) -> dict[str, Any]:
    leg_cost = round(-amount * price * 100.0, 2)
    total_fee = round(commission + index_fee + reg_fee, 2)
    txn: dict[str, Any] = {
        "time": time_iso,
        "type": "TRADE",
        "status": "VALID",
        "netAmount": round(leg_cost - total_fee, 2),
        "transferItems": [
            {
                "amount": commission,
                "cost": -commission,
                "feeType": "COMMISSION",
                "instrument": {"assetType": "CURRENCY", "symbol": "CURRENCY_USD"},
            },
            {
                "amount": reg_fee,
                "cost": -reg_fee,
                "feeType": "OPT_REG_FEE",
                "instrument": {"assetType": "CURRENCY", "symbol": "CURRENCY_USD"},
            },
            {
                "amount": index_fee,
                "cost": -index_fee,
                "feeType": "INDEX_OPTION_FEE",
                "instrument": {"assetType": "CURRENCY", "symbol": "CURRENCY_USD"},
            },
            {
                "amount": amount,
                "cost": leg_cost,
                "price": price,
                "positionEffect": effect,
                "instrument": {"assetType": "OPTION", "symbol": symbol},
            },
        ],
    }
    if activity_id is not None:
        txn["activityId"] = activity_id
    return txn


def test_dec1_calibration_monitoring_minute_miss_and_posted_cash() -> None:
    cfg = _load_app_config()
    evidence = _dec1_evidence()
    paths = _dec1_paths()
    fly = _dec1_fly()
    trade = evidence["trades"][0]
    entry_ts = dt.datetime.fromisoformat(trade["entry_time"])
    profile = SessionProfile(session_key="2026-12-01")

    monitoring_obs = [
        _make_fly_obs(
            fly,
            dt.datetime.fromisoformat(ts),
            lower_m,
            center_m,
            upper_m,
            has_bid_ask=False,
            source="monitoring_stream",
        )
        for ts, lower_m, center_m, upper_m in paths["monitoring"]
    ]
    res_mon, events_mon = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=monitoring_obs,
        config=cfg,
        profile=profile,
        arming_policy="live_ge_breakeven",
        stop_at_first_signal=True,
    )
    assert res_mon.status == "closed"
    assert res_mon.peak_value == 4.10
    assert res_mon.first_signal_reason == "drawdown_morning"
    assert res_mon.first_signal_mark == 1.60
    assert res_mon.first_signal_ts == dt.datetime(
        2026, 12, 1, 15, 9, 24, 763410, tzinfo=dt.timezone.utc
    )
    assert res_mon.hypothetical_exit is False
    assert res_mon.exit_fill_price is None
    assert res_mon.ever_in_profit is True
    assert any(e["category"] == "exit_signal" for e in events_mon)

    minute_obs = [
        _make_fly_obs(
            fly,
            dt.datetime.fromisoformat(ts),
            lower_m,
            center_m,
            upper_m,
            has_bid_ask=False,
            source="minute_db",
        )
        for ts, lower_m, center_m, upper_m in paths["minute"]
    ]
    res_min, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=minute_obs,
        config=cfg,
        profile=profile,
        official_close=7400.0,
    )
    assert res_min.excluded_pre_entry_count == 1
    assert res_min.evaluated_obs_count == 9
    assert res_min.first_signal_ts is None
    assert res_min.status == "open"
    assert res_min.exit_reason is None
    assert res_min.settlement_value is None

    ledger, diag = reconcile_posted_cash(
        fly=fly,
        trade_row=trade,
        transactions=evidence["transactions"],
        daily_risk_state={"realized_pnl": -205.0},
    )
    assert ledger.gross_pnl_usd == -205.00
    assert ledger.fees_usd == 9.22
    assert ledger.net_pnl_usd == -214.22
    assert ledger.fee_status == "confirmed"
    assert ledger.opening_cash_usd == -385.00
    assert ledger.closing_cash_usd == 180.00
    assert ledger.residual_usd == 0.0
    assert ledger.commission_usd == 5.20
    assert ledger.index_option_fee_usd == 3.94
    assert ledger.opt_reg_fee_usd == 0.08
    assert diag["db_pnl_usd"] == -205.00
    assert diag["daily_risk_state_pnl_usd"] == -205.00
    assert diag["unbooked_fee_gap_usd"] == 9.22


def test_finding13_arming_policies_and_restart_persistence() -> None:
    cfg = _load_app_config()
    fly = _dec1_fly()
    profile = SessionProfile(session_key="2026-12-01")
    entry_ts = dt.datetime(2026, 12, 1, 15, 0, 14, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 12, 1, 15, 1, 0, tzinfo=dt.timezone.utc)
    restart_ts = dt.datetime(2026, 12, 1, 15, 2, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 1, 15, 3, 0, tzinfo=dt.timezone.utc)

    # Mark == entry_debit (3.85 = 5.00 - 2*0.70 + 0.25) then drops to 1.40 (63.6% drawdown).
    obs_breakeven = [
        _make_fly_obs(fly, t1, 5.00, 0.70, 0.25),
        _make_fly_obs(fly, t2, 2.00, 0.40, 0.20),
    ]

    res_live, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs_breakeven,
        config=cfg,
        profile=profile,
        arming_policy="live_ge_breakeven",
    )
    assert res_live.ever_in_profit is True
    assert res_live.first_signal_reason == "drawdown_morning"
    assert res_live.status == "closed"

    res_strict, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs_breakeven,
        config=cfg,
        profile=profile,
        arming_policy="strict_gt_entry",
    )
    assert res_strict.ever_in_profit is False
    assert res_strict.first_signal_ts is None
    assert res_strict.status == "open"

    res_restart_be, events_restart_be = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs_breakeven,
        config=cfg,
        profile=profile,
        arming_policy="live_restart_persisted_gt_entry",
        restart_ts=restart_ts,
    )
    assert res_restart_be.ever_in_profit is False
    assert res_restart_be.first_signal_ts is None
    assert res_restart_be.status == "open"
    assert any(
        e["category"] == "restart_reset" and e["details"]["restored_ever_in_profit"] is False
        for e in events_restart_be
    )

    # When peak strictly exceeds entry_debit before restart (3.95 > 3.85), restart preserves arming.
    obs_above = [
        _make_fly_obs(fly, t1, 5.10, 0.70, 0.25),
        _make_fly_obs(fly, t2, 2.00, 0.40, 0.20),
    ]
    res_restart_gt, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs_above,
        config=cfg,
        profile=profile,
        arming_policy="live_restart_persisted_gt_entry",
        restart_ts=restart_ts,
    )
    assert res_restart_gt.ever_in_profit is True
    assert res_restart_gt.peak_value == 3.95
    assert res_restart_gt.first_signal_reason == "drawdown_morning"


def test_finding11_monitor_start_delay_and_contract_validation() -> None:
    cfg = _load_app_config()
    fly = _dec1_fly()
    other_fly = FlySpec(
        underlying="SPX",
        expiration=dt.date(2026, 12, 1),
        direction="CALL",
        wing_width=40,
        lower_strike=7430.0,
        center_strike=7470.0,
        upper_strike=7510.0,
    )
    profile = SessionProfile(session_key="2026-12-01")
    entry_ts = dt.datetime(2026, 12, 1, 15, 0, 14, tzinfo=dt.timezone.utc)

    obs = [
        # Pre-entry
        _make_fly_obs(fly, entry_ts - dt.timedelta(seconds=5), 6.00, 0.50, 0.20),
        # Inside 10s delay window: high peak spike that must be excluded
        _make_fly_obs(fly, entry_ts + dt.timedelta(seconds=4), 6.50, 0.50, 0.20),
        # Wrong contract after delay window
        _make_fly_obs(other_fly, entry_ts + dt.timedelta(seconds=12), 5.00, 0.70, 0.25),
        # Invalid observation flag
        _make_fly_obs(fly, entry_ts + dt.timedelta(seconds=15), 5.00, 0.70, 0.25, is_valid=False),
        # Valid observation after delay window: mark = 3.50 (below entry 3.85)
        _make_fly_obs(fly, entry_ts + dt.timedelta(seconds=20), 4.65, 0.70, 0.25),
    ]

    res, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs,
        config=cfg,
        profile=profile,
        monitor_start_delay_s=10.0,
    )
    assert res.excluded_pre_entry_count == 1
    assert res.excluded_delay_count == 1
    assert res.rejected_obs_count == 2
    assert res.evaluated_obs_count == 1
    assert res.peak_value == 3.85
    assert res.ever_in_profit is False
    assert res.status == "open"


def test_mode2_unfilled_exit_keeps_residual_exposed_until_next_signal() -> None:
    cfg = _load_app_config()
    fly = _dec1_fly()
    profile = SessionProfile(session_key="2026-12-01")
    entry_ts = dt.datetime(2026, 12, 1, 15, 0, 14, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 12, 1, 15, 1, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 1, 15, 2, 0, tzinfo=dt.timezone.utc)
    t_during_walk = dt.datetime(2026, 12, 1, 15, 2, 30, tzinfo=dt.timezone.utc)
    t3 = dt.datetime(2026, 12, 1, 15, 3, 30, tzinfo=dt.timezone.utc)

    calls: list[dt.datetime] = []

    def _exit_cb(
        cb_fly: FlySpec,
        signal_ts: dt.datetime,
        signal_mark: float,
        signal_quote: FlyQuoteSnapshot,
        subsequent_quotes: list[FlyQuoteSnapshot] | tuple[FlyQuoteSnapshot, ...],
        remaining_qty: int,
    ) -> OrderLifecycleResult:
        calls.append(signal_ts)
        if len(calls) == 1:
            step = OrderStepRecord(
                step=0,
                side="EXIT",
                rule="bid_ladder",
                submitted_ts=signal_ts,
                working_until_ts=signal_ts + dt.timedelta(seconds=60),
                limit_price=1.50,
                unconstrained_limit=1.50,
                requested_qty=remaining_qty,
                filled_qty=0,
                residual_qty=remaining_qty,
                status="EXPIRED",
                coverage_status="sufficient",
                intra_window_obs_count=len(subsequent_quotes),
            )
            return OrderLifecycleResult(
                side="EXIT",
                fly=cb_fly,
                status="unfilled_observed_no_cross",
                requested_qty=remaining_qty,
                filled_qty=0,
                residual_qty=remaining_qty,
                fill_price=None,
                fill_ts=None,
                signal_mark=signal_mark,
                hypothetical=True,
                fill_certainty="no_fill",
                steps=(step,),
            )
        return OrderLifecycleResult(
            side="EXIT",
            fly=cb_fly,
            status="filled",
            requested_qty=remaining_qty,
            filled_qty=remaining_qty,
            residual_qty=0,
            fill_price=1.25,
            fill_ts=signal_ts + dt.timedelta(seconds=5),
            signal_mark=signal_mark,
            hypothetical=True,
            fill_certainty="modeled_not_observed",
        )

    obs = [
        _make_fly_obs(fly, t1, 5.20, 0.65, 0.20),  # mark = 4.10
        _make_fly_obs(fly, t2, 2.23, 0.38, 0.13),  # mark = 1.60 -> 1st signal, unfilled
        _make_fly_obs(fly, t_during_walk, 2.10, 0.38, 0.13),  # inside working window -> skipped
        _make_fly_obs(fly, t3, 2.00, 0.40, 0.10),  # mark = 1.30 -> 2nd signal, filled at 1.25
    ]
    res, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs,
        config=cfg,
        profile=profile,
        exit_executor=_exit_cb,
    )
    assert len(calls) == 2
    assert calls == [t2, t3]
    assert res.first_signal_ts == t2
    assert res.first_signal_mark == 1.60
    assert res.exit_fill_price == 1.25
    assert res.exit_fill_ts == t3 + dt.timedelta(seconds=5)
    assert res.status == "closed"
    assert res.residual_qty == 0
    assert res.hypothetical_exit is True
    # t_during_walk was skipped because working_until_ts == t2 + 60s
    assert res.evaluated_obs_count == 3


def test_early_close_1300_et_settlement_and_eod_signal() -> None:
    cfg = _load_app_config()
    fly = FlySpec(
        underlying="SPX",
        expiration=dt.date(2026, 11, 27),
        direction="CALL",
        wing_width=40,
        lower_strike=7400.0,
        center_strike=7440.0,
        upper_strike=7480.0,
    )
    profile = SessionProfile(
        session_key="2026-11-27",
        market_close_et=dt.time(13, 0),
    )
    entry_ts = dt.datetime(2026, 11, 27, 10, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    obs_ts = dt.datetime(2026, 11, 27, 12, 15, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    obs = [_make_fly_obs(fly, obs_ts, 4.00, 1.00, 0.25)]  # mark=2.25, no drawdown

    res, _ = replay_position(
        fly=fly,
        entry_debit=3.00,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs,
        config=cfg,
        profile=profile,
        official_close=7440.0,
    )
    expected_close_utc = dt.datetime(2026, 11, 27, 13, 0, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    assert res.status == "settled"
    assert res.exit_reason == "cash_settled"
    assert res.settlement_spot == 7440.0
    assert res.settlement_value == 40.0
    assert res.exit_fill_price == 40.0
    assert res.exit_fill_ts == expected_close_utc
    assert res.residual_qty == 0

    # Early-close aware exit_before_close_minutes triggers relative to 13:00 ET
    cfg_eod = cfg.model_copy(
        update={
            "profit_management": cfg.profit_management.model_copy(
                update={"exit_before_close_minutes": 15}
            )
        }
    )
    late_obs_ts = dt.datetime(2026, 11, 27, 12, 46, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    res_eod, _ = replay_position(
        fly=fly,
        entry_debit=3.00,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=[_make_fly_obs(fly, late_obs_ts, 4.00, 1.00, 0.25)],
        config=cfg_eod,
        profile=profile,
    )
    assert res_eod.first_signal_reason == "end_of_day"
    assert res_eod.status == "closed"


def test_missing_settlement_or_short_coverage_stays_open_or_unknown() -> None:
    cfg = _load_app_config()
    fly = _dec1_fly()
    profile = SessionProfile(session_key="2026-12-01")
    entry_ts = dt.datetime(2026, 12, 1, 10, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)

    # Ends at 14:30 ET (before 15:00 ET EOD-1h) -> open even with official_close
    early_ts = dt.datetime(2026, 12, 1, 14, 30, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    res_open, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=[_make_fly_obs(fly, early_ts, 4.00, 0.50, 0.20)],
        config=cfg,
        profile=profile,
        official_close=7465.0,
    )
    assert res_open.status == "open"
    assert res_open.exit_reason is None
    assert res_open.settlement_value is None

    # Reaches 15:10 ET (within EOD-1h) without official_close -> unknown
    eod_ts = dt.datetime(2026, 12, 1, 15, 10, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    res_unknown, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=[_make_fly_obs(fly, eod_ts, 4.00, 0.50, 0.20)],
        config=cfg,
        profile=profile,
        official_close=None,
    )
    assert res_unknown.status == "unknown"
    assert res_unknown.exit_reason is None
    assert res_unknown.settlement_value is None


def test_nov19_halted_exit_and_cash_settlement_accounting() -> None:
    cfg = _load_app_config()
    fly = FlySpec(
        underlying="SPX",
        expiration=dt.date(2026, 11, 19),
        direction="CALL",
        wing_width=30,
        lower_strike=6900.0,
        center_strike=6930.0,
        upper_strike=6960.0,
        lower_symbol="SPXW  261119C06900000",
        center_symbol="SPXW  261119C06930000",
        upper_symbol="SPXW  261119C06960000",
        quantity=1,
    )
    profile = SessionProfile(session_key="2026-11-19")
    entry_ts = dt.datetime(2026, 11, 19, 15, 1, 0, tzinfo=dt.timezone.utc)
    halt_ts = dt.datetime(2026, 11, 19, 15, 30, 0, tzinfo=dt.timezone.utc)

    obs = [
        _make_fly_obs(
            fly, dt.datetime(2026, 11, 19, 15, 5, 0, tzinfo=dt.timezone.utc), 4.0, 0.5, 0.2
        ),
        # Post-halt quote that would have triggered drawdown if not halted
        _make_fly_obs(
            fly, dt.datetime(2026, 11, 19, 15, 45, 0, tzinfo=dt.timezone.utc), 1.5, 0.5, 0.2
        ),
    ]
    res, events = replay_position(
        fly=fly,
        entry_debit=3.75,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs,
        config=cfg,
        profile=profile,
        halt_ts=halt_ts,
        allow_halted_settlement=True,
        official_close=6850.0,
    )
    assert res.evaluated_obs_count == 1
    assert res.status == "settled"
    assert res.exit_reason == "cash_settled"
    assert res.settlement_value == 0.0
    assert res.exit_fill_price == 0.0
    assert any(e["category"] == "halted" for e in events)

    txns = [
        _make_opening_txn(
            time_iso="2026-11-19T15:01:00+00:00",
            symbol=fly.lower_symbol,
            amount=1.0,
            price=4.95,
            commission=0.65,
            index_fee=0.56,
            reg_fee=0.01,
            activity_id="nov19-open-1",
        ),
        _make_opening_txn(
            time_iso="2026-11-19T15:01:00+00:00",
            symbol=fly.center_symbol,
            amount=-2.0,
            price=0.75,
            commission=1.30,
            index_fee=1.12,
            reg_fee=0.02,
            activity_id="nov19-open-2",
        ),
        _make_opening_txn(
            time_iso="2026-11-19T15:01:00+00:00",
            symbol=fly.upper_symbol,
            amount=1.0,
            price=0.30,
            commission=0.65,
            index_fee=0.47,
            reg_fee=0.01,
            activity_id="nov19-open-3",
        ),
    ]
    trade_row = {
        "id": 100009,
        "trade_date": "2026-11-19",
        "direction": "CALL",
        "wing_width": 30,
        "lower_strike": 6900.0,
        "center_strike": 6930.0,
        "upper_strike": 6960.0,
        "entry_price": 3.75,
        "exit_price": 0.00,
        "exit_reason": "cash_settled",
        "pnl": -3.7979,
        "lower_symbol": fly.lower_symbol,
        "center_symbol": fly.center_symbol,
        "upper_symbol": fly.upper_symbol,
        "quantity": 1,
        "status": "CLOSED",
        "metadata": {},
    }
    ledger, diag = reconcile_posted_cash(
        fly=fly,
        trade_row=trade_row,
        transactions=txns,
        daily_risk_state={"realized_pnl": -375.00},
    )
    assert ledger.gross_pnl_usd == -375.00
    assert ledger.fees_usd == 4.79
    assert ledger.net_pnl_usd == -379.79
    assert ledger.opening_cash_usd == -375.00
    assert ledger.closing_cash_usd == 0.00
    assert ledger.fee_status == "confirmed"
    assert diag["unbooked_fee_gap_usd"] == 0.0
    assert diag["risk_state_fee_gap_usd"] == 4.79


def test_dec9_multi_fly_transaction_isolation_and_mixed_rejection() -> None:
    evidence = _dec1_evidence()
    fly = _dec1_fly()
    trade = evidence["trades"][0]

    manual_fly_txns = [
        _make_opening_txn(
            time_iso="2026-12-01T15:30:00+00:00",
            symbol="SPXW  261201C07400000",
            amount=1.0,
            price=6.00,
            commission=0.65,
            index_fee=0.56,
            reg_fee=0.01,
            activity_id="manual-1",
        ),
        _make_opening_txn(
            time_iso="2026-12-01T15:30:00+00:00",
            symbol="SPXW  261201C07440000",
            amount=-2.0,
            price=1.50,
            commission=1.30,
            index_fee=0.94,
            reg_fee=0.02,
            activity_id="manual-2",
        ),
    ]
    ledger, diag = reconcile_posted_cash(
        fly=fly,
        trade_row=trade,
        transactions=[*evidence["transactions"], *manual_fly_txns],
    )
    assert ledger.fee_status == "confirmed"
    assert ledger.net_pnl_usd == -214.22
    assert diag["ignored_other_symbol_txn_count"] == 2

    # Mixed single transaction touching both bot leg and manual leg must not confirm
    mixed = copy.deepcopy(evidence["transactions"])
    mixed[0]["transferItems"].append(manual_fly_txns[0]["transferItems"][-1])
    bad_ledger, _ = reconcile_posted_cash(fly=fly, trade_row=trade, transactions=mixed)
    assert bad_ledger.fee_status == "unavailable"
    assert bad_ledger.net_pnl_usd is None


def test_confirmed_no_entry_and_simulated_cash_and_double_booking_guard() -> None:
    fly = _dec1_fly()

    none_ledger, _ = reconcile_posted_cash(fly=fly, trade_row=None, transactions=[])
    assert none_ledger == CashLedger(
        gross_pnl_usd=0.0, fees_usd=0.0, net_pnl_usd=0.0, fee_status="none"
    )

    # Unexpected txn when trade_row is None must flag unavailable
    unexpected_txn = _make_opening_txn(
        time_iso="2026-12-01T15:00:14+00:00",
        symbol=fly.lower_symbol,
        amount=1.0,
        price=5.34,
        commission=0.65,
        index_fee=0.56,
        reg_fee=0.01,
    )
    bad_none_ledger, _ = reconcile_posted_cash(
        fly=fly, trade_row=None, transactions=[unexpected_txn]
    )
    assert bad_none_ledger.fee_status == "unavailable"
    assert bad_none_ledger.net_pnl_usd is None

    # Simulated open/unresolved never invents cash
    for unresolved_status in ("open", "unknown", "blocked", "rejected", "canceled", "unfilled"):
        unresolved = book_simulated_cash(
            fly=fly,
            entry_fill_price=3.85,
            exit_fill_price=None,
            exit_reason=None,
            outcome_status=unresolved_status,
            filled_qty=1,
            commission_per_contract=1.22,
        )
        assert unresolved.gross_pnl_usd is None
        assert unresolved.fees_usd is None
        assert unresolved.net_pnl_usd is None

    no_entry = book_simulated_cash(
        fly=fly,
        entry_fill_price=None,
        exit_fill_price=None,
        exit_reason=None,
        outcome_status="confirmed_no_entry",
        filled_qty=0,
        commission_per_contract=1.22,
    )
    assert (no_entry.gross_pnl_usd, no_entry.fees_usd, no_entry.net_pnl_usd) == (0.0, 0.0, 0.0)
    assert no_entry.fee_status == "none"

    booked_keys: set[str] = set()
    closed = book_simulated_cash(
        fly=fly,
        entry_fill_price=3.85,
        exit_fill_price=1.80,
        exit_reason="drawdown_morning",
        outcome_status="closed",
        filled_qty=1,
        commission_per_contract=1.22,
        prior_booked_keys=booked_keys,
    )
    assert closed.gross_pnl_usd == -205.00
    assert closed.fees_usd == 9.76
    assert closed.net_pnl_usd == -214.76
    assert closed.fee_status == "estimated"
    assert len(closed.booked_events) == 2

    with pytest.raises(ValueError, match="double booking"):
        book_simulated_cash(
            fly=fly,
            entry_fill_price=3.85,
            exit_fill_price=1.80,
            exit_reason="drawdown_morning",
            outcome_status="closed",
            filled_qty=1,
            commission_per_contract=1.22,
            prior_booked_keys=booked_keys,
        )

    settled = book_simulated_cash(
        fly=fly,
        entry_fill_price=3.75,
        exit_fill_price=0.0,
        exit_reason="cash_settled",
        outcome_status="settled",
        filled_qty=1,
        commission_per_contract=1.22,
    )
    assert settled.gross_pnl_usd == -375.00
    assert settled.fees_usd == 4.88
    assert settled.net_pnl_usd == -379.88

    unknown_fee = book_simulated_cash(
        fly=fly,
        entry_fill_price=3.75,
        exit_fill_price=0.0,
        exit_reason="cash_settled",
        outcome_status="settled",
        filled_qty=1,
        commission_per_contract=None,
    )
    assert unknown_fee.gross_pnl_usd == -375.00
    assert unknown_fee.fees_usd is None
    assert unknown_fee.net_pnl_usd is None
    assert unknown_fee.fee_status == "unknown"


def test_posted_cash_deduplicates_activity_ids() -> None:
    evidence = _dec1_evidence()
    fly = _dec1_fly()
    trade = evidence["trades"][0]
    txns = copy.deepcopy(evidence["transactions"])
    for idx, txn in enumerate(txns):
        txn["activityId"] = f"act-{idx}"
    txns_with_dup = [*txns, copy.deepcopy(txns[0])]

    ledger, diag = reconcile_posted_cash(fly=fly, trade_row=trade, transactions=txns_with_dup)
    assert ledger.fee_status == "confirmed"
    assert ledger.net_pnl_usd == -214.22
    assert len(ledger.booked_events) == len(set(ledger.booked_events)) == 6
    assert diag["duplicate_txn_id_count"] == 1


def test_partial_exit_residual_settles_at_eod_and_stop_at_first_signal_false() -> None:
    cfg = _load_app_config()
    fly = _dec1_fly()
    profile = SessionProfile(session_key="2026-12-01")
    entry_ts = dt.datetime(2026, 12, 1, 15, 0, 14, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 12, 1, 15, 1, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 1, 15, 2, 0, tzinfo=dt.timezone.utc)
    t_eod = dt.datetime(2026, 12, 1, 20, 30, 0, tzinfo=dt.timezone.utc)

    def _partial_cb(
        cb_fly: FlySpec,
        signal_ts: dt.datetime,
        signal_mark: float,
        signal_quote: FlyQuoteSnapshot,
        subsequent_quotes: list[FlyQuoteSnapshot] | tuple[FlyQuoteSnapshot, ...],
        remaining_qty: int,
    ) -> OrderLifecycleResult:
        return OrderLifecycleResult(
            side="EXIT",
            fly=cb_fly,
            status="partial",
            requested_qty=remaining_qty,
            filled_qty=1,
            residual_qty=remaining_qty - 1,
            fill_price=1.60,
            fill_ts=signal_ts + dt.timedelta(seconds=5),
            signal_mark=signal_mark,
            hypothetical=True,
            fill_certainty="modeled_not_observed",
        )

    obs = [
        _make_fly_obs(fly, t1, 5.20, 0.65, 0.20),  # mark = 4.10
        _make_fly_obs(fly, t2, 2.23, 0.38, 0.13),  # mark = 1.60 -> partial fill (1 of 2)
        _make_fly_obs(fly, t_eod, 6.00, 0.50, 0.20),  # mark = 5.20, EOD coverage reached
    ]
    res, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=2,
        observations=obs,
        config=cfg,
        profile=profile,
        exit_executor=_partial_cb,
        official_close=7465.0,
    )
    assert res.status == "settled"
    assert res.exit_reason == "cash_settled"
    assert res.residual_qty == 0
    assert res.settlement_value == 40.0
    assert res.first_signal_ts == t2
    assert res.peak_value == 5.20
    assert len(res.exit_fills) == 2
    assert res.exit_fills[0]["qty"] == 1
    assert res.exit_fills[0]["price"] == 1.60
    assert res.exit_fills[1]["qty"] == 1
    assert res.exit_fills[1]["price"] == 40.0
    assert res.exit_fills[1]["reason"] == "cash_settled"

    ledger_tranches = book_simulated_cash(
        fly=fly,
        entry_fill_price=3.85,
        exit_fill_price=res.settlement_value,
        exit_reason=res.exit_reason,
        outcome_status=res.status,
        filled_qty=2,
        commission_per_contract=1.22,
        exit_tranches=res.exit_fills,
    )
    assert ledger_tranches.opening_cash_usd == -770.00
    assert ledger_tranches.closing_cash_usd == 4160.00
    assert ledger_tranches.gross_pnl_usd == 3390.00
    assert ledger_tranches.fees_usd == 14.64
    assert ledger_tranches.net_pnl_usd == 3375.36

    # Mode 1 stop_at_first_signal=False keeps scanning to end of stream
    res_scan, _ = replay_position(
        fly=fly,
        entry_debit=3.85,
        entry_fill_ts=entry_ts,
        filled_qty=1,
        observations=obs,
        config=cfg,
        profile=profile,
        stop_at_first_signal=False,
    )
    assert res_scan.status == "closed"
    assert res_scan.first_signal_ts == t2
    assert res_scan.evaluated_obs_count == 3
    assert res_scan.peak_value == 5.20
    assert res_scan.hypothetical_exit is False
