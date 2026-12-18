"""Causal entry selection, locked-fly repricing, and shortlist calibration."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.entry_pricing import capped_entry_limit, entry_limit
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.data.chain_utils import valid_quote_prices
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote, fly_mark_value
from butterfly_guy.research.fill_aware.models import (
    PRICE_EPS,
    ChainSnapshot,
    FlySpec,
    SessionProfile,
)
from butterfly_guy.research.fill_aware.timing import validate_leg_quote
from butterfly_guy.strategy.butterfly_builder import vix_target_center
from butterfly_guy.strategy.entry_selection import select_entry_candidate
from butterfly_guy.strategy.width_selection import select_cross_width_candidate


@dataclass(frozen=True)
class EntryEvaluation:
    """Result of evaluating one causal chain snapshot for entry eligibility and pricing."""

    eligible: bool
    block_reason: str | None
    direction: Literal["CALL", "PUT"] | None
    fly: FlySpec | None
    candidate: ButterflyCandidate | None
    per_width_bests: tuple[ButterflyCandidate, ...]
    active_widths: tuple[int, ...]
    active_sigmas: tuple[float | None, ...]
    unconstrained_limit: float | None
    limit_price: float | None
    max_entry_price: float | None
    vix_price: float | None
    spot_price: float


def _require_aware(ts: dt.datetime, name: str = "timestamp") -> dt.datetime:
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware: {ts!r}")
    return ts


def in_entry_window(ts: dt.datetime, profile: SessionProfile) -> bool:
    """Return True if *ts* is on ``profile.session_key`` ET and inside ``[start, end)``."""
    _require_aware(ts, "ts")
    session_date = dt.date.fromisoformat(profile.session_key)
    if ts.astimezone(EASTERN).date() != session_date:
        return False
    zone = ZoneInfo(profile.entry_timezone)
    local_time = ts.astimezone(zone).time()
    start_time = dt.time.fromisoformat(profile.entry_start_time)
    end_time = dt.time.fromisoformat(profile.entry_end_time)
    return start_time <= local_time < end_time


def reprice_locked_fly(
    locked: FlySpec,
    quotes: Sequence[OptionQuote],
    spot: float,
    *,
    match_symbols: bool = True,
) -> ButterflyCandidate | None:
    """Reprice a locked ``FlySpec`` on fresh quotes, or return None if unpriceable."""
    expected = {
        locked.lower_strike: locked.lower_symbol,
        locked.center_strike: locked.center_symbol,
        locked.upper_strike: locked.upper_symbol,
    }
    by_strike: dict[float, list[OptionQuote]] = defaultdict(list)
    for q in quotes:
        if q.option_type != locked.direction or q.expiration != locked.expiration:
            continue
        if q.strike not in expected:
            continue
        if match_symbols:
            expected_symbol = expected[q.strike]
            if not expected_symbol or q.symbol != expected_symbol:
                continue
        by_strike[q.strike].append(q)

    try:
        if any(
            len(by_strike[s]) != 1
            for s in (locked.lower_strike, locked.center_strike, locked.upper_strike)
        ):
            return None
        lower_q = by_strike[locked.lower_strike][0]
        center_q = by_strike[locked.center_strike][0]
        upper_q = by_strike[locked.upper_strike][0]
    except KeyError:
        return None

    if not all(valid_quote_prices(q.bid, q.ask, q.mark) for q in (lower_q, center_q, upper_q)):
        return None

    cost = fly_mark_value(lower_q, center_q, upper_q)
    if cost <= 0:
        return None

    fly_ask = lower_q.ask + upper_q.ask - 2.0 * center_q.bid
    max_profit = locked.wing_width - cost
    return dataclasses.replace(
        locked.to_candidate(
            cost=round(cost, 4),
            ask=round(fly_ask, 4),
            spot_price=spot,
            lower_quote=lower_q,
            center_quote=center_q,
            upper_quote=upper_q,
        ),
        max_profit=round(max_profit, 4),
        reward_risk=round(max_profit / cost, 4),
        lower_be=round(locked.lower_strike + cost, 2),
        upper_be=round(locked.upper_strike - cost, 2),
        distance_from_spot=round(abs(locked.center_strike - spot), 2),
        lower_symbol=lower_q.symbol or locked.lower_symbol,
        center_symbol=center_q.symbol or locked.center_symbol,
        upper_symbol=upper_q.symbol or locked.upper_symbol,
    )


def _blocked_evaluation(
    *,
    block_reason: str,
    direction: Literal["CALL", "PUT"],
    snapshot: ChainSnapshot,
    fly: FlySpec | None = None,
    candidate: ButterflyCandidate | None = None,
    per_width_bests: tuple[ButterflyCandidate, ...] = (),
    active_widths: tuple[int, ...] = (),
    active_sigmas: tuple[float | None, ...] = (),
    unconstrained_limit: float | None = None,
    limit_price: float | None = None,
    max_entry_price: float | None = None,
) -> EntryEvaluation:
    return EntryEvaluation(
        eligible=False,
        block_reason=block_reason,
        direction=direction,
        fly=fly,
        candidate=candidate,
        per_width_bests=per_width_bests,
        active_widths=active_widths,
        active_sigmas=active_sigmas,
        unconstrained_limit=unconstrained_limit,
        limit_price=limit_price,
        max_entry_price=max_entry_price,
        vix_price=snapshot.vix_price,
        spot_price=snapshot.spot_price,
    )


def evaluate_entry_snapshot(
    *,
    snapshot: ChainSnapshot,
    prev_close: float,
    daily_open: float,
    config: AppConfig,
    profile: SessionProfile,
    step: int = 0,
    locked_fly: FlySpec | None = None,
    entry_rule_override: Literal["ask", "mid_walk"] | None = None,
    enforce_live_debit_cap: bool = True,
    max_vix_age_s: float = 300.0,
    max_quote_age_s: float | None = None,
    decision_ts: dt.datetime | None = None,
    enforce_causal_receipt: bool = True,
) -> EntryEvaluation:
    """Evaluate one causal chain snapshot for selection, repricing, and entry limits."""
    direction: Literal["CALL", "PUT"] = "CALL" if daily_open >= prev_close else "PUT"
    entry_rule: Literal["ask", "mid_walk"] = (
        entry_rule_override if entry_rule_override is not None else profile.entry_pricing
    )
    expiration = dt.date.fromisoformat(snapshot.session_key)
    repricing_locked = entry_rule == "mid_walk" and locked_fly is not None and step > 0

    ref_ts = _require_aware(
        decision_ts if decision_ts is not None else snapshot.receipt_ts,
        "decision_ts" if decision_ts is not None else "snapshot.receipt_ts",
    )
    eff_max_quote_age = (
        float(config.entry.max_chain_snapshot_age_seconds)
        if max_quote_age_s is None
        else float(max_quote_age_s)
    )

    snap_ts = _require_aware(snapshot.snapshot_ts, "snapshot.snapshot_ts")
    snap_receipt_ts = _require_aware(snapshot.receipt_ts, "snapshot.receipt_ts")
    snap_event_ts = (
        _require_aware(snapshot.event_ts, "snapshot.event_ts")
        if snapshot.event_ts is not None
        else None
    )
    if snap_ts > ref_ts or (enforce_causal_receipt and snap_receipt_ts > ref_ts):
        return _blocked_evaluation(
            block_reason="future_chain_snapshot",
            direction=direction,
            snapshot=snapshot,
        )
    if enforce_causal_receipt and snap_event_ts is not None and snap_event_ts > ref_ts:
        return _blocked_evaluation(
            block_reason="future_chain_snapshot",
            direction=direction,
            snapshot=snapshot,
        )

    snap_ref = snap_event_ts or snap_ts or snap_receipt_ts
    if (ref_ts - snap_ref).total_seconds() > eff_max_quote_age:
        return _blocked_evaluation(
            block_reason="stale_chain_snapshot",
            direction=direction,
            snapshot=snapshot,
        )

    if snapshot.vix_ts is not None:
        vix_ts = _require_aware(snapshot.vix_ts, "snapshot.vix_ts")
        vix_age_s = (ref_ts - vix_ts).total_seconds()
        if vix_age_s < -PRICE_EPS:
            return _blocked_evaluation(
                block_reason="vix_future_observation",
                direction=direction,
                snapshot=snapshot,
            )

    if (
        not repricing_locked
        and config.entry.strike_selection_method == "VIX"
        and config.strategy.vix_width_buckets
    ):
        if snapshot.vix_price is None:
            return _blocked_evaluation(
                block_reason="vix_unavailable",
                direction=direction,
                snapshot=snapshot,
            )
        if snapshot.vix_ts is not None:
            vix_ts = _require_aware(snapshot.vix_ts, "snapshot.vix_ts")
            vix_age_s = (ref_ts - vix_ts).total_seconds()
            if vix_age_s > max_vix_age_s:
                return _blocked_evaluation(
                    block_reason="vix_stale",
                    direction=direction,
                    snapshot=snapshot,
                )

    grouped_by_contract: dict[tuple[str, float], list[Any]] = defaultdict(list)
    for q in snapshot.quotes:
        if q.expiration == expiration:
            grouped_by_contract[(q.option_type, round(float(q.strike), 4))].append(q)

    duplicate_contracts: set[tuple[str, float]] = {
        key for key, grp in grouped_by_contract.items() if len(grp) > 1
    }
    saw_duplicate_leg = bool(duplicate_contracts)

    quotes: list[OptionQuote] = []
    rejected_reasons: set[str] = set()
    rejected_by_contract: dict[tuple[str, float], set[str]] = defaultdict(set)
    leg_decision_ts = ref_ts if enforce_causal_receipt else max(ref_ts, snap_receipt_ts)
    for key in sorted(grouped_by_contract):
        if key in duplicate_contracts:
            continue
        q = grouped_by_contract[key][0]
        leg_reasons = validate_leg_quote(
            q,
            expected_expiration=expiration,
            enforce_symbols=False,
            decision_ts=leg_decision_ts,
            max_age_s=eff_max_quote_age,
            fallback_receipt_ts=snap_receipt_ts if enforce_causal_receipt else None,
            fallback_event_ts=snap_event_ts if enforce_causal_receipt else None,
            fallback_snapshot_ts=snap_ts,
        )
        if leg_reasons:
            rejected_by_contract[key].update(leg_reasons)
            if q.option_type == direction:
                rejected_reasons.update(leg_reasons)
            continue
        quotes.append(q.to_option_quote(profile.underlying))

    if not config.execution.paper_trading and config.entry.live_require_leg_bids:
        quotes = [q for q in quotes if q.bid > 0]
    quotes.sort(key=lambda oq: (oq.option_type, oq.strike, oq.symbol))

    # A missing wing can prevent selection even when the other two quotes survived.
    invalid_reason = None
    if "future_observation" in rejected_reasons:
        invalid_reason = "future_leg_quotes"
    elif "stale_observation" in rejected_reasons:
        invalid_reason = "stale_leg_quotes"
    elif saw_duplicate_leg:
        invalid_reason = "duplicate_leg_quotes"
    elif rejected_reasons:
        invalid_reason = "invalid_leg_quotes"

    if not quotes:
        return _blocked_evaluation(
            block_reason=invalid_reason or "empty_chain",
            direction=direction,
            snapshot=snapshot,
            fly=locked_fly if repricing_locked else None,
        )

    if repricing_locked:
        assert locked_fly is not None
        locked_keys = {
            (locked_fly.direction, round(float(s), 4))
            for s in (
                locked_fly.lower_strike,
                locked_fly.center_strike,
                locked_fly.upper_strike,
            )
        }
        if locked_keys & duplicate_contracts:
            return _blocked_evaluation(
                block_reason="duplicate_leg_quotes",
                direction=direction,
                snapshot=snapshot,
                fly=locked_fly,
            )
        best = reprice_locked_fly(
            locked_fly,
            quotes,
            snapshot.spot_price,
            match_symbols=all(locked_fly.symbols),
        )
        if best is None:
            locked_reasons = set().union(
                *(rejected_by_contract[k] for k in locked_keys if k in rejected_by_contract)
            )
            if "future_observation" in locked_reasons:
                locked_block_reason = "future_leg_quotes"
            elif "stale_observation" in locked_reasons:
                locked_block_reason = "stale_leg_quotes"
            elif locked_reasons:
                locked_block_reason = "invalid_leg_quotes"
            else:
                locked_block_reason = "entry_walk_fly_unpriceable"
            return _blocked_evaluation(
                block_reason=locked_block_reason,
                direction=direction,
                snapshot=snapshot,
                fly=locked_fly,
            )
        fly = locked_fly
        per_width_bests: tuple[ButterflyCandidate, ...] = ()
        active_widths: tuple[int, ...] = ()
        active_sigmas: tuple[float | None, ...] = ()
    else:
        selection = select_entry_candidate(
            quotes=quotes,
            spot=snapshot.spot_price,
            direction=direction,
            vix=snapshot.vix_price,
            config=config,
            asset=profile.underlying,
        )
        per_width_bests = selection.per_width_bests
        active_widths = selection.active_widths
        active_sigmas = selection.active_sigmas
        best = selection.candidate
        if best is None:
            return _blocked_evaluation(
                block_reason=invalid_reason or "no_candidates",
                direction=direction,
                snapshot=snapshot,
                per_width_bests=per_width_bests,
                active_widths=active_widths,
                active_sigmas=active_sigmas,
            )
        fly = FlySpec.from_candidate(
            best,
            underlying=profile.underlying,
            expiration=expiration,
            quantity=1,
        )

    max_entry_price = float(
        config.strategy.max_cost_per_width.get(best.wing_width, float(best.wing_width))
    )
    if config.execution.paper_trading and profile.paper_max_entry_debit is not None:
        max_entry_price = min(max_entry_price, float(profile.paper_max_entry_debit))

    unconstrained_limit = entry_limit(
        entry_rule,
        step,
        best.cost,
        best.ask,
        ladder_step=profile.price_ladder_step,
        walk_steps=profile.price_ladder_steps,
    )
    limit_price = capped_entry_limit(
        unconstrained_limit,
        max_entry_price,
        profile.underlying,
    )

    if (
        enforce_live_debit_cap
        and profile.live_test_max_debit is not None
        and Decimal(str(limit_price)) > Decimal(str(profile.live_test_max_debit))
    ):
        return _blocked_evaluation(
            block_reason="entry_blocked_live_debit_cap",
            direction=direction,
            snapshot=snapshot,
            fly=fly,
            candidate=best,
            per_width_bests=per_width_bests,
            active_widths=active_widths,
            active_sigmas=active_sigmas,
            unconstrained_limit=unconstrained_limit,
            limit_price=limit_price,
            max_entry_price=max_entry_price,
        )

    return EntryEvaluation(
        eligible=True,
        block_reason=None,
        direction=direction,
        fly=fly,
        candidate=best,
        per_width_bests=per_width_bests,
        active_widths=active_widths,
        active_sigmas=active_sigmas,
        unconstrained_limit=unconstrained_limit,
        limit_price=limit_price,
        max_entry_price=max_entry_price,
        vix_price=snapshot.vix_price,
        spot_price=snapshot.spot_price,
    )


def rerank_shortlist(
    per_width_entries: Sequence[dict[str, Any]],
    spot: float,
    *,
    vix: float,
    direction: str,
    wing_width_for_anchor: int = 40,
    sigma_fraction: float = 0.75,
) -> dict[str, Any]:
    """Re-rank per-width shortlist entries using shared cross-width R/R and VIX anchor."""
    target_center = vix_target_center(
        vix=vix,
        spot=spot,
        direction=direction,
        wing_width=wing_width_for_anchor,
        sigma_fraction=sigma_fraction,
    )
    dir_literal: Literal["CALL", "PUT"] = "CALL" if direction.upper() == "CALL" else "PUT"

    candidates: list[ButterflyCandidate] = []
    for entry in per_width_entries:
        width = int(entry.get("width", entry.get("wing_width", 0)))
        center = float(entry.get("center", entry.get("center_strike", 0.0)))
        cost = float(entry.get("cost", entry.get("mark", 0.0)))
        ask = float(entry.get("ask", cost))
        max_profit = max(0.0, float(width) - cost)
        rr = float(entry["reward_risk"]) if "reward_risk" in entry else (
            max_profit / cost if cost > 0 else 0.0
        )
        lower = center - width
        upper = center + width
        candidates.append(
            ButterflyCandidate(
                direction=dir_literal,
                wing_width=width,
                center_strike=center,
                lower_strike=lower,
                upper_strike=upper,
                cost=round(cost, 4),
                max_profit=round(max_profit, 4),
                reward_risk=round(rr, 4),
                lower_be=round(lower + cost, 2),
                upper_be=round(upper - cost, 2),
                distance_from_spot=round(abs(center - spot), 2),
                spot_price=spot,
                ask=round(ask, 4),
            )
        )

    selected = select_cross_width_candidate(candidates)
    rr_target = 10.0
    ranked = sorted(
        candidates,
        key=lambda c: (abs(c.reward_risk - rr_target), -c.wing_width),
    )

    def _entry_summary(c: ButterflyCandidate) -> dict[str, Any]:
        return {
            "width": c.wing_width,
            "center": c.center_strike,
            "cost": c.cost,
            "reward_risk": c.reward_risk,
            "rr_distance": round(abs(c.reward_risk - rr_target), 4),
            "distance_from_target": abs(c.center_strike - target_center),
        }

    return {
        "spot": spot,
        "vix": vix,
        "direction": dir_literal,
        "wing_width_for_anchor": wing_width_for_anchor,
        "sigma_fraction": sigma_fraction,
        "target_center": target_center,
        "selected_width": selected.wing_width if selected is not None else None,
        "selected_center": selected.center_strike if selected is not None else None,
        "selected": _entry_summary(selected) if selected is not None else None,
        "ranked": [_entry_summary(c) for c in ranked],
    }
