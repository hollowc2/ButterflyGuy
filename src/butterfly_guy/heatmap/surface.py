"""Pure O(N*W) Fly-Surface butterfly calculation engine."""

from __future__ import annotations

import datetime as dt
import math
import os
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from butterfly_guy.core.config import AppConfig, load_config
from butterfly_guy.core.time_utils import EASTERN, market_close_time
from butterfly_guy.data.schemas import OptionQuote
from butterfly_guy.heatmap.models import (
    DEFAULT_WIDTHS,
    ChainSnapshot,
    FlyCell,
    FlySurfacePayload,
    format_expiration_label,
)
from butterfly_guy.quant_engine.black_scholes import (
    bs_delta,
    bs_gamma,
    bs_theta,
    bs_vega,
    implied_vol,
)
from butterfly_guy.strategy.butterfly_builder import (
    resolve_wing_widths_for_vix,
    vix_expected_move,
)
from butterfly_guy.strategy.entry_selection import select_entry_candidate

MIN_T_YEARS = 1.0 / (365.0 * 24.0 * 60.0)  # ~1 minute clamp for EOD snapshots
_TRADING_DAYS_PER_YEAR = 252.0
_MAD_SCALE = 1.4826
_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "configs" / "config.yaml"


@dataclass(slots=True)
class _NormalizedLeg:
    strike: float
    bid: float
    ask: float
    mark: float
    sigma: float | None
    delta: float
    gamma: float
    theta: float
    vega: float


def _normalize_strike(strike: float) -> float:
    return round(strike, 4)


def _strike_key(strike: float) -> str:
    norm = _normalize_strike(strike)
    if norm.is_integer():
        return str(int(norm))
    return f"{norm:g}"


