"""Causal position monitoring, profit-state evaluation, exit dispatch, and settlement."""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Sequence
from typing import Any, Protocol

from butterfly_guy.core.config import AppConfig, ProfitManagementSettings
from butterfly_guy.core.time_utils import EASTERN, get_time_regime
from butterfly_guy.data.schemas import ButterflyCandidate
from butterfly_guy.position.position_manager import (
    PositionManager,
    PositionState,
    fly_settlement_value,
)
from butterfly_guy.position.state_machine import ExitSignal, ProfitState, ProfitStateMachine
from butterfly_guy.research.fill_aware.models import (
    PRICE_EPS,
    ArmingPolicy,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    OrderLifecycleResult,
    OutcomeStatus,
    PositionReplayResult,
    SessionProfile,
)
from butterfly_guy.research.fill_aware.timing import resolve_ambiguous_fly_quotes


class ExitAttemptCallback(Protocol):
    """Callback invoked when a drawdown/stop/EOD exit signal fires in Mode 2."""

    def __call__(
        self,
        fly: FlySpec,
        signal_ts: dt.datetime,
        signal_mark: float,
        signal_quote: FlyQuoteSnapshot,
        subsequent_quotes: Sequence[FlyQuoteSnapshot],
        remaining_qty: int,
    ) -> OrderLifecycleResult: ...


class _PolicyProfitStateMachine(ProfitStateMachine):
    """ProfitStateMachine preserving pre-Finding-13 breakeven replay semantics.

    Runtime ``ProfitStateMachine`` now requires strict ``mark > entry`` (Finding 13).
    Historical ``live_ge_breakeven`` / ``live_restart_persisted_gt_entry`` ablations
    must still model the pre-fix ``mark >= entry`` arming behavior.
    """

    def __init__(
        self,
        settings: ProfitManagementSettings,
        *,
        strict_gt_entry: bool = False,
    ) -> None:
        super().__init__(settings)
        self._strict_gt_entry = strict_gt_entry

    def _update_state(self, pos: PositionState) -> None:
        was_in_profit = self._ever_in_profit
        super()._update_state(pos)
        if self._strict_gt_entry:
            if not was_in_profit and pos.peak_value <= pos.entry_price + PRICE_EPS:
                self._ever_in_profit = False
        elif self._state == ProfitState.LOSS and pos.pnl >= -PRICE_EPS:
            self._state = ProfitState.NEAR_LONG
            self._ever_in_profit = True


def _require_utc(ts: dt.datetime, *, label: str) -> dt.datetime:
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return ts.astimezone(dt.timezone.utc)


def _leg_matches_fly(
    leg: LegQuote,
    obs_fly_symbol: str,
    expected_strike: float,
    expected_symbol: str,
    fly: FlySpec,
    has_bid_ask: bool,
) -> bool:
    if leg.expiration != fly.expiration or leg.option_type != fly.direction:
        return False
    if abs(leg.strike - expected_strike) > PRICE_EPS:
        return False
    if expected_symbol and leg.symbol and leg.symbol != expected_symbol:
        return False
    if expected_symbol and obs_fly_symbol and obs_fly_symbol != expected_symbol:
        return False
    if not math.isfinite(leg.mark):
        return False
    if has_bid_ask and not (math.isfinite(leg.bid) and math.isfinite(leg.ask)):
        return False
    return True


