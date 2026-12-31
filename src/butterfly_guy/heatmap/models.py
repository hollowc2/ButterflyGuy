"""Shared data contracts for the SPX Butterfly Fly-Surface Heatmap."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from butterfly_guy.data.schemas import OptionQuote

DEFAULT_WIDTHS: tuple[int, ...] = (10, 15, 20, 25, 30, 35, 40, 45, 50)

VALUE_MODES: tuple[dict[str, str], ...] = (
    {
        "id": "debit",
        "label": "Long/Debit",
        "short_label": "Debit",
        "description": (
            "Butterfly mark debit (lower + upper - 2*center). "
            "Red highlights <=3% width or mispriced cheap cells."
        ),
    },
    {
        "id": "pct_width",
        "label": "% of Width",
        "short_label": "% Width",
        "description": "Debit as a percentage of wing width. Ernie's 10% rule targets 3%-10%.",
    },
    {
        "id": "rr",
        "label": "Reward / Risk",
        "short_label": "R:R",
        "description": "Expiration max profit divided by debit ((width - debit) / debit).",
    },
    {
        "id": "score",
        "label": "Convexity Score",
        "short_label": "Score",
        "description": (
            "Composite 1-10 score combining 10% rule, R:R, "
            "spread liquidity, and structural geometry."
        ),
    },
    {
        "id": "mispricing",
        "label": "Surface Mispricing",
        "short_label": "Z-Score",
        "description": (
            "Robust z-score versus adjacent strikes in the same width row "
            "(negative = cheaper than neighbors)."
        ),
    },
    {
        "id": "spread",
        "label": "Bid-Ask Spread",
        "short_label": "Spread",
        "description": "Composite butterfly bid-ask spread (fly_ask - fly_bid).",
    },
)


def sanitize_json(value: Any) -> Any:
    """Recursively convert non-finite floats (NaN/Inf) to None for strict JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json(v) for v in value]
    return value


def format_expiration_label(expiration: dt.date, session_date: dt.date) -> str:
    """Format expiration like '(0) Dec 28' or '(2) Dec 30'."""
    dte = max(0, (expiration - session_date).days)
    return f"({dte}) {expiration.strftime('%b')} {expiration.day}"


@dataclass
class ChainSnapshot:
    """A single point-in-time option chain snapshot normalized across adapters."""

    source: str
    underlying: str
    session_date: dt.date
    expiration: dt.date
    timestamp: dt.datetime
    spot: float
    vix: float | None = None
    open_spot: float | None = None
    quotes: list[OptionQuote] = field(default_factory=list)
    dte: int | None = None
    vix_timestamp: dt.datetime | None = None
    iv_unit: Literal["percent", "decimal", "auto"] = "auto"
    available_greeks: frozenset[str] | None = None
    is_live: bool = False

    def __post_init__(self) -> None:
        if self.timestamp.tzinfo is None:
            self.timestamp = self.timestamp.replace(tzinfo=dt.timezone.utc)
        else:
            self.timestamp = self.timestamp.astimezone(dt.timezone.utc)
        if self.vix_timestamp is not None:
            if self.vix_timestamp.tzinfo is None:
                self.vix_timestamp = self.vix_timestamp.replace(tzinfo=dt.timezone.utc)
            else:
                self.vix_timestamp = self.vix_timestamp.astimezone(dt.timezone.utc)
        if self.dte is None:
            self.dte = max(0, (self.expiration - self.session_date).days)


@dataclass
class TimelineFrame:
    """Metadata for one scrubber position inside a session timeline."""

    idx: int
    ts: str
    time_et: str
    minutes_from_open: float
    spot: float
    vix: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json(asdict(self))


@dataclass
class SessionTimeline:
    """Full intraday scrubber timeline and available expirations for a session."""

    source: str
    underlying: str
    session_date: str
    expiration: str
    expirations: list[dict[str, Any]]
    open_spot: float | None
    high_spot: float | None
    high_idx: int | None
    low_spot: float | None
    low_idx: int | None
    close_spot: float | None
    frames: list[TimelineFrame]

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json(asdict(self))


@dataclass
class SessionSummary:
    """Summary entry returned by /api/sessions."""

    source: str
    session_date: str
    underlying: str
    expirations: list[str]
    frame_count: int | None = None
    sides: list[str] = field(default_factory=lambda: ["CALL", "PUT"])

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json(asdict(self))


@dataclass
class FlyCell:
    """Computed metrics for one (side, width, center) butterfly cell."""

    side: Literal["CALL", "PUT"]
    center: float
    width: int
    lower: float
    upper: float
    debit: float
    ask: float
    bid: float
    spread: float
    pct_width: float
    max_profit: float
    risk: float
    rr: float | None
    lower_be: float | None
    upper_be: float | None
    delta: float
    gamma: float
    theta: float
    vega: float
    iv: float | None
    score: int
    mispricing_z: float | None
    is_ten_pct_rule: bool
    is_bg_pick: bool
    tos_order: str | None
    is_actionable: bool = True
    root: str = "SPX"
    lower_symbol: str = ""
    center_symbol: str = ""
    upper_symbol: str = ""

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json(asdict(self))


@dataclass
class FlySurfacePayload:
    """Complete JSON payload served by /api/surface and /api/live/surface."""

    source: str
    underlying: str
    session_date: str
    expiration: str
    dte: int
    expiration_label: str
    timestamp: str
    time_et: str
    spot: float
    open_spot: float | None
    spot_change: float | None
    vix: float | None
    xsp_approx: float
    atm_strike: float | None
    expected_move_1s: float | None
    sigma_low: float | None
    sigma_high: float | None
    strikes: list[float]
    widths: list[int]
    calls: dict[str, dict[str, dict[str, Any]]]
    puts: dict[str, dict[str, dict[str, Any]]]
    butterfly_guy_overlay: dict[str, Any]
    vix_timestamp: str | None = None
    chain_age_seconds: float | None = None
    vix_age_seconds: float | None = None
    freshness_status: Literal["live", "delayed", "stale", "closed", "replay"] = "replay"
    is_live_mode: bool = False
    t_years: float | None = None
    risk_free_rate: float = 0.045
    value_modes: list[dict[str, str]] = field(
        default_factory=lambda: [dict(m) for m in VALUE_MODES]
    )

    def to_dict(self) -> dict[str, Any]:
        return sanitize_json(asdict(self))
