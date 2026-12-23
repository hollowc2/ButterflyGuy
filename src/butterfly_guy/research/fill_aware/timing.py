"""UTC timestamp parsing, US market calendar, and causal quote validation."""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from butterfly_guy.core import time_utils
from butterfly_guy.core.time_utils import EASTERN, MARKET_OPEN
from butterfly_guy.research.fill_aware.models import (
    PRICE_EPS,
    AvailabilityPolicy,
    ChainSnapshot,
    FlyQuoteSnapshot,
    FlySpec,
    LegQuote,
    PrevClosePolicy,
    parse_occ_spxw_symbol,
)

UTC = dt.timezone.utc


def parse_utc(value: dt.datetime | str) -> dt.datetime:
    """Parse an ISO-8601 / Postgres timestamp to a timezone-aware UTC datetime.

    Raises ``ValueError`` for naive datetimes or timestamp strings without a timezone.
    """
    if isinstance(value, dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"naive datetime without timezone: {value!r}")
        return value.astimezone(UTC)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("empty timestamp string")
        parsed = dt.datetime.fromisoformat(raw)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"naive timestamp string without timezone: {value!r}")
        return parsed.astimezone(UTC)
    raise TypeError(f"expected datetime or str, got {type(value).__name__}")


def session_date_et(ts: dt.datetime) -> dt.date:
    """Return the US/Eastern calendar date for a timezone-aware timestamp."""
    return parse_utc(ts).astimezone(EASTERN).date()


def et_datetime(d: dt.date, t: dt.time) -> dt.datetime:
    """Combine a date and wall-clock time in US/Eastern."""
    return dt.datetime.combine(d, t, tzinfo=EASTERN)


def market_close_for_date(d: dt.date) -> dt.time:
    """Return regular cash-market close in ET (13:00 on early-close days, else 16:00)."""
    return time_utils.market_close_time(d)


def is_trading_day(d: dt.date) -> bool:
    """Return True if *d* is a US equity/index-option trading day."""
    return time_utils.is_trading_day(d)


def previous_trading_day(d: dt.date) -> dt.date:
    """Return the most recent trading day strictly before *d*."""
    return time_utils.previous_trading_day(d)


def minutes_since_open_at(ts: dt.datetime, d: dt.date) -> float:
    """Minutes elapsed since 09:30 ET on *d*, clamped at 0.0."""
    ts_et = parse_utc(ts).astimezone(EASTERN)
    open_et = et_datetime(d, MARKET_OPEN)
    return max(0.0, (ts_et - open_et).total_seconds() / 60.0)


def minutes_to_close_at(ts: dt.datetime, d: dt.date) -> float:
    """Minutes remaining until cash close on *d* (13:00 or 16:00 ET), clamped at 0.0."""
    ts_et = parse_utc(ts).astimezone(EASTERN)
    close_et = et_datetime(d, market_close_for_date(d))
    return max(0.0, (close_et - ts_et).total_seconds() / 60.0)


def resolve_snapshot_availability(
    meta_row: Mapping[str, Any],
) -> tuple[dt.datetime, dt.datetime, str, tuple[str, ...]]:
    """Resolve ``(snapshot_ts, receipt_ts, timing_basis, notes)`` from snapshot metadata."""
    raw_snap = meta_row.get("snapshot_time")
    if raw_snap is None:
        raw_snap = meta_row.get("snapshot_ts")
    if raw_snap is None:
        raise ValueError("meta_row missing snapshot_time / snapshot_ts")
    snapshot_ts = parse_utc(raw_snap)

    completed_fields = (
        "chain_fetch_completed_at",
        "spot_fetch_completed_at",
        "vix_fetch_completed_at",
    )
    completed: list[dt.datetime] = []
    notes: list[str] = []
    for field_name in completed_fields:
        val = meta_row.get(field_name)
        if val is None or val == "":
            notes.append(f"missing_{field_name}")
        else:
            completed.append(parse_utc(val))

    if completed:
        receipt_ts = max(snapshot_ts, *completed)
        if any(ts < snapshot_ts for ts in completed):
            notes.append("fetch_completed_before_snapshot")
        basis = "partial_fetch_completed_proxy" if notes else "fetch_completed_max"
        return snapshot_ts, receipt_ts, basis, tuple(notes)

    notes.append("all_fetch_completed_at_missing_snapshot_ts_proxy")
    return snapshot_ts, snapshot_ts, "snapshot_ts_proxy", tuple(notes)


def _is_valid_nonneg_finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0.0
    )