def _is_valid_obs_for_fly(
    obs: FlyQuoteSnapshot,
    fly: FlySpec,
    *,
    max_age_s: float | None = None,
) -> bool:
    if not obs.is_valid:
        return False
    receipt_utc = _require_utc(obs.receipt_ts, label="observation.receipt_ts")
    decision_utc = _require_utc(obs.decision_ts, label="observation.decision_ts")
    if receipt_utc > decision_utc:
        return False
    for ts_val, lbl in (
        (obs.event_ts, "observation.event_ts"),
        (obs.snapshot_ts, "observation.snapshot_ts"),
    ):
        if ts_val is not None and _require_utc(ts_val, label=lbl) > receipt_utc:
            return False
    for leg in (obs.lower, obs.center, obs.upper):
        for ts_val, lbl in (
            (leg.receipt_ts, "leg.receipt_ts"),
            (leg.event_ts, "leg.event_ts"),
            (leg.snapshot_ts, "leg.snapshot_ts"),
        ):
            if ts_val is not None and _require_utc(ts_val, label=lbl) > receipt_utc:
                return False
    if max_age_s is not None:
        ref_val = (
            obs.event_ts
            if obs.event_ts is not None
            else (obs.snapshot_ts if obs.snapshot_ts is not None else obs.receipt_ts)
        )
        if (decision_utc - _require_utc(ref_val, label="observation.ref_ts")).total_seconds() > (
            max_age_s
        ):
            return False
    if obs.fly.expiration != fly.expiration or obs.fly.direction != fly.direction:
        return False
    if (
        abs(obs.fly.lower_strike - fly.lower_strike) > PRICE_EPS
        or abs(obs.fly.center_strike - fly.center_strike) > PRICE_EPS
        or abs(obs.fly.upper_strike - fly.upper_strike) > PRICE_EPS
    ):
        return False
    return (
        _leg_matches_fly(
            obs.lower,
            obs.fly.lower_symbol,
            fly.lower_strike,
            fly.lower_symbol,
            fly,
            obs.has_bid_ask,
        )
        and _leg_matches_fly(
            obs.center,
            obs.fly.center_symbol,
            fly.center_strike,
            fly.center_symbol,
            fly,
            obs.has_bid_ask,
        )
        and _leg_matches_fly(
            obs.upper,
            obs.fly.upper_symbol,
            fly.upper_strike,
            fly.upper_symbol,
            fly,
            obs.has_bid_ask,
        )
    )


