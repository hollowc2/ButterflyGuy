"""Orchestrators for Mode 1 (recorded reconstruction) and Mode 2 (independent simulation)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from collections.abc import Sequence
from typing import Any

from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.research.fill_aware.accounting import (
    book_simulated_cash,
    reconcile_posted_cash,
)
from butterfly_guy.research.fill_aware.execution import (
    simulate_entry_lifecycle,
    simulate_exit_lifecycle,
)
from butterfly_guy.research.fill_aware.models import (
    CashLedger,
    ChainSnapshot,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    OrderLifecycleResult,
    OutcomeStatus,
    RecordedSessionEvidence,
    ReplayEvent,
    ReplayMode,
    ScenarioConfig,
    SessionReplayResult,
    SimulationInput,
    event_causal_rank,
)
from butterfly_guy.research.fill_aware.position import replay_position
from butterfly_guy.research.fill_aware.timing import (
    build_fly_quote_snapshot,
    downsample_fly_stream,
    et_datetime,
    parse_utc,
    resolve_prev_close,
)


def _parse_metadata(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    return dict(raw)


def _build_chain_fly_stream(
    *,
    fly: FlySpec,
    chain_snapshots: Sequence[ChainSnapshot],
    availability_policy: str,
    selection_conditioned: bool = False,
    max_age_s: float | None = None,
) -> tuple[FlyQuoteSnapshot, ...]:
    """Build causal butterfly quote stream from unconditional chain snapshots."""
    out: list[FlyQuoteSnapshot] = []
    target_strikes = (fly.lower_strike, fly.center_strike, fly.upper_strike)
    for csnap in chain_snapshots:
        legs: list[LegQuote] = [
            leg
            for leg in csnap.quotes
            if leg.option_type == fly.direction
            and leg.expiration == fly.expiration
            and any(abs(leg.strike - s) <= 1e-6 for s in target_strikes)
        ]
        if len(legs) < 3:
            continue
        is_noncausal_baseline = availability_policy == "recorded_snapshot_ts"
        obs_ts = csnap.snapshot_ts if is_noncausal_baseline else csnap.receipt_ts
        if is_noncausal_baseline:
            if any(
                leg.receipt_ts is not None and leg.receipt_ts > csnap.receipt_ts
                for leg in legs
            ):
                pass
            else:
                legs = [
                    dataclasses.replace(
                        leg,
                        receipt_ts=obs_ts,
                        event_ts=(
                            obs_ts
                            if (
                                leg.event_ts is not None
                                and obs_ts < leg.event_ts <= csnap.receipt_ts
                            )
                            else leg.event_ts
                        ),
                    )
                    for leg in legs
                ]
        decision_ref = csnap.receipt_ts if is_noncausal_baseline else obs_ts
        event_ref = csnap.snapshot_ts if is_noncausal_baseline else csnap.event_ts
        snap = build_fly_quote_snapshot(
            fly,
            legs,
            receipt_ts=obs_ts,
            snapshot_ts=csnap.snapshot_ts,
            event_ts=event_ref,
            source=csnap.source,
            spot_price=csnap.spot_price,
            decision_ts=decision_ref,
            max_age_s=max_age_s,
            enforce_symbols=True,
            selection_conditioned=selection_conditioned,
        )
        out.append(snap)
    out.sort(key=lambda s: s.receipt_ts)
    return tuple(out)


def _event_from_dict(
    raw: dict[str, Any],
    *,
    session_key: str,
    mode: ReplayMode,
    scenario_id: str,
    idx: int,
    prefix: str,
    default_source: str,
    default_precision: float = 1e-6,
) -> ReplayEvent:
    ts = raw.get("decision_ts_utc")
    if isinstance(ts, str):
        ts = parse_utc(ts)
    if ts is None:
        raise ValueError(f"event missing decision_ts_utc: {raw!r}")
    return ReplayEvent(
        session_key=session_key,
        mode=mode,
        scenario_id=scenario_id,
        source=str(raw.get("source") or default_source),
        event_id=f"{prefix}_{idx:04d}",
        decision_ts_utc=ts,
        event_ts_utc=raw.get("event_ts_utc"),
        snapshot_ts_utc=raw.get("snapshot_ts_utc"),
        receipt_ts_utc=raw.get("receipt_ts_utc") or ts,
        ts_precision_s=float(raw.get("ts_precision_s") or default_precision),
        category=str(raw.get("category") or "replay"),
        stage=raw.get("stage") or "monitor",
        side=raw.get("side"),
        status=str(raw.get("status") or "ok"),
        hypothetical=bool(raw.get("hypothetical", False)),
        selection_conditioned=bool(raw.get("selection_conditioned", False)),
        details=dict(raw.get("details") or {}),
    )


def _sorted_events(events: Sequence[ReplayEvent]) -> tuple[ReplayEvent, ...]:
    return tuple(
        sorted(
            events,
            key=lambda e: (
                e.decision_ts_utc,
                *event_causal_rank(e.stage, e.category),
                e.event_id,
            ),
        )
    )


def run_recorded_reconstruction(
    evidence: RecordedSessionEvidence,
    config: AppConfig,
    scenario: ScenarioConfig | None = None,
    *,
    monitor_start_delay_s: float | None = None,
    restart_ts: dt.datetime | None = None,
    use_minute_stream: bool = False,
) -> SessionReplayResult:
    """Mode 1: independently replay decisions on recorded contract, fill, and quotes.

    Recorded exit signals and broker fills are compared strictly *after* state-machine
    evaluation completes, and cash is reconciled separately from posted transactions.
    """
    scen = scenario or ScenarioConfig(scenario_id="recorded_reconstruction_default")
    sk = evidence.session_key
    mode: ReplayMode = "recorded_reconstruction"
    events: list[ReplayEvent] = []
    discrepancies: list[str] = []
    coverage_notes = list(evidence.coverage_notes)

    if evidence.trade_row is None or evidence.fly is None:
        cash_ledger, diag = reconcile_posted_cash(
            fly=None,
            trade_row=None,
            transactions=evidence.transactions,
            daily_risk_state=evidence.daily_risk_state,
            outcome_override="confirmed_no_entry",
        )
        cap_blocks = sum(
            1
            for d in evidence.decision_log
            if d.get("event_type") == "entry_blocked_live_debit_cap"
        )
        exhausted = sum(
            1 for d in evidence.decision_log if d.get("event_type") == "entry_exhausted"
        )
        dlog_ts = (
            parse_utc(evidence.decision_log[-1]["ts"])
            if evidence.decision_log
            else et_datetime(dt.date.fromisoformat(sk), dt.time(10, 45))
        )
        events.append(
            ReplayEvent(
                session_key=sk,
                mode=mode,
                scenario_id=scen.scenario_id,
                source="decision_log",
                event_id="rec_no_entry_0001",
                decision_ts_utc=dlog_ts,
                ts_precision_s=1e-6,
                category=evidence.category,
                stage="entry",
                side="ENTRY",
                status="confirmed_no_entry",
                hypothetical=False,
                selection_conditioned=False,
                details={
                    "entry_blocked_live_debit_cap_count": cap_blocks,
                    "entry_exhausted_count": exhausted,
                },
            )
        )
        return SessionReplayResult(
            session_key=sk,
            mode=mode,
            scenario_id=scen.scenario_id,
            category=evidence.category,
            outcome_status="confirmed_no_entry",
            traded=False,
            fly=None,
            entry_ts=None,
            entry_price=None,
            exit_ts=None,
            exit_price=None,
            exit_reason="confirmed_no_entry",
            cash_ledger=cash_ledger,
            events=_sorted_events(events),
            discrepancies=tuple(discrepancies),
            coverage_notes=tuple(coverage_notes),
            metadata={"accounting_diagnostics": diag},
        )

    trade = evidence.trade_row
    fly = evidence.fly
    meta = _parse_metadata(trade.get("metadata"))
    entry_debit = float(trade["entry_price"])
    entry_ts = parse_utc(trade["entry_time"])
    filled_qty = int(trade.get("quantity") or 1)
    recorded_exit_reason = str(trade.get("exit_reason") or "") or None
    recorded_exit_price = (
        float(trade["exit_price"]) if trade.get("exit_price") is not None else None
    )
    recorded_exit_ts = parse_utc(trade["exit_time"]) if trade.get("exit_time") else None

    # Emit entry fill event (observed broker fill, 1.0s Schwab precision or telemetry)
    events.append(
        ReplayEvent(
            session_key=sk,
            mode=mode,
            scenario_id=scen.scenario_id,
            source="recorded_trade",
            event_id="rec_entry_0001",
            decision_ts_utc=entry_ts,
            receipt_ts_utc=entry_ts,
            ts_precision_s=1.0,
            category=evidence.category,
            stage="execution",
            side="ENTRY",
            status="filled",
            hypothetical=False,
            selection_conditioned=True,
            details={
                "strikes": fly.strikes_label,
                "direction": fly.direction,
                "wing_width": fly.wing_width,
                "entry_debit": entry_debit,
                "entry_pricing": evidence.profile.entry_pricing,
            },
        )
    )

    # Choose observation path for independent signal evaluation
    if use_minute_stream or scen.monitor_cadence == "db_1m":
        raw_stream = evidence.minute_db_stream
        stream_label = "minute_db_stream"
    elif scen.monitor_cadence == "downsample_1m_le":
        combined = _merge_streams(evidence.monitoring_stream, evidence.post_exit_stream)
        raw_stream = downsample_fly_stream(
            combined,
            "le_minute",
            max_age_s=float(config.entry.max_chain_snapshot_age_seconds),
        )
        stream_label = "live_downsampled_1m_le"
    elif scen.monitor_cadence == "downsample_1m_first":
        combined = _merge_streams(evidence.monitoring_stream, evidence.post_exit_stream)
        raw_stream = downsample_fly_stream(combined, "first_in_minute")
        stream_label = "live_downsampled_1m_first"
    else:
        raw_stream = evidence.monitoring_stream
        stream_label = "live_monitoring_leg_quotes"

    delay_s = (
        monitor_start_delay_s
        if monitor_start_delay_s is not None
        else (evidence.profile.monitor_start_delay_s if scen.apply_finding11_delay else 0.0)
    )

    # Parse recorded pending_exit metadata before halt inspection
    pending_exit = (
        meta.get("pending_exit")
        if isinstance(meta.get("pending_exit"), dict)
        else {}
    )
    recorded_signal_ts = (
        parse_utc(pending_exit["signal_time"])
        if pending_exit and pending_exit.get("signal_time")
        else None
    )
    recorded_signal_reason = pending_exit.get("reason") if pending_exit else None

    # Check if an automated monitor halt happened (e.g. Nov 19 PENDING_CANCEL halt)
    halt_ts: dt.datetime | None = None
    halt_source = "decision_log"
    for drow in evidence.decision_log:
        etype = str(drow.get("event_type") or "")
        if "stopped_unknown_broker_state" in etype:
            halt_ts = parse_utc(drow["ts"])
            halt_source = "decision_log"
            break

    if halt_ts is None and recorded_exit_reason == "cash_settled":
        for intent in evidence.intents:
            side = str(intent.get("side") or "").upper()
            istatus = str(intent.get("status") or "").upper()
            bstatus = str(intent.get("last_broker_status") or "").upper()
            if side == "EXIT" and (istatus == "CANCELED" or bstatus == "CANCELED"):
                raw_payload = intent.get("raw_broker_payload")
                if isinstance(raw_payload, str):
                    try:
                        raw_payload = json.loads(raw_payload)
                    except json.JSONDecodeError:
                        raw_payload = None
                if isinstance(raw_payload, dict) and raw_payload.get("closeTime"):
                    halt_ts = parse_utc(raw_payload["closeTime"])
                    halt_source = "recorded_intents"
                    break
                fallback_ts = intent.get("updated_at") or intent.get("created_at")
                if fallback_ts:
                    halt_ts = parse_utc(fallback_ts)
                    halt_source = "recorded_intents"
                    break
        if halt_ts is None and recorded_signal_ts is not None:
            halt_ts = recorded_signal_ts
            halt_source = "trade_metadata"

    is_manual = recorded_exit_reason == "manual_close"
    is_halted_settlement = recorded_exit_reason == "cash_settled" and (
        halt_ts is not None or bool(pending_exit)
    )

    pos_result, pos_events = replay_position(
        fly=fly,
        entry_debit=entry_debit,
        entry_fill_ts=entry_ts,
        filled_qty=filled_qty,
        observations=raw_stream,
        config=config,
        profile=evidence.profile,
        arming_policy=scen.arming_policy,
        monitor_start_delay_s=delay_s,
        exit_executor=None,
        official_close=evidence.official_close if (not is_manual) else None,
        allow_halted_settlement=(
            is_halted_settlement and stream_label == "live_monitoring_leg_quotes"
        ),
        halt_ts=halt_ts if stream_label == "live_monitoring_leg_quotes" else None,
        restart_ts=restart_ts,
        stop_at_first_signal=True,
        selection_conditioned=True,
    )

    for idx, pe in enumerate(pos_events, start=1):
        events.append(
            _event_from_dict(
                pe,
                session_key=sk,
                mode=mode,
                scenario_id=scen.scenario_id,
                idx=idx,
                prefix="rec_pos",
                default_source=stream_label,
            )
        )

    # Post-evaluation comparison against recorded signals and broker dispositions
    if is_manual:
        if pos_result.first_signal_ts is not None:
            discrepancies.append(
                f"computed signal {pos_result.first_signal_reason} at "
                f"{pos_result.first_signal_ts.isoformat()} prior to manual_close"
            )
        if recorded_exit_ts is not None:
            events.append(
                ReplayEvent(
                    session_key=sk,
                    mode=mode,
                    scenario_id=scen.scenario_id,
                    source="operator_intervention",
                    event_id="rec_manual_0001",
                    decision_ts_utc=recorded_exit_ts,
                    receipt_ts_utc=recorded_exit_ts,
                    ts_precision_s=1.0,
                    category=evidence.category,
                    stage="intervention",
                    side="EXIT",
                    status="manual_close",
                    hypothetical=False,
                    selection_conditioned=True,
                    details={
                        "exit_price": recorded_exit_price,
                        "computed_bot_signal_before_manual": pos_result.first_signal_reason,
                    },
                )
            )
    elif is_halted_settlement:
        if recorded_signal_ts is not None and pos_result.first_signal_ts is None:
            coverage_notes.append(
                f"trigger_poll_omitted_from_monitoring_leg_quotes:{recorded_signal_ts.isoformat()}"
            )
            discrepancies.append(
                "monitoring_leg_quotes ended before recorded pending_exit trigger "
                f"({recorded_signal_reason} @ {recorded_signal_ts.isoformat()})"
            )
        if halt_ts is not None:
            events.append(
                ReplayEvent(
                    session_key=sk,
                    mode=mode,
                    scenario_id=scen.scenario_id,
                    source=halt_source,
                    event_id="rec_halt_0001",
                    decision_ts_utc=halt_ts,
                    receipt_ts_utc=halt_ts,
                    ts_precision_s=1e-6,
                    category=evidence.category,
                    stage="halt",
                    side="EXIT",
                    status="halted",
                    hypothetical=False,
                    selection_conditioned=True,
                    details={
                        "recorded_signal_reason": recorded_signal_reason,
                        "recorded_signal_ts": (
                            recorded_signal_ts.isoformat() if recorded_signal_ts else None
                        ),
                    },
                )
            )
    else:
        if pos_result.first_signal_reason != recorded_exit_reason:
            discrepancies.append(
                f"signal_reason_mismatch:computed={pos_result.first_signal_reason}"
                f" vs recorded={recorded_exit_reason}"
            )
        elif (
            recorded_signal_ts is not None
            and pos_result.first_signal_ts is not None
            and abs((pos_result.first_signal_ts - recorded_signal_ts).total_seconds()) > 1.0
        ):
            sig_diff_s = (pos_result.first_signal_ts - recorded_signal_ts).total_seconds()
            discrepancies.append(f"signal_ts_diff_s={sig_diff_s:.3f}")

    # Emit actual broker order events (intents)
    for idx, intent in enumerate(evidence.intents, start=1):
        created_raw = intent.get("created_at") or intent.get("updated_at")
        if created_raw:
            intent_ts = parse_utc(created_raw)
            raw_status = (
                intent.get("last_broker_status") or intent.get("status") or "unknown"
            )
            events.append(
                ReplayEvent(
                    session_key=sk,
                    mode=mode,
                    scenario_id=scen.scenario_id,
                    source="recorded_intents",
                    event_id=f"rec_intent_{idx:04d}",
                    decision_ts_utc=intent_ts,
                    receipt_ts_utc=intent_ts,
                    ts_precision_s=1e-6,
                    category=evidence.category,
                    stage="execution",
                    side=intent.get("side"),
                    status=str(raw_status).lower(),
                    hypothetical=False,
                    selection_conditioned=True,
                    details={
                        "limit_price": intent.get("limit_price"),
                        "intent_status": intent.get("status"),
                        "last_broker_status": intent.get("last_broker_status"),
                    },
                )
            )

    # Reconcile posted broker cash separately
    cash_ledger, acct_diag = reconcile_posted_cash(
        fly=fly,
        trade_row=trade,
        transactions=evidence.transactions,
        daily_risk_state=evidence.daily_risk_state,
    )
    if cash_ledger.fee_status != "confirmed":
        discrepancies.append(f"cash_reconciliation_unconfirmed:{cash_ledger.fee_status}")

    cash_ts = recorded_exit_ts or entry_ts
    events.append(
        ReplayEvent(
            session_key=sk,
            mode=mode,
            scenario_id=scen.scenario_id,
            source="posted_transactions",
            event_id="rec_cash_0001",
            decision_ts_utc=cash_ts,
            receipt_ts_utc=cash_ts,
            ts_precision_s=1.0,
            category=evidence.category,
            stage="accounting",
            side=None,
            status=cash_ledger.fee_status,
            hypothetical=False,
            selection_conditioned=True,
            details={
                "gross_pnl_usd": cash_ledger.gross_pnl_usd,
                "fees_usd": cash_ledger.fees_usd,
                "net_pnl_usd": cash_ledger.net_pnl_usd,
                "residual_usd": cash_ledger.residual_usd,
            },
        )
    )

    # Post-exit counterfactual check for manual closes (metadata only)
    post_exit_cf: dict[str, Any] | None = None
    if is_manual and evidence.post_exit_stream:
        combined = _merge_streams(evidence.monitoring_stream, evidence.post_exit_stream)
        cf_res, _ = replay_position(
            fly=fly,
            entry_debit=entry_debit,
            entry_fill_ts=entry_ts,
            filled_qty=filled_qty,
            observations=combined,
            config=config,
            profile=evidence.profile,
            arming_policy=scen.arming_policy,
            monitor_start_delay_s=delay_s,
            exit_executor=None,
            official_close=evidence.official_close,
            stop_at_first_signal=True,
            selection_conditioned=True,
        )
        post_exit_cf = {
            "first_signal_reason": cf_res.first_signal_reason,
            "first_signal_ts": (
                cf_res.first_signal_ts.isoformat() if cf_res.first_signal_ts else None
            ),
            "first_signal_mark": cf_res.first_signal_mark,
            "peak_value": cf_res.peak_value,
        }

    if is_halted_settlement:
        outcome_status: OutcomeStatus = "settled"
    elif recorded_exit_ts is not None:
        outcome_status = "closed"
    else:
        outcome_status = pos_result.status

    return SessionReplayResult(
        session_key=sk,
        mode=mode,
        scenario_id=scen.scenario_id,
        category=evidence.category,
        outcome_status=outcome_status,
        traded=True,
        fly=fly,
        entry_ts=entry_ts,
        entry_price=entry_debit,
        exit_ts=recorded_exit_ts,
        exit_price=recorded_exit_price,
        exit_reason=recorded_exit_reason,
        cash_ledger=cash_ledger,
        position_result=pos_result,
        events=_sorted_events(events),
        discrepancies=tuple(discrepancies),
        coverage_notes=tuple(coverage_notes),
        metadata={
            "stream_used": stream_label,
            "computed_signal_reason": pos_result.first_signal_reason,
            "computed_signal_ts": (
                pos_result.first_signal_ts.isoformat() if pos_result.first_signal_ts else None
            ),
            "computed_signal_mark": pos_result.first_signal_mark,
            "computed_peak": pos_result.peak_value,
            "ever_in_profit": pos_result.ever_in_profit,
            "evaluated_obs_count": pos_result.evaluated_obs_count,
            "excluded_pre_entry_count": pos_result.excluded_pre_entry_count,
            "excluded_delay_count": pos_result.excluded_delay_count,
            "accounting_diagnostics": acct_diag,
            "post_exit_counterfactual": post_exit_cf,
        },
    )


def _merge_streams(
    first: Sequence[FlyQuoteSnapshot],
    second: Sequence[FlyQuoteSnapshot],
) -> tuple[FlyQuoteSnapshot, ...]:
    by_ts: dict[dt.datetime, FlyQuoteSnapshot] = {}
    for s in first:
        by_ts[s.receipt_ts] = s
    for s in second:
        by_ts.setdefault(s.receipt_ts, s)
    return tuple(by_ts[ts] for ts in sorted(by_ts))


def run_independent_simulation(
    sim_input: SimulationInput,
    config: AppConfig,
    scenario: ScenarioConfig | None = None,
    *,
    entry_basis_override: float | None = None,
) -> SessionReplayResult:
    """Mode 2: strictly causal simulation using only market observations and session profile.

    Never reads live outcomes, live selected symbols, live fills, or recorded exit signals.
    """
    scen = scenario or ScenarioConfig()
    sk = sim_input.session_key
    mode: ReplayMode = "independent_simulation"
    session_date = dt.date.fromisoformat(sk)
    events: list[ReplayEvent] = []
    coverage_notes = list(sim_input.coverage_notes)
    discrepancies: list[str] = []

    prev_close, prev_close_err = resolve_prev_close(
        session_date,
        sim_input.prev_close_bars,
        scen.prev_close_policy,
    )
    if prev_close is None or sim_input.daily_open is None:
        reason = prev_close_err or "missing_daily_open"
        fallback_ts = et_datetime(session_date, dt.time(10, 0))
        events.append(
            ReplayEvent(
                session_key=sk,
                mode=mode,
                scenario_id=scen.scenario_id,
                source="simulation_prerequisites",
                event_id="sim_prereq_0001",
                decision_ts_utc=fallback_ts,
                ts_precision_s=1e-6,
                category="independent_simulation",
                stage="entry",
                side="ENTRY",
                status="skipped_prerequisites",
                hypothetical=True,
                selection_conditioned=False,
                details={"reason": reason},
            )
        )
        return SessionReplayResult(
            session_key=sk,
            mode=mode,
            scenario_id=scen.scenario_id,
            category="independent_simulation",
            outcome_status="confirmed_no_entry" if prev_close_err else "unknown",
            traded=False,
            fly=None,
            entry_ts=None,
            entry_price=None,
            exit_ts=None,
            exit_price=None,
            exit_reason=reason,
            cash_ledger=CashLedger(
                gross_pnl_usd=0.0 if prev_close_err else None,
                fees_usd=0.0 if prev_close_err else None,
                net_pnl_usd=0.0 if prev_close_err else None,
                fee_status="none" if prev_close_err else "unavailable",
                hypothetical=True,
                notes=(reason,),
            ),
            events=_sorted_events(events),
            discrepancies=(reason,),
            coverage_notes=tuple(coverage_notes),
        )

    if not sim_input.chain_snapshots:
        fallback_ts = et_datetime(session_date, dt.time(10, 0))
        return SessionReplayResult(
            session_key=sk,
            mode=mode,
            scenario_id=scen.scenario_id,
            category="independent_simulation",
            outcome_status="unknown",
            traded=False,
            fly=None,
            entry_ts=None,
            entry_price=None,
            exit_ts=None,
            exit_price=None,
            exit_reason="no_chain_snapshots",
            cash_ledger=CashLedger(
                gross_pnl_usd=None,
                fees_usd=None,
                net_pnl_usd=None,
                fee_status="unavailable",
                hypothetical=True,
                notes=("no_chain_snapshots",),
            ),
            events=(
                ReplayEvent(
                    session_key=sk,
                    mode=mode,
                    scenario_id=scen.scenario_id,
                    source="simulation_prerequisites",
                    event_id="sim_nodata_0001",
                    decision_ts_utc=fallback_ts,
                    ts_precision_s=1e-6,
                    category="independent_simulation",
                    stage="coverage",
                    side=None,
                    status="no_chain_snapshots",
                    hypothetical=True,
                    selection_conditioned=False,
                ),
            ),
            coverage_notes=tuple(coverage_notes),
        )

    entry_lifecycle, entry_events = simulate_entry_lifecycle(
        snapshots=sim_input.chain_snapshots,
        prev_close=prev_close,
        daily_open=sim_input.daily_open,
        config=config,
        profile=sim_input.profile,
        availability_policy=scen.availability_policy,
        entry_policy_mode=scen.entry_policy_mode,
        enforce_live_debit_cap=scen.enforce_live_debit_cap,
        fill_policy=scen.fill_policy,
        allow_submit_quote_immediate_fill=scen.allow_submit_quote_immediate_fill,
        max_cycles_when_exhausted=scen.max_entry_cycles_when_exhausted,
    )

    for idx, ev in enumerate(entry_events, start=1):
        events.append(
            _event_from_dict(
                ev,
                session_key=sk,
                mode=mode,
                scenario_id=scen.scenario_id,
                idx=idx,
                prefix="sim_entry",
                default_source="chain_snapshots",
            )
        )

    coverage_notes.extend(entry_lifecycle.coverage_notes)

    if (
        entry_lifecycle.status != "filled"
        or entry_lifecycle.fly is None
        or entry_lifecycle.fill_price is None
        or entry_lifecycle.fill_ts is None
    ):
        status_map: dict[str, OutcomeStatus] = {
            "blocked_debit_cap": "confirmed_no_entry",
            "no_candidates": "confirmed_no_entry",
            "window_closed": "confirmed_no_entry",
            "blocked_unpriceable": "blocked",
            "unfilled_observed_no_cross": "unfilled",
            "unfilled_inadequate_coverage": "unknown",
            "invalid_market_data": "unknown",
            "halted": "canceled",
        }
        outcome_status = status_map.get(entry_lifecycle.status, "unknown")
        # Only confirmed non-entries and observed non-crossing expirations have true $0.00 P&L.
        if outcome_status in ("confirmed_no_entry", "unfilled"):
            ledger = CashLedger(
                gross_pnl_usd=0.0,
                fees_usd=0.0,
                net_pnl_usd=0.0,
                fee_status="none",
                hypothetical=True,
                notes=(f"no_entry_fill:{entry_lifecycle.status}",),
            )
        else:
            ledger = CashLedger(
                gross_pnl_usd=None,
                fees_usd=None,
                net_pnl_usd=None,
                fee_status="unavailable",
                hypothetical=True,
                notes=(f"unresolved_{outcome_status}:{entry_lifecycle.status}",),
            )
        return SessionReplayResult(
            session_key=sk,
            mode=mode,
            scenario_id=scen.scenario_id,
            category="independent_simulation",
            outcome_status=outcome_status,
            traded=False,
            fly=entry_lifecycle.fly,
            entry_ts=None,
            entry_price=None,
            exit_ts=None,
            exit_price=None,
            exit_reason=entry_lifecycle.status,
            cash_ledger=ledger,
            entry_lifecycle=entry_lifecycle,
            events=_sorted_events(events),
            discrepancies=tuple(discrepancies),
            coverage_notes=tuple(coverage_notes),
            metadata={"prev_close": prev_close, "daily_open": sim_input.daily_open},
        )

    selected_fly = entry_lifecycle.fly
    selection_conditioned = False
    if (
        scen.allow_selection_conditioned_held_stream
        and selected_fly.symbols in sim_input.optional_held_streams
    ):
        raw_held_stream = sim_input.optional_held_streams[selected_fly.symbols]
        selection_conditioned = True
        coverage_notes.append("selection_conditioned_held_stream_used")
    else:
        raw_held_stream = _build_chain_fly_stream(
            fly=selected_fly,
            chain_snapshots=sim_input.chain_snapshots,
            availability_policy=scen.availability_policy,
            selection_conditioned=False,
            max_age_s=float(config.entry.max_chain_snapshot_age_seconds),
        )

    if scen.monitor_cadence == "downsample_1m_le":
        monitor_stream = downsample_fly_stream(
            raw_held_stream,
            "le_minute",
            max_age_s=float(config.entry.max_chain_snapshot_age_seconds),
        )
    elif scen.monitor_cadence == "downsample_1m_first":
        monitor_stream = downsample_fly_stream(raw_held_stream, "first_in_minute")
    else:
        monitor_stream = raw_held_stream

    delay_s = sim_input.profile.monitor_start_delay_s if scen.apply_finding11_delay else 0.0
    effective_entry_debit = (
        float(entry_basis_override)
        if entry_basis_override is not None
        else float(entry_lifecycle.fill_price)
    )

    def _exit_executor(
        fly: FlySpec,
        signal_ts: dt.datetime,
        signal_mark: float,
        signal_quote: FlyQuoteSnapshot,
        subsequent_quotes: Sequence[FlyQuoteSnapshot],
        remaining_qty: int,
    ) -> OrderLifecycleResult:
        return simulate_exit_lifecycle(
            fly=fly,
            signal_ts=signal_ts,
            signal_mark=signal_mark,
            signal_quote=signal_quote,
            subsequent_quotes=subsequent_quotes,
            profile=sim_input.profile,
            fill_policy=scen.fill_policy,
            quantity=remaining_qty,
            allow_submit_quote_immediate_fill=scen.allow_submit_quote_immediate_fill,
        )

    pos_result, pos_events = replay_position(
        fly=selected_fly,
        entry_debit=effective_entry_debit,
        entry_fill_ts=entry_lifecycle.fill_ts,
        filled_qty=entry_lifecycle.filled_qty,
        observations=monitor_stream,
        config=config,
        profile=sim_input.profile,
        arming_policy=scen.arming_policy,
        monitor_start_delay_s=delay_s,
        exit_executor=_exit_executor,
        official_close=sim_input.official_close,
        allow_halted_settlement=False,
        stop_at_first_signal=True,
        selection_conditioned=selection_conditioned,
        execution_observations=raw_held_stream,
        max_obs_age_s=float(config.entry.max_chain_snapshot_age_seconds),
    )

    for idx, pe in enumerate(pos_events, start=1):
        events.append(
            _event_from_dict(
                pe,
                session_key=sk,
                mode=mode,
                scenario_id=scen.scenario_id,
                idx=idx,
                prefix="sim_pos",
                default_source="held_stream",
            )
        )

    coverage_notes.extend(pos_result.coverage_notes)

    if pos_result.status == "settled":
        final_exit_price = pos_result.settlement_value
        final_exit_ts = pos_result.exit_fill_ts
        final_exit_reason = "cash_settled"
    elif pos_result.status == "closed":
        final_exit_price = pos_result.exit_fill_price
        final_exit_ts = pos_result.exit_fill_ts
        final_exit_reason = pos_result.exit_reason
    else:
        final_exit_price = None
        final_exit_ts = None
        final_exit_reason = pos_result.exit_reason

    ledger = book_simulated_cash(
        fly=selected_fly,
        entry_fill_price=effective_entry_debit,
        exit_fill_price=final_exit_price,
        exit_reason=final_exit_reason,
        outcome_status=pos_result.status,
        filled_qty=entry_lifecycle.filled_qty,
        commission_per_contract=sim_input.profile.commission_per_contract,
        hypothetical=True,
        exit_tranches=pos_result.exit_fills,
    )

    close_utc = dt.datetime.combine(
        session_date, sim_input.profile.market_close_et, tzinfo=EASTERN
    ).astimezone(dt.timezone.utc)
    if final_exit_ts is not None:
        acct_ts = final_exit_ts
        acct_receipt_ts = final_exit_ts
        acct_details: dict[str, Any] = {
            "gross_pnl_usd": ledger.gross_pnl_usd,
            "fees_usd": ledger.fees_usd,
            "net_pnl_usd": ledger.net_pnl_usd,
            "outcome_status": pos_result.status,
        }
    else:
        prior_receipts = [
            e.receipt_ts_utc or e.decision_ts_utc
            for e in events
            if e.stage != "coverage"
        ]
        last_receipt = max(prior_receipts) if prior_receipts else entry_lifecycle.fill_ts
        acct_ts = close_utc if close_utc >= last_receipt else last_receipt
        acct_receipt_ts = min(last_receipt, acct_ts)
        acct_details = {
            "gross_pnl_usd": ledger.gross_pnl_usd,
            "fees_usd": ledger.fees_usd,
            "net_pnl_usd": ledger.net_pnl_usd,
            "outcome_status": pos_result.status,
            "evidence_cutoff_basis": "session_close_et",
            "last_observed_ts_utc": acct_receipt_ts.isoformat(),
        }
    events.append(
        ReplayEvent(
            session_key=sk,
            mode=mode,
            scenario_id=scen.scenario_id,
            source="simulated_accounting",
            event_id="sim_cash_0001",
            decision_ts_utc=acct_ts,
            receipt_ts_utc=acct_receipt_ts,
            ts_precision_s=1e-6,
            category="independent_simulation",
            stage="accounting",
            side=None,
            status=ledger.fee_status,
            hypothetical=True,
            selection_conditioned=selection_conditioned,
            details=acct_details,
        )
    )

    return SessionReplayResult(
        session_key=sk,
        mode=mode,
        scenario_id=scen.scenario_id,
        category="independent_simulation",
        outcome_status=pos_result.status,
        traded=True,
        fly=selected_fly,
        entry_ts=entry_lifecycle.fill_ts,
        entry_price=effective_entry_debit,
        exit_ts=final_exit_ts,
        exit_price=final_exit_price,
        exit_reason=final_exit_reason,
        cash_ledger=ledger,
        entry_lifecycle=entry_lifecycle,
        position_result=pos_result,
        events=_sorted_events(events),
        discrepancies=tuple(discrepancies),
        coverage_notes=tuple(coverage_notes),
        metadata={
            "prev_close": prev_close,
            "daily_open": sim_input.daily_open,
            "selection_conditioned": selection_conditioned,
            "first_signal_reason": pos_result.first_signal_reason,
            "first_signal_ts": (
                pos_result.first_signal_ts.isoformat() if pos_result.first_signal_ts else None
            ),
            "peak_value": pos_result.peak_value,
            "ever_in_profit": pos_result.ever_in_profit,
        },
    )