def validate_leg_quote(
    leg: LegQuote,
    *,
    expected_expiration: dt.date | None = None,
    expected_option_type: Literal["CALL", "PUT"] | None = None,
    expected_strike: float | None = None,
    expected_symbol: str | None = None,
    enforce_symbols: bool = True,
    decision_ts: dt.datetime | None = None,
    max_age_s: float | None = None,
    fallback_receipt_ts: dt.datetime | None = None,
    fallback_event_ts: dt.datetime | None = None,
    fallback_snapshot_ts: dt.datetime | None = None,
) -> tuple[str, ...]:
    """Validate a single leg quote for contract identity, prices, causality, and staleness."""
    if max_age_s is not None and max_age_s < 0:
        raise ValueError(f"max_age_s must be non-negative, got {max_age_s}")

    reasons: list[str] = []

    if expected_expiration is not None and leg.expiration != expected_expiration:
        reasons.append("wrong_expiration")
    if expected_option_type is not None and leg.option_type != expected_option_type:
        reasons.append("wrong_option_type")
    if expected_strike is not None and abs(leg.strike - expected_strike) > PRICE_EPS:
        reasons.append("wrong_strike")

    if enforce_symbols and expected_symbol and leg.symbol and leg.symbol != expected_symbol:
        reasons.append("symbol_mismatch")
    if leg.symbol:
        parsed = parse_occ_spxw_symbol(leg.symbol)
        if parsed is not None:
            occ_exp, occ_type, occ_strike = parsed
            if (
                occ_exp != leg.expiration
                or occ_type != leg.option_type
                or abs(occ_strike - leg.strike) > PRICE_EPS
            ):
                reasons.append("occ_symbol_mismatch")

    for field_name, price in (("bid", leg.bid), ("ask", leg.ask), ("mark", leg.mark)):
        if not (
            isinstance(price, (int, float))
            and not isinstance(price, bool)
            and math.isfinite(price)
        ):
            reasons.append(f"non_finite_{field_name}")
        elif price < 0.0:
            reasons.append(f"negative_{field_name}")

    if (
        _is_valid_nonneg_finite(leg.bid)
        and _is_valid_nonneg_finite(leg.ask)
        and leg.bid > leg.ask
    ):
        reasons.append("crossed_leg_quote")

    if decision_ts is not None:
        dec_utc = parse_utc(decision_ts)
        receipt_val = leg.receipt_ts if leg.receipt_ts is not None else fallback_receipt_ts
        future_checks = (
            receipt_val,
            leg.event_ts,
            leg.snapshot_ts,
            fallback_event_ts,
            fallback_snapshot_ts,
        )
        if any(ts_val is not None and parse_utc(ts_val) > dec_utc for ts_val in future_checks):
            reasons.append("future_observation")
        if max_age_s is not None:
            ref_val = (
                leg.event_ts
                if leg.event_ts is not None
                else (
                    leg.snapshot_ts
                    if leg.snapshot_ts is not None
                    else (
                        fallback_event_ts
                        if fallback_event_ts is not None
                        else (
                            fallback_snapshot_ts
                            if fallback_snapshot_ts is not None
                            else receipt_val
                        )
                    )
                )
            )
            if ref_val is not None:
                age_s = (dec_utc - parse_utc(ref_val)).total_seconds()
                if age_s > max_age_s:
                    reasons.append("stale_observation")

    return tuple(dict.fromkeys(reasons))


def _missing_leg_placeholder(
    *,
    symbol: str,
    strike: float,
    fly: FlySpec,
    snapshot_ts: dt.datetime | None,
    receipt_ts: dt.datetime,
    event_ts: dt.datetime | None,
    source: str,
) -> LegQuote:
    return LegQuote(
        symbol=symbol,
        strike=strike,
        option_type=fly.direction,
        expiration=fly.expiration,
        bid=math.nan,
        ask=math.nan,
        mark=math.nan,
        event_ts=event_ts,
        snapshot_ts=snapshot_ts,
        receipt_ts=receipt_ts,
        source=source,
        is_proxy=True,
    )


