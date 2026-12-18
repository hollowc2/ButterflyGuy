"""Shared data contracts, constants, and redaction helpers for fill-aware replay.

All timestamps are timezone-aware UTC ``datetime`` objects (or ISO-8601 UTC strings
with explicit ``source_precision_s`` in serialized events). Session keys are ET trading
dates formatted as ``YYYY-MM-DD``.

This module defines strict type separation between:
- ``RecordedSessionEvidence`` (Mode 1: recorded reconstruction)
- ``SimulationInput`` (Mode 2: independent simulation, containing zero live outcomes,
  zero live selected symbols, zero live fills, and zero live exit signals).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path
from typing import Any, Literal

from butterfly_guy.core.config import AppConfig
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote

MULTIPLIER = 100.0
CONTRACTS_PER_SIDE = 4
CONTRACTS_ROUND_TRIP = 8
PRICE_EPS = 1e-6
CASH_TOLERANCE_USD = 0.01
SCHEMA_VERSION = "fill_aware_v1"

EVENT_STAGE_ORDER: dict[str, int] = {
    "entry": 10,
    "execution": 20,
    "monitor": 30,
    "exit": 40,
    "halt": 50,
    "intervention": 55,
    "settlement": 60,
    "coverage": 70,
    "accounting": 80,
}

EVENT_CATEGORY_SUBORDER: dict[str, int] = {
    "entry_step_submitted": 10,
    "entry_filled": 20,
    "entry_step_unfilled": 30,
    "restart_reset": 10,
    "monitor_armed": 20,
    "exit_signal": 10,
    "exit_attempt": 20,
    "cash_settled": 10,
    "unresolved": 10,
}


def event_causal_rank(stage: str, category: str) -> tuple[int, int]:
    """Return canonical causal tie-break rank for equal-timestamp ledger events."""
    return (
        EVENT_STAGE_ORDER.get(stage, 99),
        EVENT_CATEGORY_SUBORDER.get(category, 50),
    )

ReplayMode = Literal["recorded_reconstruction", "independent_simulation"]
AvailabilityPolicy = Literal["wait_for_complete", "fixed_clock_causal", "recorded_snapshot_ts"]
PrevClosePolicy = Literal[
    "trading_day_only",
    "latest_prior_row",
    "strict_prev_trading_day_reject",
]
EntryPolicyMode = Literal["session_profile", "ask", "mid_walk"]
FillPolicy = Literal["touch_only", "mid_cross_deterministic"]
ArmingPolicy = Literal[
    "live_ge_breakeven",
    "strict_gt_entry",
    "live_restart_persisted_gt_entry",
]
MonitorCadence = Literal["raw", "downsample_1m_le", "downsample_1m_first", "db_1m"]

EventStage = Literal[
    "entry",
    "execution",
    "monitor",
    "exit",
    "settlement",
    "accounting",
    "coverage",
    "halt",
    "intervention",
]

OutcomeStatus = Literal[
    "confirmed_no_entry",
    "blocked",
    "rejected",
    "canceled",
    "partial",
    "unfilled",
    "open",
    "closed",
    "settled",
    "unknown",
]

_REDACTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "raw_account_number_json",
        re.compile(
            r'"(?:accountNumber|account_id|hashValue)"\s*:\s*"?(?!<REDACTED>|sha256:|null|None|""|\'\')[A-Za-z0-9_-]{6,}',
            re.IGNORECASE,
        ),
    ),
    (
        "raw_order_id_json",
        re.compile(
            r'"(?:orderId|order_id|broker_order_id|activityId|executionId)"\s*:\s*"?(?!sha256:|null|None|<REDACTED>|PAPER|SIM)[A-Za-z0-9_-]{6,}',
            re.IGNORECASE,
        ),
    ),
    (
        "secret_token_assignment",
        re.compile(
            r'(?:refresh_token|access_token|DISCORD_WEBHOOK_URL|TELEGRAM_BOT_TOKEN|POSTGRES_PASSWORD|SCHWAB_SECRET_KEY|SCHWAB_API_KEY)\s*[:=]\s*"?(?!<REDACTED>|""|null)[A-Za-z0-9_:/.-]{12,}',
            re.IGNORECASE,
        ),
    ),
)

_OCC_SYMBOL_RE = re.compile(r"^SPXW\s+(\d{6})([CP])(\d{8})$")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, dt.datetime):
        if obj.tzinfo is None or obj.utcoffset() is None:
            raise ValueError(f"naive datetime cannot be serialized: {obj!r}")
        return obj.astimezone(dt.timezone.utc).isoformat()
    if isinstance(obj, (dt.date, dt.time)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def canonical_dumps(payload: Any, *, indent: int | None = 2) -> str:
    """Serialize payload deterministically with sorted keys."""
    if indent is None:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            default=_json_default,
        )
    return json.dumps(
        payload,
        sort_keys=True,
        indent=indent,
        default=_json_default,
    ) + "\n"


def canonical_sha256(payload: Any) -> str:
    """Return SHA-256 hex digest of compact canonical JSON serialization."""
    raw = canonical_dumps(payload, indent=None).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def assert_redacted(text: str, *, context: str = "output") -> None:
    """Raise ValueError if any unredacted broker/secret identifier pattern matches."""
    for name, pattern in _REDACTION_PATTERNS:
        match = pattern.search(text)
        if match:
            raise ValueError(
                f"redaction guard triggered ({name}) in {context}: snippet={match.group(0)[:48]!r}"
            )


def parse_occ_spxw_symbol(symbol: str) -> tuple[dt.date, Literal["CALL", "PUT"], float] | None:
    """Parse ``SPXW  YYMMDD[C|P]SSSSSSSS`` into ``(expiration, direction, strike)``."""
    m = _OCC_SYMBOL_RE.match(symbol.strip())
    if not m:
        return None
    yymmdd, cp, strike_raw = m.groups()
    exp = dt.datetime.strptime(yymmdd, "%y%m%d").date()
    direction: Literal["CALL", "PUT"] = "CALL" if cp == "C" else "PUT"
    strike = int(strike_raw) / 1000.0
    return exp, direction, strike


@dataclass(frozen=True)
class FlySpec:
    """Canonical 1/-2/1 butterfly contract specification."""

    underlying: str
    expiration: dt.date
    direction: Literal["CALL", "PUT"]
    wing_width: int
    lower_strike: float
    center_strike: float
    upper_strike: float
    lower_symbol: str = ""
    center_symbol: str = ""
    upper_symbol: str = ""
    quantity: int = 1

    def __post_init__(self) -> None:
        if self.wing_width <= 0 or self.quantity <= 0:
            raise ValueError(f"invalid width/quantity on FlySpec: {self}")
        if not (
            abs((self.center_strike - self.lower_strike) - self.wing_width) <= PRICE_EPS
            and abs((self.upper_strike - self.center_strike) - self.wing_width) <= PRICE_EPS
        ):
            raise ValueError(f"non-symmetric butterfly strikes: {self}")
        for strike, sym in (
            (self.lower_strike, self.lower_symbol),
            (self.center_strike, self.center_symbol),
            (self.upper_strike, self.upper_symbol),
        ):
            if not sym:
                continue
            parsed = parse_occ_spxw_symbol(sym)
            if parsed is not None:
                exp, opt_type, parsed_strike = parsed
                if (
                    exp != self.expiration
                    or opt_type != self.direction
                    or abs(parsed_strike - strike) > PRICE_EPS
                ):
                    raise ValueError(
                        f"OCC symbol {sym!r} mismatches FlySpec leg "
                        f"({self.expiration}, {self.direction}, {strike})"
                    )

    @property
    def strikes_label(self) -> str:
        return f"{self.lower_strike:.0f}/{self.center_strike:.0f}/{self.upper_strike:.0f}"

    @property
    def symbols(self) -> tuple[str, str, str]:
        return (self.lower_symbol, self.center_symbol, self.upper_symbol)

    def to_candidate(
        self,
        *,
        cost: float = 0.0,
        ask: float = 0.0,
        spot_price: float = 0.0,
        lower_quote: OptionQuote | None = None,
        center_quote: OptionQuote | None = None,
        upper_quote: OptionQuote | None = None,
    ) -> ButterflyCandidate:
        """Convert into a ``ButterflyCandidate`` for runtime pure helpers."""
        max_profit = max(0.0, float(self.wing_width) - cost)
        rr = max_profit / cost if cost > 0 else 0.0
        if self.direction == "CALL":
            lower_be = self.lower_strike + cost
            upper_be = self.upper_strike - cost
        else:
            lower_be = self.lower_strike + cost
            upper_be = self.upper_strike - cost
        return ButterflyCandidate(
            direction=self.direction,
            wing_width=self.wing_width,
            center_strike=self.center_strike,
            lower_strike=self.lower_strike,
            upper_strike=self.upper_strike,
            cost=cost,
            max_profit=max_profit,
            reward_risk=rr,
            lower_be=lower_be,
            upper_be=upper_be,
            distance_from_spot=abs(self.center_strike - spot_price) if spot_price else 0.0,
            spot_price=spot_price,
            ask=ask,
            lower_symbol=self.lower_symbol,
            center_symbol=self.center_symbol,
            upper_symbol=self.upper_symbol,
            lower_quote=lower_quote,
            center_quote=center_quote,
            upper_quote=upper_quote,
        )

    @classmethod
    def from_candidate(
        cls,
        candidate: ButterflyCandidate,
        *,
        underlying: str = "SPX",
        expiration: dt.date,
        quantity: int = 1,
    ) -> FlySpec:
        return cls(
            underlying=underlying,
            expiration=expiration,
            direction=candidate.direction,
            wing_width=int(candidate.wing_width),
            lower_strike=float(candidate.lower_strike),
            center_strike=float(candidate.center_strike),
            upper_strike=float(candidate.upper_strike),
            lower_symbol=candidate.lower_symbol or (
                candidate.lower_quote.symbol if candidate.lower_quote else ""
            ),
            center_symbol=candidate.center_symbol or (
                candidate.center_quote.symbol if candidate.center_quote else ""
            ),
            upper_symbol=candidate.upper_symbol or (
                candidate.upper_quote.symbol if candidate.upper_quote else ""
            ),
            quantity=quantity,
        )


@dataclass(frozen=True)
class LegQuote:
    """Normalized option leg quote with explicit timing provenance."""

    symbol: str
    strike: float
    option_type: Literal["CALL", "PUT"]
    expiration: dt.date
    bid: float
    ask: float
    mark: float
    open_interest: int = 0
    volume: int = 0
    iv: float = 0.0
    event_ts: dt.datetime | None = None
    snapshot_ts: dt.datetime | None = None
    receipt_ts: dt.datetime | None = None
    source: str = "unknown"
    is_proxy: bool = False

    def to_option_quote(self, underlying: str = "SPX") -> OptionQuote:
        return OptionQuote(
            symbol=self.symbol,
            underlying=underlying,
            expiration=self.expiration,
            strike=self.strike,
            option_type=self.option_type,
            bid=self.bid,
            ask=self.ask,
            mark=self.mark,
            volume=self.volume,
            open_interest=self.open_interest,
            iv=self.iv,
        )


@dataclass(frozen=True)
class FlyQuoteSnapshot:
    """Three-leg butterfly quote observation validated for contract identity and causality."""

    fly: FlySpec
    lower: LegQuote
    center: LegQuote
    upper: LegQuote
    event_ts: dt.datetime | None
    snapshot_ts: dt.datetime | None
    receipt_ts: dt.datetime
    source: str
    spot_price: float | None = None
    is_valid: bool = True
    rejection_reasons: tuple[str, ...] = ()
    is_proxy: bool = False
    selection_conditioned: bool = False
    has_bid_ask: bool = True
    poll_ts: dt.datetime | None = None

    @property
    def decision_ts(self) -> dt.datetime:
        return self.poll_ts if self.poll_ts is not None else self.receipt_ts

    @property
    def composite_bid(self) -> float:
        return self.lower.bid + self.upper.bid - 2.0 * self.center.ask

    @property
    def composite_ask(self) -> float:
        return self.lower.ask + self.upper.ask - 2.0 * self.center.bid

    @property
    def composite_mark(self) -> float:
        return self.lower.mark - 2.0 * self.center.mark + self.upper.mark

    @property
    def composite_mid(self) -> float:
        return (self.composite_bid + self.composite_ask) / 2.0

    @property
    def negative_composite_bid(self) -> bool:
        return self.has_bid_ask and self.composite_bid < -PRICE_EPS

    @property
    def composite_crossed(self) -> bool:
        return self.has_bid_ask and self.composite_bid > self.composite_ask + PRICE_EPS


@dataclass(frozen=True)
class ChainSnapshot:
    """One full option-chain snapshot bundled with spot/VIX and availability timestamps."""

    session_key: str
    snapshot_ts: dt.datetime
    receipt_ts: dt.datetime
    event_ts: dt.datetime | None
    spot_price: float
    vix_price: float | None
    vix_ts: dt.datetime | None
    quotes: tuple[LegQuote, ...]
    source: str
    timing_basis: str
    has_gateway_ages: bool = False
    is_proxy: bool = False
    proxy_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionProfile:
    """Pre-open knowable configuration and execution settings for one session."""

    session_key: str
    underlying: str = "SPX"
    entry_pricing: Literal["ask", "mid_walk"] = "ask"
    exit_pricing: Literal["bid_ladder", "mid_capped_ladder", "mid_walk"] = "bid_ladder"
    live_test_max_debit: float | None = 4.00
    paper_max_entry_debit: float | None = None
    commission_per_contract: float = 1.22
    entry_start_time: str = "07:00"
    entry_end_time: str = "07:45"
    entry_timezone: str = "America/Los_Angeles"
    market_close_et: dt.time = dt.time(16, 0)
    price_ladder_step: float = 0.10
    price_ladder_steps: int = 4
    retry_interval_seconds: int = 20
    order_timeout_seconds: int = 300
    entry_walk_interval_seconds: int = 15
    entry_walk_timeout_seconds: int = 120
    live_test_quote_max_age_seconds: float = 10.0
    monitor_start_delay_s: float = 0.0
    deployed_sha: str | None = None


@dataclass(frozen=True)
class ScenarioConfig:
    """Explicit scenario knobs for single-axis causal ablations."""

    scenario_id: str = "primary_causal"
    availability_policy: AvailabilityPolicy = "wait_for_complete"
    prev_close_policy: PrevClosePolicy = "trading_day_only"
    entry_policy_mode: EntryPolicyMode = "session_profile"
    enforce_live_debit_cap: bool = True
    fill_policy: FillPolicy = "mid_cross_deterministic"
    allow_submit_quote_immediate_fill: bool = True
    arming_policy: ArmingPolicy = "live_ge_breakeven"
    monitor_cadence: MonitorCadence = "raw"
    apply_finding11_delay: bool = False
    allow_selection_conditioned_held_stream: bool = False
    max_entry_cycles_when_exhausted: int | None = None


@dataclass(frozen=True)
class ReplayEvent:
    """Chronological event record compatible with ``shared_schema.json``."""

    session_key: str
    mode: ReplayMode
    scenario_id: str
    source: str
    event_id: str
    decision_ts_utc: dt.datetime
    ts_precision_s: float
    category: str
    stage: EventStage
    side: Literal["ENTRY", "EXIT"] | None
    status: str
    hypothetical: bool
    selection_conditioned: bool
    details: dict[str, Any] = field(default_factory=dict)
    event_ts_utc: dt.datetime | None = None
    snapshot_ts_utc: dt.datetime | None = None
    receipt_ts_utc: dt.datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "mode": self.mode,
            "scenario_id": self.scenario_id,
            "source": self.source,
            "event_id": self.event_id,
            "ts_utc": self.decision_ts_utc.astimezone(dt.timezone.utc).isoformat(),
            "decision_ts_utc": self.decision_ts_utc.astimezone(dt.timezone.utc).isoformat(),
            "event_ts_utc": (
                self.event_ts_utc.astimezone(dt.timezone.utc).isoformat()
                if self.event_ts_utc is not None
                else None
            ),
            "snapshot_ts_utc": (
                self.snapshot_ts_utc.astimezone(dt.timezone.utc).isoformat()
                if self.snapshot_ts_utc is not None
                else None
            ),
            "receipt_ts_utc": (
                self.receipt_ts_utc.astimezone(dt.timezone.utc).isoformat()
                if self.receipt_ts_utc is not None
                else None
            ),
            "ts_precision_s": self.ts_precision_s,
            "category": self.category,
            "stage": self.stage,
            "side": self.side,
            "status": self.status,
            "hypothetical": self.hypothetical,
            "selection_conditioned": self.selection_conditioned,
            "details": self.details,
        }


@dataclass(frozen=True)
class OrderStepRecord:
    """Single order submission / cancel-replace step inside an order lifecycle."""

    step: int
    side: Literal["ENTRY", "EXIT"]
    rule: str
    submitted_ts: dt.datetime
    working_until_ts: dt.datetime
    limit_price: float
    unconstrained_limit: float
    requested_qty: int
    filled_qty: int
    residual_qty: int
    status: Literal[
        "FILLED",
        "PARTIAL",
        "CANCELED",
        "REJECTED",
        "EXPIRED",
        "BLOCKED",
        "INADEQUATE_COVERAGE",
    ]
    coverage_status: Literal["sufficient", "inadequate_coverage", "submit_quote_only"]
    intra_window_obs_count: int
    fill_ts: dt.datetime | None = None
    fill_price: float | None = None
    cancel_ts: dt.datetime | None = None
    submit_bid: float | None = None
    submit_mark: float | None = None
    submit_ask: float | None = None
    negative_composite_bid_observed: bool = False
    hypothetical: bool = True
    evidence_basis: str = ""
    notes: str = ""


@dataclass(frozen=True)
class OrderLifecycleResult:
    """Outcome of an entry or exit order-walk lifecycle."""

    side: Literal["ENTRY", "EXIT"]
    fly: FlySpec | None
    status: Literal[
        "filled",
        "partial",
        "unfilled_observed_no_cross",
        "unfilled_inadequate_coverage",
        "invalid_market_data",
        "blocked_debit_cap",
        "blocked_unpriceable",
        "no_candidates",
        "window_closed",
        "halted",
    ]
    requested_qty: int
    filled_qty: int
    residual_qty: int
    fill_price: float | None
    fill_ts: dt.datetime | None
    signal_mark: float | None
    hypothetical: bool
    fill_certainty: Literal["observed_broker_fill", "modeled_not_observed", "no_fill"]
    steps: tuple[OrderStepRecord, ...] = ()
    block_reason: str | None = None
    coverage_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PositionReplayResult:
    """Outcome of causal position monitoring and exit/settlement handling."""

    fly: FlySpec
    entry_debit: float
    entry_fill_ts: dt.datetime
    monitor_start_ts: dt.datetime
    filled_qty: int
    residual_qty: int
    status: OutcomeStatus
    exit_reason: str | None
    ever_in_profit: bool
    first_armed_ts: dt.datetime | None
    peak_value: float
    first_signal_ts: dt.datetime | None
    first_signal_reason: str | None
    first_signal_mark: float | None
    first_signal_drawdown: float | None
    exit_fill_price: float | None
    exit_fill_ts: dt.datetime | None
    settlement_spot: float | None
    settlement_value: float | None
    evaluated_obs_count: int
    excluded_pre_entry_count: int
    excluded_delay_count: int
    rejected_obs_count: int
    exit_lifecycle: OrderLifecycleResult | None = None
    selection_conditioned: bool = False
    hypothetical_exit: bool = False
    coverage_notes: tuple[str, ...] = ()
    exit_fills: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class CashLedger:
    """Single-booked cash reconciliation for a live or simulated trade."""

    gross_pnl_usd: float | None
    fees_usd: float | None
    net_pnl_usd: float | None
    fee_status: Literal["confirmed", "estimated", "provisional", "unavailable", "unknown", "none"]
    opening_cash_usd: float | None = None
    closing_cash_usd: float | None = None
    residual_usd: float | None = None
    commission_usd: float | None = None
    index_option_fee_usd: float | None = None
    opt_reg_fee_usd: float | None = None
    booked_events: tuple[str, ...] = ()
    hypothetical: bool = False
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not self.hypothetical
            and self.fee_status == "confirmed"
            and self.gross_pnl_usd is not None
            and self.fees_usd is not None
            and self.net_pnl_usd is not None
        ):
            expected_net = round(self.gross_pnl_usd - self.fees_usd, 2)
            if abs(expected_net - self.net_pnl_usd) > CASH_TOLERANCE_USD:
                raise ValueError(
                    f"cash ledger imbalance: gross={self.gross_pnl_usd} - fees={self.fees_usd} "
                    f"!= net={self.net_pnl_usd}"
                )


@dataclass(frozen=True)
class SimulationInput:
    """Strictly causal market-only input for Mode 2 (``independent_simulation``).

    Contains zero live trade rows, zero live orders, zero live fills, zero live
    selected symbols, and zero live exit signals.
    """

    session_key: str
    profile: SessionProfile
    config: AppConfig
    daily_open: float | None
    prev_close_bars: tuple[tuple[dt.date, float], ...]
    vix_prev_close: float | None
    official_close: float | None
    chain_snapshots: tuple[ChainSnapshot, ...]
    spot_series: tuple[tuple[dt.datetime, float, str], ...]
    vix_series: tuple[tuple[dt.datetime, float, str], ...]
    coverage_notes: tuple[str, ...] = ()
    # Opt-in only for single-axis controlled ablation; MUST be verified to match
    # the independently simulated FlySpec and flagged selection_conditioned=True.
    optional_held_streams: dict[tuple[str, str, str], tuple[FlyQuoteSnapshot, ...]] = field(
        default_factory=dict
    )

    def __post_init__(self) -> None:
        if not math.isfinite(self.profile.commission_per_contract):
            raise ValueError("commission_per_contract must be finite")


@dataclass(frozen=True)
class RecordedSessionEvidence:
    """Observed live evidence bundle for Mode 1 (``recorded_reconstruction``)."""

    session_key: str
    category: str
    profile: SessionProfile
    config: AppConfig
    fly: FlySpec | None
    trade_row: dict[str, Any] | None
    orders: tuple[dict[str, Any], ...]
    intents: tuple[dict[str, Any], ...]
    transactions: tuple[dict[str, Any], ...]
    decision_log: tuple[dict[str, Any], ...]
    daily_risk_state: dict[str, Any] | None
    monitoring_stream: tuple[FlyQuoteSnapshot, ...]
    post_exit_stream: tuple[FlyQuoteSnapshot, ...]
    minute_db_stream: tuple[FlyQuoteSnapshot, ...]
    official_close: float | None
    selection_parity: dict[str, Any] | None = None
    first_monitor_poll_ts: dt.datetime | None = None
    broker_filled_at: dt.datetime | None = None
    coverage_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionReplayResult:
    """Unified output for both Mode 1 and Mode 2."""

    session_key: str
    mode: ReplayMode
    scenario_id: str
    category: str
    outcome_status: OutcomeStatus
    traded: bool
    fly: FlySpec | None
    entry_ts: dt.datetime | None
    entry_price: float | None
    exit_ts: dt.datetime | None
    exit_price: float | None
    exit_reason: str | None
    cash_ledger: CashLedger
    entry_lifecycle: OrderLifecycleResult | None = None
    position_result: PositionReplayResult | None = None
    events: tuple[ReplayEvent, ...] = ()
    discrepancies: tuple[str, ...] = ()
    coverage_notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