def _finite_float(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_float(value: Any, default: float = 0.0) -> float:
    num = _finite_float(value)
    return num if num is not None else default


def format_tos_order(
    underlying: str,
    expiration: dt.date,
    lower: float,
    center: float,
    upper: float,
    side: Literal["CALL", "PUT"],
    debit: float,
    qty: int = 1,
) -> str:
    """Format a ThinkOrSwim limit butterfly order string."""
    exp_str = f"{expiration.day} {expiration.strftime('%b').upper()} {expiration.strftime('%y')}"
    strikes_str = f"{_strike_key(lower)}/{_strike_key(center)}/{_strike_key(upper)}"
    safe_debit = _safe_float(debit, 0.0)
    return (
        f"BUY +{qty} BUTTERFLY {underlying.upper()} 100 "
        f"{exp_str} {strikes_str} {side} @{safe_debit:.2f} LMT"
    )


def _time_to_expiry_years(timestamp: dt.datetime, expiration: dt.date) -> float:
    if timestamp.tzinfo is None:
        ts_et = timestamp.replace(tzinfo=dt.timezone.utc).astimezone(EASTERN)
    else:
        ts_et = timestamp.astimezone(EASTERN)
    close = market_close_time(expiration)
    if isinstance(close, dt.datetime):
        close_dt = close.astimezone(EASTERN) if close.tzinfo else close.replace(tzinfo=EASTERN)
    else:
        close_dt = dt.datetime.combine(expiration, close, tzinfo=EASTERN)
    seconds = (close_dt - ts_et).total_seconds()
    return max(MIN_T_YEARS, seconds / (365.0 * 24.0 * 3600.0))


def _normalize_iv(raw_iv: Any) -> float | None:
    iv = _finite_float(raw_iv)
    if iv is None or iv <= 0.0:
        return None
    if iv > 3.0:
        return iv / 100.0
    return iv


def _has_usable_greeks(quote: OptionQuote) -> bool:
    vals = (
        _finite_float(quote.delta),
        _finite_float(quote.gamma),
        _finite_float(quote.theta),
        _finite_float(quote.vega),
    )
    if any(v is None for v in vals):
        return False
    return any(v != 0.0 for v in vals)


def _normalize_legs(
    quotes: Sequence[OptionQuote],
    *,
    spot: float,
    t_years: float,
    risk_free_rate: float,
    active_radius: float,
) -> tuple[dict[float, _NormalizedLeg], dict[float, _NormalizedLeg]]:
    calls: dict[float, _NormalizedLeg] = {}
    puts: dict[float, _NormalizedLeg] = {}

    for q in quotes:
        side = q.option_type
        if side not in ("CALL", "PUT"):
            continue
        strike_raw = _finite_float(q.strike)
        bid = _finite_float(q.bid)
        ask = _finite_float(q.ask)
        if strike_raw is None or bid is None or ask is None:
            continue
        if bid < 0.0 or bid > ask:
            continue

        strike = _normalize_strike(strike_raw)
        mark = _finite_float(q.mark)
        if mark is None or mark <= 0.0:
            if bid >= 0.0 and ask > 0.0:
                mark = (bid + ask) / 2.0
            elif mark is None or mark < 0.0:
                mark = 0.0

        sigma = _normalize_iv(q.iv)
        in_compute_range = abs(strike - spot) <= active_radius + 1e-4

        if sigma is None and in_compute_range and mark > 0.0 and spot > 0.0 and strike > 0.0:
            solved = implied_vol(mark, spot, strike, t_years, risk_free_rate, side)
            if solved is not None and math.isfinite(solved) and solved > 0.0:
                sigma = float(solved)

        if _has_usable_greeks(q):
            delta = float(q.delta)
            gamma = float(q.gamma)
            theta = float(q.theta)
            vega = float(q.vega)
        elif in_compute_range and sigma is not None and spot > 0.0 and strike > 0.0:
            delta = _safe_float(bs_delta(spot, strike, t_years, risk_free_rate, sigma, side))
            gamma = _safe_float(bs_gamma(spot, strike, t_years, risk_free_rate, sigma))
            theta = _safe_float(bs_theta(spot, strike, t_years, risk_free_rate, sigma, side))
            vega = _safe_float(bs_vega(spot, strike, t_years, risk_free_rate, sigma))
        else:
            delta = gamma = theta = vega = 0.0

        leg = _NormalizedLeg(
            strike=strike,
            bid=bid,
            ask=ask,
            mark=mark,
            sigma=sigma,
            delta=delta,
            gamma=gamma,
            theta=theta,
            vega=vega,
        )
        if side == "CALL":
            calls[strike] = leg
        else:
            puts[strike] = leg

    return calls, puts


def _apply_mispricing_z(row_cells: list[FlyCell]) -> None:
    if len(row_cells) < 3:
        return

    entries: list[tuple[FlyCell, float]] = []
    for i in range(1, len(row_cells) - 1):
        prev_cell = row_cells[i - 1]
        cur_cell = row_cells[i]
        next_cell = row_cells[i + 1]
        left_gap = cur_cell.center - prev_cell.center
        right_gap = next_cell.center - cur_cell.center
        if left_gap > 0.0 and abs(left_gap - right_gap) <= 1e-4:
            residual = cur_cell.debit - 0.5 * (prev_cell.debit + next_cell.debit)
            entries.append((cur_cell, residual))

    if not entries:
        return

    residuals = [r for _, r in entries]
    med = float(statistics.median(residuals))
    mad = float(statistics.median(abs(r - med) for r in residuals)) * _MAD_SCALE
    if mad >= 1e-4:
        scale = mad
    else:
        scale = float(statistics.pstdev(residuals)) if len(residuals) > 1 else 0.0

    for cell, residual in entries:
        if scale >= 1e-4:
            cell.mispricing_z = round((residual - med) / scale, 2)
        else:
            cell.mispricing_z = 0.0


def _compute_convexity_score(
    *,
    side: Literal["CALL", "PUT"],
    center: float,
    spot: float,
    width: int,
    debit: float,
    spread: float,
    rr: float | None,
    expected_move_1s: float | None,
    mispricing_z: float | None,
) -> int:
    # Cost/Width (0-4 pts)
    ratio = debit / width if width > 0 else 0.0
    eps = 1e-9
    if debit <= 0.0:
        cost_pts = 0.0
    elif 0.02 - eps <= ratio <= 0.10 + eps:
        cost_pts = 4.0
    elif 0.10 + eps < ratio <= 0.14 + eps:
        cost_pts = 3.0
    elif 0.14 + eps < ratio <= 0.20 + eps:
        cost_pts = 2.0
    elif 0.20 + eps < ratio <= 0.30 + eps:
        cost_pts = 1.0
    else:
        cost_pts = 0.0

    # R:R (0-2.5 pts)
    if rr is None or rr <= 2.0:
        rr_pts = 0.0
    elif rr < 4.0:
        rr_pts = 0.5 * (rr - 2.0) / 2.0
    elif rr < 10.0:
        rr_pts = 0.5 + 2.0 * (rr - 4.0) / 6.0
    else:
        rr_pts = 2.5

    # Spread/Liquidity (0-2 pts)
    rel_spread = spread / max(debit, 0.10)
    if rel_spread <= 0.35:
        spread_pts = 2.0
    elif rel_spread <= 0.80:
        spread_pts = 1.0
    else:
        spread_pts = 0.0

    # Geometry/Mispricing bonus (0-1.5 pts)
    bonus_pts = 0.0
    is_otm = (side == "CALL" and center > spot) or (side == "PUT" and center < spot)
    if is_otm and expected_move_1s is not None and expected_move_1s > 0.0:
        dist = abs(center - spot)
        if 0.15 * expected_move_1s <= dist <= 1.25 * expected_move_1s:
            bonus_pts += 1.0
    if mispricing_z is not None and mispricing_z <= -1.0:
        bonus_pts += 0.5

    total = round(cost_pts + rr_pts + spread_pts + bonus_pts)
    return max(1, min(10, int(total)))


@lru_cache(maxsize=1)
def _load_default_bg_config() -> AppConfig | None:
    if not _DEFAULT_CONFIG_PATH.exists():
        return None
    try:
        return load_config(_DEFAULT_CONFIG_PATH, env_file=os.devnull)
    except Exception:
        return None


def _describe_vix_regime(vix: float, buckets: Sequence[Any]) -> str:
    ordered = sorted(buckets, key=lambda b: b.vix_max)
    for idx, bucket in enumerate(ordered):
        if vix < bucket.vix_max:
            if idx == 0:
                return f"VIX < {bucket.vix_max:g}"
            prev = ordered[idx - 1].vix_max
            if bucket.vix_max >= 999:
                return f"VIX >= {prev:g}"
            return f"{prev:g} <= VIX < {bucket.vix_max:g}"
    return f"VIX >= {ordered[-1].vix_max:g}"


def _build_bg_overlay(
    *,
    snapshot: ChainSnapshot,
    cfg: AppConfig | None,
    cells_by_side: dict[Literal["CALL", "PUT"], dict[str, dict[str, FlyCell]]],
) -> dict[str, Any]:
    overlay: dict[str, Any] = {
        "enabled": True,
        "available": cfg is not None,
        "selection_method": cfg.entry.strike_selection_method if cfg is not None else None,
        "vix_regime": None,
        "active_vix_widths": [],
        "call_pick": None,
        "put_pick": None,
        "picks": {"CALL": None, "PUT": None},
    }
    if cfg is None:
        return overlay

    vix = _finite_float(snapshot.vix)
    buckets = cfg.strategy.vix_width_buckets
    if vix is not None and vix > 0.0 and buckets:
        try:
            widths, _sigmas = resolve_wing_widths_for_vix(vix, buckets)
            overlay["active_vix_widths"] = list(widths)
            overlay["vix_regime"] = _describe_vix_regime(vix, buckets)
        except Exception:
            pass

    errors: dict[str, str] = {}
    for side in ("CALL", "PUT"):
        try:
            result = select_entry_candidate(
                quotes=snapshot.quotes,
                spot=snapshot.spot,
                direction=side,
                vix=vix,
                config=cfg,
                asset=snapshot.underlying,
            )
            cand = result.candidate
            if cand is None:
                continue
            width_key = str(cand.wing_width)
            strike_key = _strike_key(cand.center_strike)
            matched_cell = cells_by_side[side].get(width_key, {}).get(strike_key)
            if matched_cell is not None:
                matched_cell.is_bg_pick = True
            summary = {
                "side": side,
                "width": cand.wing_width,
                "center": cand.center_strike,
                "lower": cand.lower_strike,
                "upper": cand.upper_strike,
                "debit": round(cand.cost, 4),
                "rr": round(cand.reward_risk, 2),
                "score": matched_cell.score if matched_cell is not None else None,
            }
            overlay["picks"][side] = summary
            overlay["call_pick" if side == "CALL" else "put_pick"] = summary
        except Exception as exc:
            errors[side] = str(exc)

    if errors:
        overlay["errors"] = errors
    return overlay


def _atm_expected_move(
    *,
    spot: float,
    vix: float | None,
    atm_strike: float | None,
    calls: dict[float, _NormalizedLeg],
    puts: dict[float, _NormalizedLeg],
) -> float | None:
    if vix is not None and vix > 0.0 and spot > 0.0:
        em = vix_expected_move(vix, spot)
        return em if math.isfinite(em) else None
    if atm_strike is None or spot <= 0.0:
        return None
    sigmas = [
        leg.sigma
        for leg in (calls.get(atm_strike), puts.get(atm_strike))
        if leg is not None and leg.sigma is not None and leg.sigma > 0.0
    ]
    if not sigmas:
        return None
    atm_sigma = sum(sigmas) / len(sigmas)
    em = spot * atm_sigma / math.sqrt(_TRADING_DAYS_PER_YEAR)
    return em if math.isfinite(em) else None


def compute_fly_surface(
    snapshot: ChainSnapshot,
    *,
    widths: Sequence[int] = DEFAULT_WIDTHS,
    strike_range: float = 150.0,
    include_bg_overlay: bool = True,
    bg_config: AppConfig | None = None,
    risk_free_rate: float = 0.045,
) -> FlySurfacePayload:
    """Compute the full (side, width, center) butterfly surface for a snapshot."""
    spot = _safe_float(snapshot.spot, 0.0)
    vix = _finite_float(snapshot.vix)
    open_spot = _finite_float(snapshot.open_spot)
    unique_widths = sorted({int(w) for w in widths if w > 0})
    max_width = max(unique_widths, default=0)
    effective_range = max(0.0, float(strike_range))
    active_radius = effective_range + max_width

    t_years = _time_to_expiry_years(snapshot.timestamp, snapshot.expiration)
    calls_by_strike, puts_by_strike = _normalize_legs(
        snapshot.quotes,
        spot=spot,
        t_years=t_years,
        risk_free_rate=risk_free_rate,
        active_radius=active_radius,
    )

    all_strikes = sorted(set(calls_by_strike.keys()) | set(puts_by_strike.keys()))
    center_strikes = [
        s
        for s in all_strikes
        if (spot - effective_range - 1e-4) <= s <= (spot + effective_range + 1e-4)
    ]

    atm_pool = center_strikes or all_strikes
    atm_strike = min(atm_pool, key=lambda s: (abs(s - spot), s)) if atm_pool else None

    expected_move_1s = _atm_expected_move(
        spot=spot,
        vix=vix,
        atm_strike=atm_strike,
        calls=calls_by_strike,
        puts=puts_by_strike,
    )
    sigma_low = round(spot - expected_move_1s, 2) if expected_move_1s is not None else None
    sigma_high = round(spot + expected_move_1s, 2) if expected_move_1s is not None else None

    side_legs: dict[Literal["CALL", "PUT"], dict[float, _NormalizedLeg]] = {
        "CALL": calls_by_strike,
        "PUT": puts_by_strike,
    }
    cells_by_side: dict[Literal["CALL", "PUT"], dict[str, dict[str, FlyCell]]] = {
        "CALL": {str(w): {} for w in unique_widths},
        "PUT": {str(w): {} for w in unique_widths},
    }

    for side in ("CALL", "PUT"):
        legs = side_legs[side]
        for width in unique_widths:
            width_key = str(width)
            row_cells: list[FlyCell] = []
            for center in center_strikes:
                center_leg = legs.get(center)
                if center_leg is None:
                    continue
                lower = _normalize_strike(center - width)
                upper = _normalize_strike(center + width)
                lower_leg = legs.get(lower)
                upper_leg = legs.get(upper)
                if lower_leg is None or upper_leg is None:
                    continue

                debit = lower_leg.mark - 2.0 * center_leg.mark + upper_leg.mark
                ask = lower_leg.ask + upper_leg.ask - 2.0 * center_leg.bid
                bid = lower_leg.bid + upper_leg.bid - 2.0 * center_leg.ask
                spread = max(0.0, ask - bid)
                pct_width = (debit / width) * 100.0
                max_profit = (width - debit) * 100.0
                risk = debit * 100.0
                rr_raw = (width - debit) / debit if debit > 0.001 else None
                lower_be = lower + debit
                upper_be = upper - debit

                delta = lower_leg.delta - 2.0 * center_leg.delta + upper_leg.delta
                gamma = lower_leg.gamma - 2.0 * center_leg.gamma + upper_leg.gamma
                theta = lower_leg.theta - 2.0 * center_leg.theta + upper_leg.theta
                vega = lower_leg.vega - 2.0 * center_leg.vega + upper_leg.vega
                iv = (
                    round(center_leg.sigma * 100.0, 2)
                    if center_leg.sigma is not None and center_leg.sigma > 0.0
                    else None
                )
                is_ten_pct = 0.0 < debit <= 0.10 * width + 1e-9

                cell = FlyCell(
                    side=side,
                    center=center,
                    width=width,
                    lower=lower,
                    upper=upper,
                    debit=debit,
                    ask=ask,
                    bid=bid,
                    spread=spread,
                    pct_width=pct_width,
                    max_profit=max_profit,
                    risk=risk,
                    rr=rr_raw,
                    lower_be=lower_be,
                    upper_be=upper_be,
                    delta=delta,
                    gamma=gamma,
                    theta=theta,
                    vega=vega,
                    iv=iv,
                    score=1,
                    mispricing_z=None,
                    is_ten_pct_rule=is_ten_pct,
                    is_bg_pick=False,
                    tos_order=format_tos_order(
                        snapshot.underlying,
                        snapshot.expiration,
                        lower,
                        center,
                        upper,
                        side,
                        debit,
                    ),
                )
                row_cells.append(cell)

            _apply_mispricing_z(row_cells)

            for cell in row_cells:
                cell.score = _compute_convexity_score(
                    side=side,
                    center=cell.center,
                    spot=spot,
                    width=width,
                    debit=cell.debit,
                    spread=cell.spread,
                    rr=cell.rr,
                    expected_move_1s=expected_move_1s,
                    mispricing_z=cell.mispricing_z,
                )
                cell.debit = round(cell.debit, 4)
                cell.ask = round(cell.ask, 4)
                cell.bid = round(cell.bid, 4)
                cell.spread = round(cell.spread, 4)
                cell.pct_width = round(cell.pct_width, 2)
                cell.max_profit = round(cell.max_profit, 2)
                cell.risk = round(cell.risk, 2)
                cell.rr = round(cell.rr, 2) if cell.rr is not None else None
                cell.lower_be = round(cell.lower_be, 2)
                cell.upper_be = round(cell.upper_be, 2)
                cell.delta = round(cell.delta, 6)
                cell.gamma = round(cell.gamma, 6)
                cell.theta = round(cell.theta, 6)
                cell.vega = round(cell.vega, 6)
                cells_by_side[side][width_key][_strike_key(cell.center)] = cell

    if include_bg_overlay:
        cfg = bg_config if bg_config is not None else _load_default_bg_config()
        overlay = _build_bg_overlay(
            snapshot=snapshot,
            cfg=cfg,
            cells_by_side=cells_by_side,
        )
    else:
        overlay = {
            "enabled": False,
            "available": False,
            "selection_method": None,
            "vix_regime": None,
            "active_vix_widths": [],
            "call_pick": None,
            "put_pick": None,
            "picks": {"CALL": None, "PUT": None},
        }

    calls_dict = {
        wk: {sk: cell.to_dict() for sk, cell in row.items()}
        for wk, row in cells_by_side["CALL"].items()
    }
    puts_dict = {
        wk: {sk: cell.to_dict() for sk, cell in row.items()}
        for wk, row in cells_by_side["PUT"].items()
    }

    dte = (
        snapshot.dte
        if snapshot.dte is not None
        else max(0, (snapshot.expiration - snapshot.session_date).days)
    )
    spot_change = round(spot - open_spot, 2) if open_spot is not None else None
    time_et = snapshot.timestamp.astimezone(EASTERN).strftime("%H:%M:%S")

    return FlySurfacePayload(
        source=snapshot.source,
        underlying=snapshot.underlying,
        session_date=snapshot.session_date.isoformat(),
        expiration=snapshot.expiration.isoformat(),
        dte=dte,
        expiration_label=format_expiration_label(snapshot.expiration, snapshot.session_date),
        timestamp=snapshot.timestamp.isoformat(),
        time_et=time_et,
        spot=round(spot, 2),
        open_spot=round(open_spot, 2) if open_spot is not None else None,
        spot_change=spot_change,
        vix=round(vix, 2) if vix is not None else None,
        xsp_approx=round(spot / 10.0, 2),
        atm_strike=atm_strike,
        expected_move_1s=round(expected_move_1s, 2) if expected_move_1s is not None else None,
        sigma_low=sigma_low,
        sigma_high=sigma_high,
        strikes=center_strikes,
        widths=unique_widths,
        calls=calls_dict,
        puts=puts_dict,
        butterfly_guy_overlay=overlay,
    )