def build_fly_quote_snapshot(
    fly: FlySpec,
    legs: Sequence[LegQuote],
    *,
    receipt_ts: dt.datetime,
    snapshot_ts: dt.datetime | None,
    event_ts: dt.datetime | None,
    source: str,
    spot_price: float | None = None,
    decision_ts: dt.datetime | None = None,
    max_age_s: float | None = None,
    enforce_symbols: bool = True,
    selection_conditioned: bool = False,
) -> FlyQuoteSnapshot:
    """Validate and assemble a 3-leg ``FlyQuoteSnapshot``.

    Invalid observations are returned with ``is_valid=False`` and explicit
    ``rejection_reasons`` rather than raising. Valid legs with negative
    ``composite_bid`` remain ``is_valid=True`` so deep-ITM marks stay observable.
    """
    if max_age_s is not None and max_age_s < 0:
        raise ValueError(f"max_age_s must be non-negative, got {max_age_s}")

    receipt_utc = parse_utc(receipt_ts)
    snapshot_utc = parse_utc(snapshot_ts) if snapshot_ts is not None else None
    event_utc = parse_utc(event_ts) if event_ts is not None else None
    dec_utc = parse_utc(decision_ts) if decision_ts is not None else None

    targets = (
        ("lower", fly.lower_strike, fly.lower_symbol),
        ("center", fly.center_strike, fly.center_symbol),
        ("upper", fly.upper_strike, fly.upper_symbol),
    )

    reasons: list[str] = []
    exact_matches: dict[str, list[LegQuote]] = {label: [] for label, _, _ in targets}
    matched_indices: set[int] = set()

    for idx, leg in enumerate(legs):
        for label, strike, _ in targets:
            if (
                leg.expiration == fly.expiration
                and leg.option_type == fly.direction
                and abs(leg.strike - strike) <= PRICE_EPS
            ):
                exact_matches[label].append(leg)
                matched_indices.add(idx)

    chosen: dict[str, LegQuote | None] = {}
    for label, strike, _ in targets:
        candidates = exact_matches[label]
        if len(candidates) > 1:
            reasons.append(f"duplicate_leg_quote_{label}")
            chosen[label] = candidates[0]
        elif len(candidates) == 1:
            chosen[label] = candidates[0]
        else:
            chosen[label] = None

    # Inspect unmatched legs when a target leg slot is missing, so wrong
    # expiration/option_type/strike on an intended 3-leg input gets explicit reasons.
    unmatched_indices = [i for i in range(len(legs)) if i not in matched_indices]
    for label, strike, _ in targets:
        if chosen[label] is not None:
            continue
        for idx in list(unmatched_indices):
            leg = legs[idx]
            if abs(leg.strike - strike) <= PRICE_EPS:
                chosen[label] = leg
                unmatched_indices.remove(idx)
                break

    if len(legs) <= 3 and unmatched_indices:
        for idx in unmatched_indices:
            leg = legs[idx]
            if leg.expiration != fly.expiration:
                reasons.append("wrong_expiration")
            if leg.option_type != fly.direction:
                reasons.append("wrong_option_type")
            if all(abs(leg.strike - s) > PRICE_EPS for _, s, _ in targets):
                reasons.append("wrong_strike")

    final_legs: dict[str, LegQuote] = {}
    missing_any = False
    for label, strike, sym in targets:
        leg = chosen[label]
        if leg is None:
            missing_any = True
            reasons.append(f"missing_{label}_leg")
            final_legs[label] = _missing_leg_placeholder(
                symbol=sym,
                strike=strike,
                fly=fly,
                snapshot_ts=snapshot_utc,
                receipt_ts=receipt_utc,
                event_ts=event_utc,
                source=source,
            )
        else:
            leg_reasons = validate_leg_quote(
                leg,
                expected_expiration=fly.expiration,
                expected_option_type=fly.direction,
                expected_strike=strike,
                expected_symbol=sym,
                enforce_symbols=enforce_symbols,
                decision_ts=dec_utc,
                max_age_s=max_age_s,
                fallback_receipt_ts=receipt_utc,
                fallback_event_ts=event_utc,
                fallback_snapshot_ts=snapshot_utc,
            )
            reasons.extend(leg_reasons)
            final_legs[label] = leg

    if dec_utc is not None:
        if receipt_utc > dec_utc:
            reasons.append("future_observation")
        if max_age_s is not None:
            fly_ref = (
                event_utc
                if event_utc is not None
                else (snapshot_utc if snapshot_utc is not None else receipt_utc)
            )
            if (dec_utc - fly_ref).total_seconds() > max_age_s:
                reasons.append("stale_observation")

    lower_leg = final_legs["lower"]
    center_leg = final_legs["center"]
    upper_leg = final_legs["upper"]

    has_bid_ask = (
        not missing_any
        and all(
            _is_valid_nonneg_finite(leg.bid)
            and _is_valid_nonneg_finite(leg.ask)
            and leg.bid <= leg.ask
            for leg in (lower_leg, center_leg, upper_leg)
        )
    )

    deduped_reasons = tuple(dict.fromkeys(reasons))
    return FlyQuoteSnapshot(
        fly=fly,
        lower=lower_leg,
        center=center_leg,
        upper=upper_leg,
        event_ts=event_utc,
        snapshot_ts=snapshot_utc,
        receipt_ts=receipt_utc,
        source=source,
        spot_price=spot_price,
        is_valid=len(deduped_reasons) == 0,
        rejection_reasons=deduped_reasons,
        is_proxy=any(leg.is_proxy for leg in (lower_leg, center_leg, upper_leg)),
        selection_conditioned=selection_conditioned,
        has_bid_ask=has_bid_ask,
    )


