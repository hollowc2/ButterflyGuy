"""Causal quote-based order-walk execution simulation for entry and exit."""

from __future__ import annotations

import dataclasses
import datetime as dt
import statistics
from bisect import bisect_left
from collections import deque
from collections.abc import Sequence
from typing import Any, Literal
from zoneinfo import ZoneInfo

from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.entry_pricing import round_credit_limit
from butterfly_guy.core.exit_pricing import exit_limit
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.research.fill_aware.models import (
    PRICE_EPS,
    AvailabilityPolicy,
    ChainSnapshot,
    EntryPolicyMode,
    FillPolicy,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    OrderLifecycleResult,
    OrderStepRecord,
    SessionProfile,
)
from butterfly_guy.research.fill_aware.selection import (
    EntryEvaluation,
    evaluate_entry_snapshot,
    in_entry_window,
)
from butterfly_guy.research.fill_aware.timing import (
    build_fly_quote_snapshot,
    resolve_ambiguous_fly_quotes,
    select_causal_chain_snapshots,
)

_DATA_INVALID_BLOCK_REASONS: frozenset[str] = frozenset(
    {
        "vix_future_observation",
        "vix_stale",
        "vix_unavailable",
        "future_chain_snapshot",
        "stale_chain_snapshot",
        "future_leg_quotes",
        "stale_leg_quotes",
        "duplicate_leg_quotes",
        "invalid_leg_quotes",
        "empty_chain",
    }
)


def _snapshot_available_ts(
    snapshot: ChainSnapshot,
    availability_policy: AvailabilityPolicy,
) -> dt.datetime:
    if availability_policy == "recorded_snapshot_ts":
        return snapshot.snapshot_ts
    return snapshot.receipt_ts


def _fly_quote_from_chain(
    fly: FlySpec,
    snapshot: ChainSnapshot,
    available_ts: dt.datetime,
    *,
    match_symbols: bool = True,
    decision_ts: dt.datetime | None = None,
    max_age_s: float | None = None,
    enforce_causal_receipt: bool = True,
) -> FlyQuoteSnapshot | None:
    """Extract a validated ``FlyQuoteSnapshot`` for *fly* from *snapshot*, or None if missing."""
    expected = {
        fly.lower_strike: fly.lower_symbol,
        fly.center_strike: fly.center_symbol,
        fly.upper_strike: fly.upper_symbol,
    }
    matched_legs: list[LegQuote] = []
    seen_strikes: set[float] = set()
    for leg in snapshot.quotes:
        if leg.option_type != fly.direction or leg.expiration != fly.expiration:
            continue
        matched_strike: float | None = None
        for strike_k in expected:
            if abs(leg.strike - strike_k) <= PRICE_EPS:
                matched_strike = strike_k
                break
        if matched_strike is None:
            continue
        if match_symbols:
            expected_symbol = expected[matched_strike]
            if not expected_symbol or leg.symbol != expected_symbol:
                continue
        seen_strikes.add(matched_strike)
        matched_legs.append(leg)

    if len(seen_strikes) < len(expected):
        return None

    dec_ref = (
        decision_ts or available_ts
        if enforce_causal_receipt
        else max(decision_ts or available_ts, snapshot.receipt_ts)
    )
    snap_receipt = available_ts if enforce_causal_receipt else snapshot.receipt_ts
    built = build_fly_quote_snapshot(
        fly,
        matched_legs,
        receipt_ts=snap_receipt,
        snapshot_ts=snapshot.snapshot_ts,
        event_ts=snapshot.event_ts if enforce_causal_receipt else snapshot.snapshot_ts,
        source=snapshot.source,
        spot_price=snapshot.spot_price,
        decision_ts=dec_ref,
        max_age_s=max_age_s,
        enforce_symbols=match_symbols,
        selection_conditioned=False,
    )
    if not enforce_causal_receipt and built.receipt_ts != available_ts:
        built = dataclasses.replace(built, receipt_ts=available_ts)
    return built