def _make_event(
    *,
    ts_utc: dt.datetime,
    stage: str,
    category: str,
    status: str,
    hypothetical: bool,
    selection_conditioned: bool,
    side: str | None = None,
    details: dict[str, Any] | None = None,
    receipt_ts_utc: dt.datetime | None = None,
    snapshot_ts_utc: dt.datetime | None = None,
    event_ts_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    return {
        "decision_ts_utc": ts_utc.astimezone(dt.timezone.utc),
        "receipt_ts_utc": (receipt_ts_utc or ts_utc).astimezone(dt.timezone.utc),
        "snapshot_ts_utc": (
            snapshot_ts_utc.astimezone(dt.timezone.utc)
            if snapshot_ts_utc is not None
            else None
        ),
        "event_ts_utc": (
            event_ts_utc.astimezone(dt.timezone.utc)
            if event_ts_utc is not None
            else None
        ),
        "stage": stage,
        "category": category,
        "side": side,
        "status": status,
        "hypothetical": hypothetical,
        "selection_conditioned": selection_conditioned,
        "details": details or {},
    }


def _build_result(
    *,
    fly: FlySpec,
    entry_debit: float,
    entry_fill_ts: dt.datetime,
    monitor_start_ts: dt.datetime,
    filled_qty: int,
    residual_qty: int,
    status: OutcomeStatus,
    exit_reason: str | None,
    ever_in_profit: bool,
    first_armed_ts: dt.datetime | None,
    peak_value: float,
    first_signal_ts: dt.datetime | None,
    first_signal_reason: str | None,
    first_signal_mark: float | None,
    first_signal_drawdown: float | None,
    exit_fill_price: float | None,
    exit_fill_ts: dt.datetime | None,
    settlement_spot: float | None,
    settlement_value: float | None,
    evaluated_obs_count: int,
    excluded_pre_entry_count: int,
    excluded_delay_count: int,
    rejected_obs_count: int,
    exit_lifecycle: OrderLifecycleResult | None,
    selection_conditioned: bool,
    hypothetical_exit: bool,
    coverage_notes: tuple[str, ...],
    exit_fills: tuple[dict[str, Any], ...] = (),
) -> PositionReplayResult:
    return PositionReplayResult(
        fly=fly,
        entry_debit=entry_debit,
        entry_fill_ts=entry_fill_ts,
        monitor_start_ts=monitor_start_ts,
        filled_qty=filled_qty,
        residual_qty=residual_qty,
        status=status,
        exit_reason=exit_reason,
        ever_in_profit=ever_in_profit,
        first_armed_ts=first_armed_ts,
        peak_value=round(peak_value, 4),
        first_signal_ts=first_signal_ts,
        first_signal_reason=first_signal_reason,
        first_signal_mark=first_signal_mark,
        first_signal_drawdown=first_signal_drawdown,
        exit_fill_price=exit_fill_price,
        exit_fill_ts=exit_fill_ts,
        settlement_spot=settlement_spot,
        settlement_value=settlement_value,
        evaluated_obs_count=evaluated_obs_count,
        excluded_pre_entry_count=excluded_pre_entry_count,
        excluded_delay_count=excluded_delay_count,
        rejected_obs_count=rejected_obs_count,
        exit_lifecycle=exit_lifecycle,
        selection_conditioned=selection_conditioned,
        hypothetical_exit=hypothetical_exit,
        coverage_notes=coverage_notes,
        exit_fills=exit_fills,
    )


def _evaluate_obs_state(
    *,
    pm: PositionManager,
    candidate: ButterflyCandidate,
    fly: FlySpec,
    obs: FlyQuoteSnapshot,
    obs_utc: dt.datetime,
    entry_utc: dt.datetime,
    open_et: dt.datetime,
    close_et: dt.datetime,
    config: AppConfig,
) -> PositionState:
    quotes_by_strike = {
        fly.lower_strike: obs.lower.to_option_quote(fly.underlying),
        fly.center_strike: obs.center.to_option_quote(fly.underlying),
        fly.upper_strike: obs.upper.to_option_quote(fly.underlying),
    }
    pos_state = pm.update_position_value(
        candidate,
        quotes_by_strike,
        at=obs_utc,
        include_tent_boundaries=False,
    )
    obs_et = obs_utc.astimezone(EASTERN)
    mins_open = max(0.0, (obs_et - open_et).total_seconds() / 60.0)
    mins_left = max(0.0, (close_et - obs_et).total_seconds() / 60.0)
    pos_state.minutes_since_open = mins_open
    pos_state.minutes_to_close = mins_left
    pos_state.time_regime = get_time_regime(mins_open, config.profit_management.regimes)
    pos_state.position_age_minutes = max(0.0, (obs_utc - entry_utc).total_seconds() / 60.0)
    return pos_state


def replay_position(
    *,
    fly: FlySpec,
    entry_debit: float,
    entry_fill_ts: dt.datetime,
    filled_qty: int,
    observations: Sequence[FlyQuoteSnapshot],
    config: AppConfig,
    profile: SessionProfile,
    arming_policy: ArmingPolicy = "live_ge_breakeven",
    monitor_start_delay_s: float = 0.0,
    exit_executor: ExitAttemptCallback | None = None,
    official_close: float | None = None,
    allow_halted_settlement: bool = False,
    halt_ts: dt.datetime | None = None,
    restart_ts: dt.datetime | None = None,
    stop_at_first_signal: bool = True,
    selection_conditioned: bool = False,
    execution_observations: Sequence[FlyQuoteSnapshot] | None = None,
    max_obs_age_s: float | None = None,
) -> tuple[PositionReplayResult, list[dict[str, Any]]]:
    """Replay causal position monitoring, exit signals, and EOD cash settlement."""
    if filled_qty <= 0:
        raise ValueError(f"filled_qty must be positive, got {filled_qty}")
    if monitor_start_delay_s < 0:
        raise ValueError(f"monitor_start_delay_s must be non-negative, got {monitor_start_delay_s}")

    entry_utc = _require_utc(entry_fill_ts, label="entry_fill_ts")
    halt_utc = _require_utc(halt_ts, label="halt_ts") if halt_ts is not None else None
    restart_utc = _require_utc(restart_ts, label="restart_ts") if restart_ts is not None else None
    monitor_start_ts = entry_utc + dt.timedelta(seconds=monitor_start_delay_s)

    session_date = dt.date.fromisoformat(profile.session_key)
    open_et = dt.datetime.combine(session_date, dt.time(9, 30), tzinfo=EASTERN)
    close_et = dt.datetime.combine(session_date, profile.market_close_et, tzinfo=EASTERN)
    close_utc = close_et.astimezone(dt.timezone.utc)
    eod_window_start_et = close_et - dt.timedelta(hours=1)

    ordered_obs = resolve_ambiguous_fly_quotes(
        sorted(
            observations,
            key=lambda o: (
                _require_utc(o.decision_ts, label="observation.decision_ts"),
                _require_utc(o.receipt_ts, label="observation.receipt_ts"),
            ),
        )
    )
    exec_pool = resolve_ambiguous_fly_quotes(
        sorted(
            execution_observations if execution_observations is not None else ordered_obs,
            key=lambda o: _require_utc(o.receipt_ts, label="observation.receipt_ts"),
        )
    )

    candidate = fly.to_candidate(cost=entry_debit)
    pm = PositionManager(fly.underlying, config.profit_management)
    pm.reset(entry_debit)
    machine = _PolicyProfitStateMachine(
        config.profit_management,
        strict_gt_entry=(arming_policy == "strict_gt_entry"),
    )

    residual_qty = filled_qty
    peak_value = float(entry_debit)
    persisted_peak = float(entry_debit)
    first_armed_ts: dt.datetime | None = None
    first_signal_ts: dt.datetime | None = None
    first_signal_reason: str | None = None
    first_signal_mark: float | None = None
    first_signal_drawdown: float | None = None
    last_exit_lifecycle: OrderLifecycleResult | None = None
    latest_valid_obs_ts: dt.datetime | None = None
    resume_after_ts: dt.datetime | None = None
    restart_handled = False
    halted = False

    evaluated_obs_count = 0
    excluded_pre_entry_count = 0
    excluded_delay_count = 0
    rejected_obs_count = 0
    any_selection_conditioned = selection_conditioned
    coverage_notes: list[str] = []
    events: list[dict[str, Any]] = []
    exit_fills: list[dict[str, Any]] = []

    for obs in ordered_obs:
        obs_utc = _require_utc(obs.decision_ts, label="observation.decision_ts")
        receipt_utc = _require_utc(obs.receipt_ts, label="observation.receipt_ts")

        if obs_utc <= entry_utc or receipt_utc <= entry_utc:
            excluded_pre_entry_count += 1
            continue
        if obs_utc < monitor_start_ts:
            excluded_delay_count += 1
            continue
        if obs_utc > close_utc:
            rejected_obs_count += 1
            if "post_close_observations_excluded" not in coverage_notes:
                coverage_notes.append("post_close_observations_excluded")
            continue
        if halt_utc is not None and obs_utc > halt_utc:
            halted = True
            coverage_notes.append(
                f"monitoring halted at {halt_utc.isoformat()}; post-halt quotes skipped"
            )
            events.append(
                _make_event(
                    ts_utc=halt_utc,
                    stage="halt",
                    category="halted",
                    status="halted",
                    hypothetical=exit_executor is not None,
                    selection_conditioned=any_selection_conditioned,
                    details={"observed_after_halt_ts": obs_utc.isoformat()},
                )
            )
            break

        if not _is_valid_obs_for_fly(obs, fly, max_age_s=max_obs_age_s):
            rejected_obs_count += 1
            continue

        any_selection_conditioned = any_selection_conditioned or obs.selection_conditioned
        latest_valid_obs_ts = obs_utc

        if resume_after_ts is not None and obs_utc <= resume_after_ts:
            continue

        if (
            arming_policy == "live_restart_persisted_gt_entry"
            and restart_utc is not None
            and not restart_handled
            and obs_utc >= restart_utc
        ):
            restart_handled = True
            prev_armed = machine._ever_in_profit
            restored_ever_in_profit = persisted_peak > entry_debit + PRICE_EPS
            pm.reset(entry_debit, peak_value=persisted_peak if restored_ever_in_profit else None)
            machine.reset(ever_in_profit=restored_ever_in_profit)
            if not restored_ever_in_profit:
                first_armed_ts = None
            peak_value = max(entry_debit, persisted_peak) if restored_ever_in_profit else float(
                entry_debit
            )
            events.append(
                _make_event(
                    ts_utc=restart_utc,
                    stage="monitor",
                    category="restart_reset",
                    status="armed" if restored_ever_in_profit else "disarmed",
                    hypothetical=exit_executor is not None,
                    selection_conditioned=any_selection_conditioned,
                    details={
                        "persisted_peak": round(persisted_peak, 4),
                        "entry_debit": round(entry_debit, 4),
                        "previous_ever_in_profit": prev_armed,
                        "restored_ever_in_profit": restored_ever_in_profit,
                    },
                )
            )

        evaluated_obs_count += 1
        pos_state = _evaluate_obs_state(
            pm=pm,
            candidate=candidate,
            fly=fly,
            obs=obs,
            obs_utc=obs_utc,
            entry_utc=entry_utc,
            open_et=open_et,
            close_et=close_et,
            config=config,
        )

        if pos_state.peak_value > peak_value:
            peak_value = pos_state.peak_value
        if pos_state.peak_value > persisted_peak + PRICE_EPS:
            persisted_peak = pos_state.peak_value

        was_armed = machine._ever_in_profit
        signal: ExitSignal | None = machine.evaluate(pos_state)

        if not was_armed and machine._ever_in_profit:
            if first_armed_ts is None:
                first_armed_ts = obs_utc
            events.append(
                _make_event(
                    ts_utc=obs_utc,
                    stage="monitor",
                    category="monitor_armed",
                    status="armed",
                    hypothetical=exit_executor is not None,
                    selection_conditioned=any_selection_conditioned,
                    details={
                        "arming_policy": arming_policy,
                        "current_value": pos_state.current_value,
                        "peak_value": pos_state.peak_value,
                        "entry_debit": round(entry_debit, 4),
                    },
                    receipt_ts_utc=receipt_utc,
                    snapshot_ts_utc=obs.snapshot_ts,
                    event_ts_utc=obs.event_ts,
                )
            )

        if signal is None:
            continue

        if first_signal_ts is None:
            first_signal_ts = obs_utc
            first_signal_reason = signal.reason
            first_signal_mark = pos_state.current_value
            first_signal_drawdown = pos_state.drawdown_from_peak

        events.append(
            _make_event(
                ts_utc=obs_utc,
                stage="exit",
                category="exit_signal",
                side="EXIT",
                status="triggered",
                hypothetical=exit_executor is not None,
                selection_conditioned=any_selection_conditioned,
                details={
                    "reason": signal.reason,
                    "urgency": signal.urgency,
                    "signal_mark": pos_state.current_value,
                    "peak_value": pos_state.peak_value,
                    "drawdown_from_peak": pos_state.drawdown_from_peak,
                    "time_regime": pos_state.time_regime,
                    "minutes_to_close": pos_state.minutes_to_close,
                    "remaining_qty": residual_qty,
                },
                receipt_ts_utc=receipt_utc,
                snapshot_ts_utc=obs.snapshot_ts,
                event_ts_utc=obs.event_ts,
            )
        )

        if exit_executor is None:
            if stop_at_first_signal:
                return (
                    _build_result(
                        fly=fly,
                        entry_debit=entry_debit,
                        entry_fill_ts=entry_utc,
                        monitor_start_ts=monitor_start_ts,
                        filled_qty=filled_qty,
                        residual_qty=residual_qty,
                        status="closed",
                        exit_reason=first_signal_reason,
                        ever_in_profit=machine._ever_in_profit,
                        first_armed_ts=first_armed_ts,
                        peak_value=peak_value,
                        first_signal_ts=first_signal_ts,
                        first_signal_reason=first_signal_reason,
                        first_signal_mark=first_signal_mark,
                        first_signal_drawdown=first_signal_drawdown,
                        exit_fill_price=None,
                        exit_fill_ts=None,
                        settlement_spot=None,
                        settlement_value=None,
                        evaluated_obs_count=evaluated_obs_count,
                        excluded_pre_entry_count=excluded_pre_entry_count,
                        excluded_delay_count=excluded_delay_count,
                        rejected_obs_count=rejected_obs_count,
                        exit_lifecycle=None,
                        selection_conditioned=any_selection_conditioned,
                        hypothetical_exit=False,
                        coverage_notes=tuple(coverage_notes),
                    ),
                    events,
                )
            machine._reset_pending_drawdown()
            continue

        subsequent_quotes = [
            o
            for o in exec_pool
            if obs_utc < _require_utc(o.receipt_ts, label="observation.receipt_ts") <= close_utc
            and (
                halt_utc is None
                or _require_utc(o.receipt_ts, label="observation.receipt_ts") <= halt_utc
            )
        ]
        exit_lifecycle = exit_executor(
            fly,
            obs_utc,
            pos_state.current_value,
            obs,
            subsequent_quotes,
            residual_qty,
        )
        last_exit_lifecycle = exit_lifecycle
        if exit_lifecycle.fill_ts is not None:
            exit_event_ts = exit_lifecycle.fill_ts
        elif exit_lifecycle.steps:
            exit_event_ts = _require_utc(
                exit_lifecycle.steps[-1].working_until_ts, label="working_until_ts"
            )
        else:
            exit_event_ts = obs_utc
        events.append(
            _make_event(
                ts_utc=exit_event_ts,
                stage="exit",
                category="exit_attempt",
                side="EXIT",
                status=exit_lifecycle.status,
                hypothetical=exit_lifecycle.hypothetical,
                selection_conditioned=any_selection_conditioned,
                details={
                    "reason": signal.reason,
                    "signal_ts": obs_utc.isoformat(),
                    "requested_qty": exit_lifecycle.requested_qty,
                    "filled_qty": exit_lifecycle.filled_qty,
                    "residual_qty": exit_lifecycle.residual_qty,
                    "fill_price": exit_lifecycle.fill_price,
                    "fill_certainty": exit_lifecycle.fill_certainty,
                },
            )
        )

        if exit_lifecycle.filled_qty > 0:
            if exit_lifecycle.fill_price is None or exit_lifecycle.fill_ts is None:
                raise ValueError(
                    "exit_lifecycle with filled_qty > 0 must include fill_price and fill_ts"
                )
            exit_fills.append(
                {
                    "qty": exit_lifecycle.filled_qty,
                    "price": float(exit_lifecycle.fill_price),
                    "ts": exit_lifecycle.fill_ts,
                    "reason": signal.reason,
                }
            )

        if exit_lifecycle.filled_qty == residual_qty and exit_lifecycle.residual_qty == 0:
            return (
                _build_result(
                    fly=fly,
                    entry_debit=entry_debit,
                    entry_fill_ts=entry_utc,
                    monitor_start_ts=monitor_start_ts,
                    filled_qty=filled_qty,
                    residual_qty=0,
                    status="closed",
                    exit_reason=signal.reason,
                    ever_in_profit=machine._ever_in_profit,
                    first_armed_ts=first_armed_ts,
                    peak_value=peak_value,
                    first_signal_ts=first_signal_ts,
                    first_signal_reason=first_signal_reason,
                    first_signal_mark=first_signal_mark,
                    first_signal_drawdown=first_signal_drawdown,
                    exit_fill_price=exit_lifecycle.fill_price,
                    exit_fill_ts=exit_lifecycle.fill_ts,
                    settlement_spot=None,
                    settlement_value=None,
                    evaluated_obs_count=evaluated_obs_count,
                    excluded_pre_entry_count=excluded_pre_entry_count,
                    excluded_delay_count=excluded_delay_count,
                    rejected_obs_count=rejected_obs_count,
                    exit_lifecycle=exit_lifecycle,
                    selection_conditioned=any_selection_conditioned,
                    hypothetical_exit=True,
                    coverage_notes=tuple(coverage_notes),
                    exit_fills=tuple(exit_fills),
                ),
                events,
            )

        residual_qty = exit_lifecycle.residual_qty
        resume_after_ts = (
            _require_utc(exit_lifecycle.steps[-1].working_until_ts, label="working_until_ts")
            if exit_lifecycle.steps
            else obs_utc
        )
        machine._reset_pending_drawdown()

    if exit_executor is None and first_signal_ts is not None:
        return (
            _build_result(
                fly=fly,
                entry_debit=entry_debit,
                entry_fill_ts=entry_utc,
                monitor_start_ts=monitor_start_ts,
                filled_qty=filled_qty,
                residual_qty=residual_qty,
                status="closed",
                exit_reason=first_signal_reason,
                ever_in_profit=machine._ever_in_profit,
                first_armed_ts=first_armed_ts,
                peak_value=peak_value,
                first_signal_ts=first_signal_ts,
                first_signal_reason=first_signal_reason,
                first_signal_mark=first_signal_mark,
                first_signal_drawdown=first_signal_drawdown,
                exit_fill_price=None,
                exit_fill_ts=None,
                settlement_spot=None,
                settlement_value=None,
                evaluated_obs_count=evaluated_obs_count,
                excluded_pre_entry_count=excluded_pre_entry_count,
                excluded_delay_count=excluded_delay_count,
                rejected_obs_count=rejected_obs_count,
                exit_lifecycle=None,
                selection_conditioned=any_selection_conditioned,
                hypothetical_exit=False,
                coverage_notes=tuple(coverage_notes),
            ),
            events,
        )

    reached_eod_window = (
        latest_valid_obs_ts is not None
        and latest_valid_obs_ts.astimezone(EASTERN) >= eod_window_start_et
    )
    can_settle_coverage = allow_halted_settlement or reached_eod_window

    if official_close is not None and can_settle_coverage:
        settlement_spot = float(official_close)
        settlement_value = fly_settlement_value(candidate, settlement_spot)
        if residual_qty > 0:
            exit_fills.append(
                {
                    "qty": residual_qty,
                    "price": float(settlement_value),
                    "ts": close_utc,
                    "reason": "cash_settled",
                }
            )
        events.append(
            _make_event(
                ts_utc=close_utc,
                stage="settlement",
                category="cash_settled",
                side="EXIT",
                status="settled",
                hypothetical=exit_executor is not None,
                selection_conditioned=any_selection_conditioned,
                details={
                    "official_close": settlement_spot,
                    "settlement_value": settlement_value,
                    "settled_qty": residual_qty,
                    "halted": halted,
                    "allow_halted_settlement": allow_halted_settlement,
                },
            )
        )
        return (
            _build_result(
                fly=fly,
                entry_debit=entry_debit,
                entry_fill_ts=entry_utc,
                monitor_start_ts=monitor_start_ts,
                filled_qty=filled_qty,
                residual_qty=0,
                status="settled",
                exit_reason="cash_settled",
                ever_in_profit=machine._ever_in_profit,
                first_armed_ts=first_armed_ts,
                peak_value=peak_value,
                first_signal_ts=first_signal_ts,
                first_signal_reason=first_signal_reason,
                first_signal_mark=first_signal_mark,
                first_signal_drawdown=first_signal_drawdown,
                exit_fill_price=settlement_value,
                exit_fill_ts=close_utc,
                settlement_spot=settlement_spot,
                settlement_value=settlement_value,
                evaluated_obs_count=evaluated_obs_count,
                excluded_pre_entry_count=excluded_pre_entry_count,
                excluded_delay_count=excluded_delay_count,
                rejected_obs_count=rejected_obs_count,
                exit_lifecycle=last_exit_lifecycle,
                selection_conditioned=any_selection_conditioned,
                hypothetical_exit=exit_executor is not None,
                coverage_notes=tuple(coverage_notes),
                exit_fills=tuple(exit_fills),
            ),
            events,
        )

    if not can_settle_coverage:
        unresolved_status: OutcomeStatus = "open"
        coverage_notes.append("monitoring coverage ended before EOD-1h settlement window")
    else:
        unresolved_status = "unknown"
        coverage_notes.append("EOD coverage reached without official_close settlement price")

    last_observed_ts = max(
        latest_valid_obs_ts or monitor_start_ts,
        resume_after_ts or monitor_start_ts,
    )
    cutoff_ts = close_utc if close_utc >= last_observed_ts else last_observed_ts
    events.append(
        _make_event(
            ts_utc=cutoff_ts,
            stage="coverage",
            category="unresolved",
            status=unresolved_status,
            hypothetical=exit_executor is not None,
            selection_conditioned=any_selection_conditioned,
            receipt_ts_utc=min(last_observed_ts, cutoff_ts),
            details={
                "residual_qty": residual_qty,
                "reached_eod_window": reached_eod_window,
                "official_close_available": official_close is not None,
                "last_observed_ts_utc": last_observed_ts.isoformat(),
                "evidence_cutoff_basis": "session_close_et",
            },
        )
    )
    return (
        _build_result(
            fly=fly,
            entry_debit=entry_debit,
            entry_fill_ts=entry_utc,
            monitor_start_ts=monitor_start_ts,
            filled_qty=filled_qty,
            residual_qty=residual_qty,
            status=unresolved_status,
            exit_reason=None,
            ever_in_profit=machine._ever_in_profit,
            first_armed_ts=first_armed_ts,
            peak_value=peak_value,
            first_signal_ts=first_signal_ts,
            first_signal_reason=first_signal_reason,
            first_signal_mark=first_signal_mark,
            first_signal_drawdown=first_signal_drawdown,
            exit_fill_price=None,
            exit_fill_ts=None,
            settlement_spot=float(official_close) if official_close is not None else None,
            settlement_value=None,
            evaluated_obs_count=evaluated_obs_count,
            excluded_pre_entry_count=excluded_pre_entry_count,
            excluded_delay_count=excluded_delay_count,
            rejected_obs_count=rejected_obs_count,
            exit_lifecycle=last_exit_lifecycle,
            selection_conditioned=any_selection_conditioned,
            hypothetical_exit=False,
            coverage_notes=tuple(coverage_notes),
            exit_fills=tuple(exit_fills),
        ),
        events,
    )