def select_causal_chain_snapshots(
    snapshots: Sequence[ChainSnapshot],
    decision_ts: dt.datetime,
    policy: AvailabilityPolicy,
) -> ChainSnapshot | None:
    """Select the latest ``ChainSnapshot`` available at *decision_ts* under *policy*."""
    dec_utc = parse_utc(decision_ts)

    if policy == "fixed_clock_causal":
        eligible = [s for s in snapshots if parse_utc(s.receipt_ts) <= dec_utc]
        if not eligible:
            return None
        return max(eligible, key=lambda s: (parse_utc(s.receipt_ts), parse_utc(s.snapshot_ts)))

    if policy == "wait_for_complete":
        eligible = [s for s in snapshots if parse_utc(s.snapshot_ts) <= dec_utc]
        if not eligible:
            return None
        return max(eligible, key=lambda s: (parse_utc(s.snapshot_ts), parse_utc(s.receipt_ts)))

    if policy == "recorded_snapshot_ts":
        eligible = [s for s in snapshots if parse_utc(s.snapshot_ts) <= dec_utc]
        if not eligible:
            return None
        chosen = max(eligible, key=lambda s: (parse_utc(s.snapshot_ts), parse_utc(s.receipt_ts)))
        note = "non_causal_recorded_snapshot_ts_policy"
        notes = (
            chosen.proxy_notes
            if note in chosen.proxy_notes
            else chosen.proxy_notes + (note,)
        )
        return dataclasses.replace(chosen, is_proxy=True, proxy_notes=notes)

    raise ValueError(f"unknown availability policy: {policy!r}")


def resolve_ambiguous_fly_quotes(
    quotes: Sequence[FlyQuoteSnapshot],
) -> list[FlyQuoteSnapshot]:
    """Collapse identical same-decision-time quotes and invalidate conflicting duplicates."""
    grouped: dict[
        tuple[dt.datetime, dt.date, str, str],
        list[FlyQuoteSnapshot],
    ] = {}
    for q in quotes:
        key = (
            parse_utc(q.decision_ts),
            q.fly.expiration,
            q.fly.direction,
            q.fly.strikes_label,
        )
        grouped.setdefault(key, []).append(q)

    resolved: list[FlyQuoteSnapshot] = []
    for key in sorted(grouped):
        group = grouped[key]
        if len(group) == 1:
            resolved.append(group[0])
            continue
        fingerprints = {
            (
                (q.lower.bid, q.lower.ask, q.lower.mark),
                (q.center.bid, q.center.ask, q.center.mark),
                (q.upper.bid, q.upper.ask, q.upper.mark),
                q.is_valid,
            )
            for q in group
        }
        canonical = min(group, key=lambda q: (parse_utc(q.receipt_ts), q.source))
        if len(fingerprints) == 1:
            resolved.append(canonical)
        else:
            reasons = tuple(
                dict.fromkeys(
                    [*canonical.rejection_reasons, "duplicate_timestamp_conflicting_quote"]
                )
            )
            resolved.append(
                dataclasses.replace(
                    canonical,
                    is_valid=False,
                    rejection_reasons=reasons,
                )
            )
    resolved.sort(key=lambda q: (parse_utc(q.decision_ts), parse_utc(q.receipt_ts)))
    return resolved