def evaluate_step_fill(
    side: Literal["ENTRY", "EXIT"],
    limit_price: float,
    submit_quote: FlyQuoteSnapshot | None,
    working_quotes: Sequence[FlyQuoteSnapshot],
    *,
    fill_policy: FillPolicy,
    underlying: str = "SPX",
    allow_submit_quote_immediate_fill: bool = True,
    submitted_ts: dt.datetime | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate whether an order step fills from causal quotes."""
    negative_composite_bid_observed = False
    ordered_working = resolve_ambiguous_fly_quotes(working_quotes)
    valid_working = [
        q
        for q in ordered_working
        if q.is_valid and q.has_bid_ask and not q.composite_crossed
    ]
    intra_window_obs_count = len(valid_working)

    candidates_to_check: list[tuple[str, FlyQuoteSnapshot]] = []
    if allow_submit_quote_immediate_fill and submit_quote is not None:
        candidates_to_check.append(("submit_quote", submit_quote))
    elif (
        submit_quote is not None
        and submit_quote.has_bid_ask
        and submit_quote.composite_bid < -PRICE_EPS
    ):
        negative_composite_bid_observed = True

    for q in ordered_working:
        candidates_to_check.append(("intra_window", q))

    for origin, q in candidates_to_check:
        if q.has_bid_ask and q.composite_bid < -PRICE_EPS:
            negative_composite_bid_observed = True
            if side == "EXIT":
                continue

        if not q.is_valid or not q.has_bid_ask or q.composite_crossed:
            continue

        if side == "ENTRY":
            fill_ts = max(submitted_ts, q.receipt_ts) if submitted_ts is not None else q.receipt_ts
            touch_hit = q.composite_ask <= limit_price + PRICE_EPS
            if touch_hit:
                return {
                    "filled": True,
                    "fill_price": limit_price,
                    "fill_ts": fill_ts,
                    "fill_basis": f"{origin}_touch",
                    "fill_quote": q,
                    "coverage_status": "sufficient",
                    "intra_window_obs_count": intra_window_obs_count,
                    "negative_composite_bid_observed": negative_composite_bid_observed,
                    "hypothetical": True,
                }
            if (
                fill_policy == "mid_cross_deterministic"
                and q.composite_mid <= limit_price + PRICE_EPS
            ):
                return {
                    "filled": True,
                    "fill_price": limit_price,
                    "fill_ts": fill_ts,
                    "fill_basis": f"{origin}_mid",
                    "fill_quote": q,
                    "coverage_status": "sufficient",
                    "intra_window_obs_count": intra_window_obs_count,
                    "negative_composite_bid_observed": negative_composite_bid_observed,
                    "hypothetical": True,
                }
        else:
            # Never fill an EXIT against a negative composite bid (and never turn it into $0).
            if q.composite_bid < -PRICE_EPS:
                negative_composite_bid_observed = True
                continue
            fill_ts = max(submitted_ts, q.receipt_ts) if submitted_ts is not None else q.receipt_ts
            touch_hit = q.composite_bid > PRICE_EPS and q.composite_bid >= limit_price - PRICE_EPS
            if touch_hit:
                return {
                    "filled": True,
                    "fill_price": limit_price,
                    "fill_ts": fill_ts,
                    "fill_basis": f"{origin}_touch",
                    "fill_quote": q,
                    "coverage_status": "sufficient",
                    "intra_window_obs_count": intra_window_obs_count,
                    "negative_composite_bid_observed": negative_composite_bid_observed,
                    "hypothetical": True,
                }
            if (
                fill_policy == "mid_cross_deterministic"
                and q.composite_bid >= -PRICE_EPS
                and round_credit_limit(q.composite_mid, underlying) >= limit_price - PRICE_EPS
            ):
                return {
                    "filled": True,
                    "fill_price": limit_price,
                    "fill_ts": fill_ts,
                    "fill_basis": f"{origin}_mid",
                    "fill_quote": q,
                    "coverage_status": "sufficient",
                    "intra_window_obs_count": intra_window_obs_count,
                    "negative_composite_bid_observed": negative_composite_bid_observed,
                    "hypothetical": True,
                }

    if intra_window_obs_count == 0:
        valid_submit = (
            submit_quote is not None
            and submit_quote.is_valid
            and submit_quote.has_bid_ask
            and not submit_quote.composite_crossed
        )
        coverage_status: Literal["sufficient", "inadequate_coverage", "submit_quote_only"] = (
            "submit_quote_only" if valid_submit else "inadequate_coverage"
        )
    else:
        coverage_status = "sufficient"

    return {
        "filled": False,
        "fill_price": None,
        "fill_ts": None,
        "fill_basis": "unfilled",
        "fill_quote": None,
        "coverage_status": coverage_status,
        "intra_window_obs_count": intra_window_obs_count,
        "negative_composite_bid_observed": negative_composite_bid_observed,
        "hypothetical": True,
    }


def _make_decision_event(
    *,
    avail_ts: dt.datetime,
    snapshot: ChainSnapshot,
    category: str,
    stage: Literal["entry", "execution"],
    status: str,
    cycle: int,
    step: int,
    rule: str,
    evaluation: EntryEvaluation,
    extra_details: dict[str, Any] | None = None,
    quote_override: FlyQuoteSnapshot | None = None,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "cycle": cycle,
        "step": step,
        "rule": rule,
        "direction": evaluation.direction,
        "spot": evaluation.spot_price,
        "vix": evaluation.vix_price,
        "block_reason": evaluation.block_reason,
        "limit_price": evaluation.limit_price,
        "unconstrained_limit": evaluation.unconstrained_limit,
        "max_entry_price": evaluation.max_entry_price,
    }
    if evaluation.fly is not None:
        details["wing_width"] = evaluation.fly.wing_width
        details["center_strike"] = evaluation.fly.center_strike
        details["strikes"] = evaluation.fly.strikes_label
        details["symbols"] = list(evaluation.fly.symbols)
    if evaluation.candidate is not None:
        details["mark"] = evaluation.candidate.cost
        details["ask"] = evaluation.candidate.ask
        details["reward_risk"] = evaluation.candidate.reward_risk
    if extra_details:
        details.update(extra_details)

    snap_ts_out = quote_override.snapshot_ts if quote_override is not None else snapshot.snapshot_ts
    rec_ts_out = quote_override.receipt_ts if quote_override is not None else snapshot.receipt_ts
    ev_ts_out = quote_override.event_ts if quote_override is not None else snapshot.event_ts
    src_out = quote_override.source if quote_override is not None else snapshot.source

    return {
        "decision_ts_utc": avail_ts,
        "snapshot_ts_utc": snap_ts_out,
        "receipt_ts_utc": rec_ts_out,
        "event_ts_utc": ev_ts_out,
        "source": src_out,
        "category": category,
        "stage": stage,
        "side": "ENTRY",
        "status": status,
        "hypothetical": True,
        "selection_conditioned": False,
        "details": details,
    }


def simulate_entry_lifecycle(
    *,
    snapshots: Sequence[ChainSnapshot],
    prev_close: float,
    daily_open: float,
    config: AppConfig,
    profile: SessionProfile,
    availability_policy: AvailabilityPolicy,
    entry_policy_mode: EntryPolicyMode,
    enforce_live_debit_cap: bool,
    fill_policy: FillPolicy,
    allow_submit_quote_immediate_fill: bool = True,
    max_cycles_when_exhausted: int | None = None,
) -> tuple[OrderLifecycleResult, list[dict[str, Any]]]:
    """Simulate the causal entry selection and order-walk lifecycle inside the entry window."""
    entry_rule: Literal["ask", "mid_walk"] = (
        profile.entry_pricing if entry_policy_mode == "session_profile" else entry_policy_mode
    )
    session_date = dt.date.fromisoformat(profile.session_key)
    zone = ZoneInfo(profile.entry_timezone)
    close_utc = dt.datetime.combine(
        session_date, profile.market_close_et, tzinfo=EASTERN
    ).astimezone(dt.timezone.utc)
    window_end = min(
        dt.datetime.combine(
            session_date,
            dt.time.fromisoformat(profile.entry_end_time),
            tzinfo=zone,
        ).astimezone(dt.timezone.utc),
        close_utc,
    )
    max_quote_age_s = float(config.entry.max_chain_snapshot_age_seconds)
    enforce_causal_receipt = availability_policy != "recorded_snapshot_ts"

    # A tied snapshot and receipt time offers no causal way to pick a revision.
    # Retain an empty observation for conflicts so the clock still sees the gap.
    unique: dict[tuple[dt.datetime, dt.datetime], ChainSnapshot] = {}
    for snap in snapshots:
        key = (snap.snapshot_ts, snap.receipt_ts)
        previous = unique.setdefault(key, snap)
        if previous != snap:
            unique[key] = dataclasses.replace(previous, quotes=())
    snapshots = tuple(unique.values())

    in_window: list[tuple[dt.datetime, ChainSnapshot]] = []
    if availability_policy == "fixed_clock_causal":
        clock_ticks = sorted(
            {snap.snapshot_ts for snap in snapshots if in_entry_window(snap.snapshot_ts, profile)}
        )
        for tick_ts in clock_ticks:
            visible = select_causal_chain_snapshots(snapshots, tick_ts, "fixed_clock_causal")
            if visible is not None:
                in_window.append((tick_ts, visible))
    else:
        for snap in snapshots:
            avail_ts = _snapshot_available_ts(snap, availability_policy)
            if in_entry_window(avail_ts, profile):
                in_window.append((avail_ts, snap))
        in_window.sort(key=lambda item: (item[0], item[1].snapshot_ts))

    quote_stream: list[tuple[dt.datetime, ChainSnapshot]] = sorted(
        [(_snapshot_available_ts(s, availability_policy), s) for s in snapshots],
        key=lambda item: (item[0], item[1].snapshot_ts),
    )
    quote_times = [item[0] for item in quote_stream]

    if not in_window:
        return (
            OrderLifecycleResult(
                side="ENTRY",
                fly=None,
                status="unfilled_inadequate_coverage",
                requested_qty=1,
                filled_qty=0,
                residual_qty=1,
                fill_price=None,
                fill_ts=None,
                signal_mark=None,
                hypothetical=True,
                fill_certainty="no_fill",
                steps=(),
                block_reason="no_chain_snapshots_in_entry_window",
                coverage_notes=("no_chain_snapshots_in_entry_window",),
            ),
            [],
        )

    avail_times = [item[0] for item in in_window]
    steps: list[OrderStepRecord] = []
    events: list[dict[str, Any]] = []

    submitted_steps = 0
    sufficient_obs_steps = 0
    blocked_debit_cap_count = 0
    blocked_unpriceable_count = 0
    valid_no_candidates_count = 0
    invalid_data_count = 0
    last_invalid_reason: str | None = None
    last_block_reason: str | None = None
    last_fly: FlySpec | None = None

    step_interval_s = (
        profile.entry_walk_interval_seconds
        if entry_rule == "mid_walk"
        else profile.retry_interval_seconds
    )
    cycle_idx = 0
    cursor_idx = 0

    while cursor_idx < len(in_window):
        if max_cycles_when_exhausted is not None and cycle_idx >= max_cycles_when_exhausted:
            break

        cycle_start_ts, _ = in_window[cursor_idx]
        if entry_rule == "mid_walk":
            cycle_deadline = min(
                window_end,
                cycle_start_ts + dt.timedelta(seconds=profile.entry_walk_timeout_seconds),
            )
            max_steps = max(
                profile.price_ladder_steps,
                profile.entry_walk_timeout_seconds // profile.entry_walk_interval_seconds,
            )
        else:
            cycle_deadline = window_end
            max_steps = profile.price_ladder_steps

        locked_fly: FlySpec | None = None
        step_idx = cursor_idx
        next_cycle_min_ts: dt.datetime | None = None

        for step in range(max_steps):
            if step_idx >= len(in_window):
                break
            submitted_ts, snap = in_window[step_idx]
            if submitted_ts >= cycle_deadline:
                next_cycle_min_ts = cycle_deadline
                break

            evaluation = evaluate_entry_snapshot(
                snapshot=snap,
                prev_close=prev_close,
                daily_open=daily_open,
                config=config,
                profile=profile,
                step=step,
                locked_fly=locked_fly,
                entry_rule_override=entry_rule,
                enforce_live_debit_cap=enforce_live_debit_cap,
                max_vix_age_s=float(config.entry.max_vix_age_seconds),
                max_quote_age_s=max_quote_age_s,
                decision_ts=submitted_ts,
                enforce_causal_receipt=enforce_causal_receipt,
            )
            if evaluation.fly is not None:
                last_fly = evaluation.fly

            if not evaluation.eligible:
                last_block_reason = evaluation.block_reason
                if evaluation.block_reason == "entry_blocked_live_debit_cap":
                    blocked_debit_cap_count += 1
                    assert evaluation.limit_price is not None
                    assert evaluation.unconstrained_limit is not None
                    assert evaluation.fly is not None
                    submit_avail_ts = (
                        snap.receipt_ts if enforce_causal_receipt else snap.snapshot_ts
                    )
                    submit_quote = _fly_quote_from_chain(
                        evaluation.fly,
                        snap,
                        submit_avail_ts,
                        match_symbols=all(evaluation.fly.symbols),
                        decision_ts=submitted_ts,
                        max_age_s=max_quote_age_s,
                        enforce_causal_receipt=enforce_causal_receipt,
                    )
                    steps.append(
                        OrderStepRecord(
                            step=step,
                            side="ENTRY",
                            rule=entry_rule,
                            submitted_ts=submitted_ts,
                            working_until_ts=submitted_ts,
                            limit_price=evaluation.limit_price,
                            unconstrained_limit=evaluation.unconstrained_limit,
                            requested_qty=1,
                            filled_qty=0,
                            residual_qty=1,
                            status="BLOCKED",
                            coverage_status=(
                                "submit_quote_only"
                                if submit_quote is not None and submit_quote.is_valid
                                else "inadequate_coverage"
                            ),
                            intra_window_obs_count=0,
                            submit_bid=(
                                submit_quote.composite_bid if submit_quote is not None else None
                            ),
                            submit_mark=(
                                submit_quote.composite_mark if submit_quote is not None else None
                            ),
                            submit_ask=(
                                submit_quote.composite_ask if submit_quote is not None else None
                            ),
                            negative_composite_bid_observed=(
                                submit_quote.negative_composite_bid
                                if submit_quote is not None
                                else False
                            ),
                            hypothetical=True,
                            evidence_basis="blocked_live_debit_cap",
                            notes="entry_blocked_live_debit_cap",
                        )
                    )
                    events.append(
                        _make_decision_event(
                            avail_ts=submitted_ts,
                            snapshot=snap,
                            category="entry_blocked_live_debit_cap",
                            stage="entry",
                            status="blocked",
                            cycle=cycle_idx,
                            step=step,
                            rule=entry_rule,
                            evaluation=evaluation,
                        )
                    )
                elif evaluation.block_reason == "entry_walk_fly_unpriceable":
                    blocked_unpriceable_count += 1
                    steps.append(
                        OrderStepRecord(
                            step=step,
                            side="ENTRY",
                            rule=entry_rule,
                            submitted_ts=submitted_ts,
                            working_until_ts=submitted_ts,
                            limit_price=0.0,
                            unconstrained_limit=0.0,
                            requested_qty=1,
                            filled_qty=0,
                            residual_qty=1,
                            status="BLOCKED",
                            coverage_status="inadequate_coverage",
                            intra_window_obs_count=0,
                            hypothetical=True,
                            evidence_basis="entry_walk_fly_unpriceable",
                            notes="entry_walk_fly_unpriceable",
                        )
                    )
                    events.append(
                        _make_decision_event(
                            avail_ts=submitted_ts,
                            snapshot=snap,
                            category="entry_walk_fly_unpriceable",
                            stage="entry",
                            status="blocked",
                            cycle=cycle_idx,
                            step=step,
                            rule=entry_rule,
                            evaluation=evaluation,
                        )
                    )
                else:
                    if evaluation.block_reason in _DATA_INVALID_BLOCK_REASONS:
                        invalid_data_count += 1
                        last_invalid_reason = evaluation.block_reason
                    else:
                        valid_no_candidates_count += 1
                    events.append(
                        _make_decision_event(
                            avail_ts=submitted_ts,
                            snapshot=snap,
                            category=evaluation.block_reason or "no_candidates",
                            stage="entry",
                            status="blocked",
                            cycle=cycle_idx,
                            step=step,
                            rule=entry_rule,
                            evaluation=evaluation,
                        )
                    )
                next_cycle_min_ts = submitted_ts + dt.timedelta(seconds=step_interval_s)
                break

            assert evaluation.fly is not None
            assert evaluation.candidate is not None
            assert evaluation.limit_price is not None
            assert evaluation.unconstrained_limit is not None

            if entry_rule == "mid_walk" and locked_fly is None:
                locked_fly = evaluation.fly

            active_fly = evaluation.fly
            working_until_ts = min(
                cycle_deadline,
                submitted_ts + dt.timedelta(seconds=step_interval_s),
            )
            submit_avail_ts = snap.receipt_ts if enforce_causal_receipt else snap.snapshot_ts
            submit_quote = _fly_quote_from_chain(
                active_fly,
                snap,
                submit_avail_ts,
                match_symbols=all(active_fly.symbols),
                decision_ts=submitted_ts,
                max_age_s=max_quote_age_s,
                enforce_causal_receipt=enforce_causal_receipt,
            )

            working_quotes: list[FlyQuoteSnapshot] = []
            w_idx = bisect_left(quote_times, submitted_ts)
            while w_idx < len(quote_stream):
                w_ts, w_snap = quote_stream[w_idx]
                if w_ts > working_until_ts:
                    break
                if w_ts > submitted_ts:
                    fq = _fly_quote_from_chain(
                        active_fly,
                        w_snap,
                        w_ts,
                        match_symbols=all(active_fly.symbols),
                        decision_ts=w_ts,
                        max_age_s=max_quote_age_s,
                        enforce_causal_receipt=enforce_causal_receipt,
                    )
                    if fq is not None:
                        working_quotes.append(fq)
                w_idx += 1

            quote_age_s = max(0.0, (submitted_ts - submit_avail_ts).total_seconds())
            step_allow_immediate = (
                allow_submit_quote_immediate_fill
                and quote_age_s <= profile.live_test_quote_max_age_seconds
            )
            fill_res = evaluate_step_fill(
                "ENTRY",
                evaluation.limit_price,
                submit_quote,
                working_quotes,
                fill_policy=fill_policy,
                underlying=profile.underlying,
                allow_submit_quote_immediate_fill=step_allow_immediate,
                submitted_ts=submitted_ts,
            )

            submitted_steps += 1
            if fill_res["intra_window_obs_count"] > 0:
                sufficient_obs_steps += 1

            step_status: Literal["FILLED", "CANCELED", "INADEQUATE_COVERAGE"]
            if fill_res["filled"]:
                step_status = "FILLED"
            elif fill_res["coverage_status"] == "inadequate_coverage":
                step_status = "INADEQUATE_COVERAGE"
            else:
                step_status = "CANCELED"

            steps.append(
                OrderStepRecord(
                    step=step,
                    side="ENTRY",
                    rule=entry_rule,
                    submitted_ts=submitted_ts,
                    working_until_ts=working_until_ts,
                    limit_price=evaluation.limit_price,
                    unconstrained_limit=evaluation.unconstrained_limit,
                    requested_qty=1,
                    filled_qty=1 if fill_res["filled"] else 0,
                    residual_qty=0 if fill_res["filled"] else 1,
                    status=step_status,
                    coverage_status=fill_res["coverage_status"],
                    intra_window_obs_count=fill_res["intra_window_obs_count"],
                    fill_ts=fill_res["fill_ts"],
                    fill_price=fill_res["fill_price"],
                    cancel_ts=None if fill_res["filled"] else working_until_ts,
                    submit_bid=submit_quote.composite_bid if submit_quote is not None else None,
                    submit_mark=submit_quote.composite_mark if submit_quote is not None else None,
                    submit_ask=submit_quote.composite_ask if submit_quote is not None else None,
                    negative_composite_bid_observed=fill_res["negative_composite_bid_observed"],
                    hypothetical=True,
                    evidence_basis=fill_res["fill_basis"],
                )
            )

            events.append(
                _make_decision_event(
                    avail_ts=submitted_ts,
                    snapshot=snap,
                    category="entry_step_submitted",
                    stage="execution",
                    status="submitted",
                    cycle=cycle_idx,
                    step=step,
                    rule=entry_rule,
                    evaluation=evaluation,
                    extra_details={
                        "working_until_ts": working_until_ts.isoformat(),
                        "submit_bid": (
                            submit_quote.composite_bid if submit_quote is not None else None
                        ),
                        "submit_mark": (
                            submit_quote.composite_mark if submit_quote is not None else None
                        ),
                        "submit_ask": (
                            submit_quote.composite_ask if submit_quote is not None else None
                        ),
                    },
                )
            )

            if fill_res["filled"]:
                events.append(
                    _make_decision_event(
                        avail_ts=fill_res["fill_ts"],
                        snapshot=snap,
                        category="entry_filled",
                        stage="execution",
                        status="filled",
                        cycle=cycle_idx,
                        step=step,
                        rule=entry_rule,
                        evaluation=evaluation,
                        extra_details={
                            "fill_price": fill_res["fill_price"],
                            "fill_basis": fill_res["fill_basis"],
                            "submitted_ts": submitted_ts.isoformat(),
                        },
                        quote_override=fill_res["fill_quote"],
                    )
                )
                return (
                    OrderLifecycleResult(
                        side="ENTRY",
                        fly=active_fly,
                        status="filled",
                        requested_qty=1,
                        filled_qty=1,
                        residual_qty=0,
                        fill_price=fill_res["fill_price"],
                        fill_ts=fill_res["fill_ts"],
                        signal_mark=(
                            submit_quote.composite_mark
                            if submit_quote is not None
                            else evaluation.candidate.cost
                        ),
                        hypothetical=True,
                        fill_certainty="modeled_not_observed",
                        steps=tuple(steps),
                    ),
                    events,
                )

            events.append(
                _make_decision_event(
                    avail_ts=working_until_ts,
                    snapshot=snap,
                    category="entry_step_unfilled",
                    stage="execution",
                    status=step_status.lower(),
                    cycle=cycle_idx,
                    step=step,
                    rule=entry_rule,
                    evaluation=evaluation,
                    extra_details={
                        "submitted_ts": submitted_ts.isoformat(),
                        "working_until_ts": working_until_ts.isoformat(),
                        "coverage_status": fill_res["coverage_status"],
                        "intra_window_obs_count": fill_res["intra_window_obs_count"],
                    },
                )
            )

            next_cycle_min_ts = working_until_ts
            step_idx = bisect_left(avail_times, working_until_ts, lo=step_idx + 1)

        cycle_idx += 1
        if next_cycle_min_ts is None:
            break
        cursor_idx = bisect_left(avail_times, next_cycle_min_ts, lo=cursor_idx + 1)

    coverage_notes_list: list[str] = []
    if submitted_steps > 0:
        if (
            sufficient_obs_steps == submitted_steps
            and invalid_data_count == 0
            and blocked_unpriceable_count == 0
        ):
            final_status: Literal[
                "unfilled_observed_no_cross",
                "unfilled_inadequate_coverage",
                "invalid_market_data",
                "blocked_debit_cap",
                "blocked_unpriceable",
                "no_candidates",
            ] = "unfilled_observed_no_cross"
        else:
            final_status = "unfilled_inadequate_coverage"
            if sufficient_obs_steps < submitted_steps:
                if sufficient_obs_steps == 0:
                    coverage_notes_list.append(
                        "no_valid_intra_window_chain_quotes_during_working_steps"
                    )
                else:
                    coverage_notes_list.append(
                        f"partial_step_coverage:{sufficient_obs_steps}/{submitted_steps}"
                    )
            if invalid_data_count > 0:
                coverage_notes_list.append(
                    f"invalid_snapshots_in_entry_window:{last_invalid_reason or 'invalid'}"
                )
            if blocked_unpriceable_count > 0:
                coverage_notes_list.append("unpriceable_retry_steps_in_entry_window")
        final_block_reason = None
    elif invalid_data_count > 0:
        final_status = "invalid_market_data"
        final_block_reason = last_invalid_reason
        if blocked_debit_cap_count == 0 and valid_no_candidates_count == 0:
            coverage_notes_list.append(
                f"invalid_only_entry_window:{last_invalid_reason or 'invalid'}"
            )
        else:
            coverage_notes_list.append(
                f"mixed_entry_window_with_invalid_snapshots:{last_invalid_reason or 'invalid'}"
            )
    elif blocked_unpriceable_count > 0:
        final_status = "blocked_unpriceable"
        final_block_reason = "entry_walk_fly_unpriceable"
    elif blocked_debit_cap_count > 0:
        final_status = "blocked_debit_cap"
        final_block_reason = "entry_blocked_live_debit_cap"
    elif valid_no_candidates_count > 0:
        final_status = "no_candidates"
        final_block_reason = last_block_reason or "no_candidates"
    else:
        final_status = "unfilled_inadequate_coverage"
        final_block_reason = last_block_reason or "no_candidates"
        coverage_notes_list.append("no_valid_entry_window_evaluations")

    coverage_notes: tuple[str, ...] = tuple(coverage_notes_list)

    return (
        OrderLifecycleResult(
            side="ENTRY",
            fly=last_fly,
            status=final_status,
            requested_qty=1,
            filled_qty=0,
            residual_qty=1,
            fill_price=None,
            fill_ts=None,
            signal_mark=None,
            hypothetical=True,
            fill_certainty="no_fill",
            steps=tuple(steps),
            block_reason=final_block_reason,
            coverage_notes=coverage_notes,
        ),
        events,
    )


def simulate_exit_lifecycle(
    *,
    fly: FlySpec,
    signal_ts: dt.datetime,
    signal_mark: float,
    signal_quote: FlyQuoteSnapshot | None,
    subsequent_quotes: Sequence[FlyQuoteSnapshot],
    profile: SessionProfile,
    fill_policy: FillPolicy,
    quantity: int = 1,
    allow_submit_quote_immediate_fill: bool = True,
) -> OrderLifecycleResult:
    """Simulate the causal exit price ladder from *signal_ts* up to ``order_timeout_seconds``."""
    if signal_ts.tzinfo is None or signal_ts.utcoffset() is None:
        raise ValueError(f"signal_ts must be timezone-aware: {signal_ts!r}")

    session_date = dt.date.fromisoformat(profile.session_key)
    close_utc = dt.datetime.combine(
        session_date, profile.market_close_et, tzinfo=EASTERN
    ).astimezone(dt.timezone.utc)
    deadline = min(
        signal_ts + dt.timedelta(seconds=profile.order_timeout_seconds),
        close_utc,
    )
    ordered_subsequent = resolve_ambiguous_fly_quotes(
        sorted(
            (q for q in subsequent_quotes if signal_ts < q.receipt_ts <= deadline),
            key=lambda q: q.receipt_ts,
        )
    )

    recent_bids: deque[float] = deque(maxlen=3)
    recent_mids: deque[float] = deque(maxlen=3)
    steps: list[OrderStepRecord] = []

    submitted_ts = signal_ts
    prev_submitted_ts: dt.datetime | None = None
    submission_idx = 0
    sufficient_obs_steps = 0
    coverage_notes: list[str] = []
    if signal_ts >= close_utc:
        coverage_notes.append("exit_signal_at_or_after_market_close")

    while submitted_ts < deadline:
        submit_quote: FlyQuoteSnapshot | None = None
        step_allow_immediate = allow_submit_quote_immediate_fill
        if submission_idx == 0:
            submit_quote = signal_quote
            if signal_quote is not None:
                sig_age_s = max(0.0, (signal_ts - signal_quote.receipt_ts).total_seconds())
                step_allow_immediate = (
                    allow_submit_quote_immediate_fill
                    and sig_age_s <= profile.live_test_quote_max_age_seconds
                )
                if (
                    signal_quote.is_valid
                    and signal_quote.has_bid_ask
                    and sig_age_s <= profile.live_test_quote_max_age_seconds
                ):
                    recent_bids.append(signal_quote.composite_bid)
                    recent_mids.append(signal_quote.composite_mid)
        else:
            assert prev_submitted_ts is not None
            recent_valid = [
                q
                for q in ordered_subsequent
                if prev_submitted_ts < q.receipt_ts <= submitted_ts
                and q.is_valid
                and q.has_bid_ask
            ]
            if recent_valid:
                latest_q = recent_valid[-1]
                age_s = (submitted_ts - latest_q.receipt_ts).total_seconds()
                if age_s <= profile.live_test_quote_max_age_seconds:
                    recent_bids.append(latest_q.composite_bid)
                    recent_mids.append(latest_q.composite_mid)
                if latest_q.receipt_ts == submitted_ts:
                    submit_quote = latest_q

        bid_anchor = statistics.median(recent_bids) if recent_bids else signal_mark
        mid_anchor = statistics.median(recent_mids) if recent_mids else signal_mark

        limit_price = exit_limit(
            profile.exit_pricing,
            submission_idx,
            bid_anchor,
            mid_anchor,
            ladder_step=profile.price_ladder_step,
            ladder_steps=profile.price_ladder_steps,
            underlying=profile.underlying,
        )
        working_until_ts = min(
            deadline,
            submitted_ts + dt.timedelta(seconds=profile.retry_interval_seconds),
        )
        working_quotes = [
            q for q in ordered_subsequent if submitted_ts < q.receipt_ts <= working_until_ts
        ]

        fill_res = evaluate_step_fill(
            "EXIT",
            limit_price,
            submit_quote,
            working_quotes,
            fill_policy=fill_policy,
            underlying=profile.underlying,
            allow_submit_quote_immediate_fill=step_allow_immediate,
            submitted_ts=submitted_ts,
        )

        if fill_res["intra_window_obs_count"] > 0:
            sufficient_obs_steps += 1

        step_status: Literal["FILLED", "CANCELED", "INADEQUATE_COVERAGE"]
        if fill_res["filled"]:
            step_status = "FILLED"
        elif fill_res["coverage_status"] == "inadequate_coverage":
            step_status = "INADEQUATE_COVERAGE"
        else:
            step_status = "CANCELED"

        steps.append(
            OrderStepRecord(
                step=submission_idx,
                side="EXIT",
                rule=profile.exit_pricing,
                submitted_ts=submitted_ts,
                working_until_ts=working_until_ts,
                limit_price=limit_price,
                unconstrained_limit=limit_price,
                requested_qty=quantity,
                filled_qty=quantity if fill_res["filled"] else 0,
                residual_qty=0 if fill_res["filled"] else quantity,
                status=step_status,
                coverage_status=fill_res["coverage_status"],
                intra_window_obs_count=fill_res["intra_window_obs_count"],
                fill_ts=fill_res["fill_ts"],
                fill_price=fill_res["fill_price"],
                cancel_ts=None if fill_res["filled"] else working_until_ts,
                submit_bid=submit_quote.composite_bid if submit_quote is not None else None,
                submit_mark=submit_quote.composite_mark if submit_quote is not None else None,
                submit_ask=submit_quote.composite_ask if submit_quote is not None else None,
                negative_composite_bid_observed=fill_res["negative_composite_bid_observed"],
                hypothetical=True,
                evidence_basis=fill_res["fill_basis"],
            )
        )

        if fill_res["filled"]:
            return OrderLifecycleResult(
                side="EXIT",
                fly=fly,
                status="filled",
                requested_qty=quantity,
                filled_qty=quantity,
                residual_qty=0,
                fill_price=fill_res["fill_price"],
                fill_ts=fill_res["fill_ts"],
                signal_mark=signal_mark,
                hypothetical=True,
                fill_certainty="modeled_not_observed",
                steps=tuple(steps),
            )

        prev_submitted_ts = submitted_ts
        submitted_ts = working_until_ts
        submission_idx += 1

    final_status: Literal["unfilled_observed_no_cross", "unfilled_inadequate_coverage"]
    if sufficient_obs_steps > 0:
        final_status = "unfilled_observed_no_cross"
    else:
        final_status = "unfilled_inadequate_coverage"
        coverage_notes.append("no_subsequent_exit_quotes_observed_within_deadline")

    return OrderLifecycleResult(
        side="EXIT",
        fly=fly,
        status=final_status,
        requested_qty=quantity,
        filled_qty=0,
        residual_qty=quantity,
        fill_price=None,
        fill_ts=None,
        signal_mark=signal_mark,
        hypothetical=True,
        fill_certainty="no_fill",
        steps=tuple(steps),
        coverage_notes=tuple(coverage_notes),
    )