def downsample_fly_stream(
    snapshots: Sequence[FlyQuoteSnapshot],
    mode: Literal["le_minute", "first_in_minute"],
    *,
    max_age_s: float | None = None,
    include_incomplete_final_minute: bool = False,
) -> tuple[FlyQuoteSnapshot, ...]:
    """Causally downsample a ``FlyQuoteSnapshot`` stream to 1-minute cadence.

    Separates the 1-minute poll clock (``poll_ts``) from underlying source quote
    timestamps (``receipt_ts``), checks staleness at poll time when ``max_age_s``
    is supplied, and excludes unreached trailing minute boundaries by default.
    """
    ordered = resolve_ambiguous_fly_quotes(snapshots)
    if not ordered:
        return ()

    if mode == "first_in_minute":
        by_min: dict[dt.datetime, FlyQuoteSnapshot] = {}
        for snap in ordered:
            rec_ts = parse_utc(snap.receipt_ts)
            mk = rec_ts.replace(second=0, microsecond=0)
            if mk not in by_min:
                by_min[mk] = dataclasses.replace(snap, poll_ts=rec_ts)
        return tuple(by_min[k] for k in sorted(by_min))

    if mode == "le_minute":
        def _ceil_minute(ts: dt.datetime) -> dt.datetime:
            floored = ts.replace(second=0, microsecond=0)
            return floored if ts == floored else floored + dt.timedelta(minutes=1)

        first_ts = parse_utc(ordered[0].receipt_ts)
        last_ts = parse_utc(ordered[-1].receipt_ts)
        grid_ts = _ceil_minute(first_ts)
        end_grid = (
            _ceil_minute(last_ts)
            if include_incomplete_final_minute
            else last_ts.replace(second=0, microsecond=0)
        )
        if grid_ts > end_grid:
            return ()

        out: list[FlyQuoteSnapshot] = []
        idx = 0
        latest: FlyQuoteSnapshot | None = None
        last_emitted_ts: dt.datetime | None = None
        while grid_ts <= end_grid:
            while idx < len(ordered) and parse_utc(ordered[idx].receipt_ts) <= grid_ts:
                latest = ordered[idx]
                idx += 1
            if latest is not None:
                latest_ts = parse_utc(latest.receipt_ts)
                if last_emitted_ts is None or latest_ts != last_emitted_ts:
                    is_valid = latest.is_valid
                    reasons = list(latest.rejection_reasons)
                    if max_age_s is not None:
                        # Any contract can expire between receipt and the next poll.
                        oldest = min(
                            parse_utc(q.event_ts or q.snapshot_ts or q.receipt_ts or latest_ts)
                            for q in (latest, latest.lower, latest.center, latest.upper)
                        )
                        if (grid_ts - oldest).total_seconds() > max_age_s:
                            is_valid = False
                            if "stale_observation" not in reasons:
                                reasons.append("stale_observation")
                    out.append(
                        dataclasses.replace(
                            latest,
                            poll_ts=grid_ts,
                            is_valid=is_valid,
                            rejection_reasons=tuple(reasons),
                        )
                    )
                    last_emitted_ts = latest_ts
            grid_ts += dt.timedelta(minutes=1)
        return tuple(out)

    raise ValueError(f"unknown downsample mode: {mode!r}")


def resolve_prev_close(
    session_date: dt.date,
    daily_bars: Sequence[tuple[dt.date, float]],
    policy: PrevClosePolicy,
) -> tuple[float | None, str | None]:
    """Resolve prior-session close for *session_date* under *policy*."""
    prior = sorted(
        ((d, float(close)) for d, close in daily_bars if d < session_date),
        key=lambda item: item[0],
    )
    if not prior:
        return None, "no_prior_daily_bar"

    expected_prev = previous_trading_day(session_date)

    if policy == "trading_day_only":
        trading_prior = [(d, c) for d, c in prior if is_trading_day(d)]
        if not trading_prior:
            return None, f"missing_previous_trading_day:{expected_prev.isoformat()}"
        latest_d, latest_c = trading_prior[-1]
        if latest_d != expected_prev:
            return None, (
                f"missing_previous_trading_day:{expected_prev.isoformat()}"
                f"(latest={latest_d.isoformat()})"
            )
        if not math.isfinite(latest_c) or latest_c <= 0.0:
            return None, "invalid_prev_close_value"
        return latest_c, None

    if policy == "strict_prev_trading_day_reject":
        latest_d, latest_c = prior[-1]
        if latest_d != expected_prev:
            return None, (
                f"prev_close_stale:latest={latest_d.isoformat()},"
                f"expected={expected_prev.isoformat()}"
            )
        if not math.isfinite(latest_c) or latest_c <= 0.0:
            return None, "invalid_prev_close_value"
        return latest_c, None

    if policy == "latest_prior_row":
        _, latest_c = prior[-1]
        if not math.isfinite(latest_c) or latest_c <= 0.0:
            return None, "invalid_prev_close_value"
        return latest_c, None

    raise ValueError(f"unknown prev_close policy: {policy!r}")
