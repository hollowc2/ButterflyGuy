"""Configuration management using Pydantic settings."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SchwabSettings(ConfigModel):
    api_key: str = ""
    secret_key: str = ""
    token_path: str = "tokens.json"
    account_id: str = ""
    max_token_age: int = 518400
    chain_rate_limit_fail_fast: bool = False


class VixWidthBucket(ConfigModel):
    vix_max: float       # exclusive upper bound; use 9999.0 for the catch-all last bucket
    widths: list[int]    # widths to scan in this regime (narrow → wide, typically 3 entries)


class StrategySettings(ConfigModel):
    underlying: str = "SPX"
    wing_widths: list[int] = Field(default_factory=lambda: [10, 20, 30])
    vix_width_buckets: list[VixWidthBucket] | None = None
    spot_range: int = 100
    min_debit: float = 0.05
    rr_min: float = 8.0
    rr_max: float = 12.0
    rr_target: float = 10.0
    max_cost_per_width: dict[int, float] = Field(
        default_factory=lambda: {10: 1.00, 20: 2.00, 30: 3.00}
    )


class EntrySettings(ConfigModel):
    start_time: str = "07:00"
    end_time: str = "07:30"
    timezone: str = "America/Los_Angeles"
    use_bias_filter: bool = False  # if True, use BiasScoreFilter instead of simple gap
    strike_selection_method: Literal["VIX", "TARGET_COST", "BEST_RR"] = "TARGET_COST"
    center_tolerance: float = 15.0  # pts; how far a candidate's center can stray from VIX target
    max_vix_age_seconds: int = 300  # VIX-based entries require a recent $VIX snapshot
    max_chain_snapshot_age_seconds: int = 180  # live entries require a recent collector snapshot
    bull_call_bias: bool = False  # Override to CALL in BULL regime on gap-down days
    min_gap_pct: float | None = None  # Skip days where |gap| < this (e.g. 0.0025 = 0.25%)
    # Live only (ignored in paper and backtests): drop zero-bid legs before selection,
    # so no live butterfly buys a wing with no bid. Off by default: on XSP it cut
    # backtest P&L (see the 2026-09-25 review follow-up, L11).
    live_require_leg_bids: bool = False


class ExecutionSettings(ConfigModel):
    price_ladder_step: float = 0.05
    price_ladder_steps: int = 4
    retry_interval_seconds: int = 20
    order_timeout_seconds: int = 300
    # Live exit limit rule (core/exit_pricing.py); bid_ladder is the original ladder.
    exit_pricing: Literal["bid_ladder", "mid_capped_ladder", "mid_walk"] = "bid_ladder"
    # Live entry limit rule (core/entry_pricing.py); ask is the original ladder. mid_walk
    # locks the step-0 fly and walks mid -> ask over price_ladder_steps attempts,
    # entry_walk_interval_seconds apart, then holds at the ask until the timeout.
    entry_pricing: Literal["ask", "mid_walk"] = "ask"
    entry_walk_interval_seconds: int = Field(default=15, gt=0)
    entry_walk_timeout_seconds: int = Field(default=120, gt=0)
    paper_trading: bool = True  # default safe — set False to go live
    paper_max_entry_debit: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    paper_fill_buffer: float = 0.05          # extra width beyond synthetic ask/bid required to fill
    paper_slippage_per_spread: float = 0.05  # additional cost/credit lost on fill_price
    paper_commission_per_contract: float = 0.65  # per option contract (4 per butterfly)
    paper_min_oi_per_leg: int = 0            # 0 = disabled; minimum open interest per leg
    # Must be true, or ALLOW_LIVE_TRADING=true, to place live orders.
    allow_live_trading: bool = False
    live_test_date: dt.date | None = None  # only this session may open new test trades
    live_test_max_debit: float = Field(default=4.0, gt=0, le=4.0)
    record_live_execution: bool = False
    record_paper_entry_inputs: bool = False
    live_test_quote_max_age_seconds: float = Field(default=10.0, gt=0)

    def cap_paper_entry_debit(self, limit: float) -> float:
        """Apply the optional paper ceiling to an opening debit before fees."""
        if self.paper_trading and self.paper_max_entry_debit is not None:
            return min(limit, self.paper_max_entry_debit)
        return limit


# Ordered earliest to latest; the live regime clock depends on these exact names.
REGIME_NAMES = ("morning", "late_morning", "afternoon")


class TimeRegime(ConfigModel):
    start_minutes_after_open: int
    end_minutes_after_open: int
    drawdown_threshold: float
    confirmation_polls: int = 1
    min_peak_profit_ratio: float = 1.0
    min_hold_minutes: float = 0.0


class QuoteQualitySettings(ConfigModel):
    enabled: bool = False
    min_bid_to_mark_ratio: float = 0.0
    max_spread_width_ratio: float | None = None
    min_mark_value: float = 0.0
    max_leg_spread_to_mark_ratio: float | None = None
    max_leg_spread_abs: float | None = None


class PeakTrackingSettings(ConfigModel):
    confirmation_polls: int = 1
    confirmation_tolerance_ratio: float = 0.05
    require_quote_quality: bool = False
    max_jump_ratio: float | None = None
    max_jump_abs: float | None = None


class ProfitProtectorSettings(ConfigModel):
    breakeven_activation_profit: float = 1.00
    breakeven_floor_profit: float = 0.00
    profit_lock_activation_profit: float = 2.00
    profit_lock_floor_profit: float = 0.75
    large_peak_profit_ratio: float = 2.00
    large_peak_drawdown_threshold: float = 0.50


class ProfitManagementSettings(ConfigModel):
    strategy: Literal["peakvaluetrailer", "profitprotector"] = "peakvaluetrailer"
    regimes: dict[str, TimeRegime] = Field(default_factory=dict)
    # 0 disables pre-close liquidation; cash-settled index butterflies should run to close.
    exit_before_close_minutes: int = 0
    max_loss_from_cost: float = 0.50
    use_absolute_loss_stop: bool = False
    quote_quality: QuoteQualitySettings = Field(default_factory=QuoteQualitySettings)
    peak_tracking: PeakTrackingSettings = Field(default_factory=PeakTrackingSettings)
    profitprotector: ProfitProtectorSettings = Field(default_factory=ProfitProtectorSettings)

    @model_validator(mode="after")
    def _validate_regimes(self) -> ProfitManagementSettings:
        # Empty regimes is the unconfigured default (no regime drawdown exits).
        if not self.regimes:
            return self
        if set(self.regimes) != set(REGIME_NAMES):
            raise ValueError(
                f"profit_management.regimes keys must be exactly {list(REGIME_NAMES)}, "
                f"got {sorted(self.regimes)}"
            )
        expected_start = 0
        for name in REGIME_NAMES:
            regime = self.regimes[name]
            if regime.start_minutes_after_open != expected_start:
                raise ValueError(
                    f"profit_management.regimes.{name} must start at {expected_start} "
                    f"(regimes must be contiguous from 0), "
                    f"got {regime.start_minutes_after_open}"
                )
            if regime.end_minutes_after_open <= regime.start_minutes_after_open:
                raise ValueError(
                    f"profit_management.regimes.{name} must end after it starts"
                )
            expected_start = regime.end_minutes_after_open
        return self


class RiskSettings(ConfigModel):
    max_daily_loss: float = 500.0
    max_trades_per_day: int = 1
    max_position_size: int = 1  # upper-bound check only; entries always trade quantity 1
    max_weekly_loss: float | None = 1500.0  # None disables the weekly entry halt
    max_consecutive_losses: int = 10        # warn after N consecutive losing trades (0 = disabled)
    min_buying_power: float = 500.0        # minimum buying power required to enter
    fail_safe_on_balance_error: bool = True  # if True, block trading when balance API unavailable


class CollectorSettings(ConfigModel):
    snapshot_interval_seconds: int = 60
    # When true, run_live collects chains/spots/daily bars without opening new trades.
    collector_only: bool = False
    # Record quote event times, fetch timings and omitted contracts (migration 011).
    record_timing: bool = False
    # Collect on a fixed wall-clock grid (HH:MM:00 + offset ET) instead of sleeping
    # snapshot_interval_seconds after each pass; overrun ticks are skipped, not caught up.
    align_to_minute: bool = False
    align_offset_seconds: float = Field(default=0.0, ge=0.0, lt=60.0)


class DatabaseSettings(ConfigModel):
    host: str = "localhost"
    port: int = 5432
    name: str = "butterfly_guy"
    user: str = "butterfly"
    password: str = ""

    @property
    def dsn(self) -> str:
        from urllib.parse import quote

        password = quote(self.password, safe="")
        return f"postgresql://{self.user}:{password}@{self.host}:{self.port}/{self.name}"


class MonitoringSettings(ConfigModel):
    metrics_port: int = 8000
    log_level: str = "INFO"


class AccountMonitorSettings(ConfigModel):
    # Read-only brokerage alerts, also in paper mode. No entry or exit decisions.
    enabled: bool | None = None  # Auto: SPX paper owns the account alerts.
    minimum_equity: float = Field(default=2000.0, gt=0, allow_inf_nan=False)


class PositionDataSettings(ConfigModel):
    # Sleep between position-monitor polls, after each poll's work; the post-exit
    # recorder uses it too. Each poll is one chain request per held position.
    poll_interval_seconds: float = Field(default=2.0, ge=1.0, le=10.0)
    # Shadow requests collect evidence only; they never feed position valuation.
    shadow_held_quotes: bool = False
    shadow_interval_seconds: float = Field(default=60.0, ge=30.0, le=3600.0)
    shadow_timeout_seconds: float = Field(default=3.0, gt=0, le=10.0)
    # Candidate only: recover missing chain legs from a complete fresh quote response.
    recover_held_quotes: bool = False
    # XSP paper only: monitor held positions from exact-leg quotes_v1 instead of full chains.
    primary_held_quotes: bool = False
    # Poll interval for primary held-quote monitoring (keeps poll_interval_seconds and
    # post-exit recording unchanged). 6s gives ~600 req/hr and avoids 5s recorder lockstep.
    held_quotes_poll_interval_seconds: float = Field(default=6.0, ge=2.0, le=10.0)
    # Optional shared-cache path solely for recording after a confirmed exit.
    post_exit_gateway: bool = False
    post_exit_poll_interval_seconds: float | None = Field(default=None, ge=2.0, le=60.0)


class AppConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="",
        env_nested_delimiter="__",
        extra="forbid",
    )

    schwab: SchwabSettings = Field(default_factory=SchwabSettings)
    strategy: StrategySettings = Field(default_factory=StrategySettings)
    entry: EntrySettings = Field(default_factory=EntrySettings)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    profit_management: ProfitManagementSettings = Field(
        default_factory=ProfitManagementSettings
    )
    risk: RiskSettings = Field(default_factory=RiskSettings)
    collector: CollectorSettings = Field(default_factory=CollectorSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    monitoring: MonitoringSettings = Field(default_factory=MonitoringSettings)
    account_monitor: AccountMonitorSettings = Field(default_factory=AccountMonitorSettings)
    position_data: PositionDataSettings = Field(default_factory=PositionDataSettings)

    @property
    def should_monitor_account(self) -> bool:
        if self.account_monitor.enabled is not None:
            return self.account_monitor.enabled
        return self.execution.paper_trading and self.strategy.underlying == "SPX"

    @model_validator(mode="after")
    def validate_trading_safety(self) -> AppConfig:
        if self.execution.record_paper_entry_inputs and (
            not self.execution.paper_trading or self.strategy.underlying != "SPX"
        ):
            raise ValueError("paper entry capture is restricted to SPX paper trading")
        if self.execution.live_test_date is not None:
            if (
                self.strategy.underlying != "SPX"
                or self.execution.paper_trading
                or not self.execution.record_live_execution
                or self.risk.max_position_size != 1
                or self.risk.max_trades_per_day != 1
            ):
                raise ValueError(
                    "dated live test requires recorded SPX live mode and one trade/fly"
                )
        if self.position_data.recover_held_quotes and (
            self.strategy.underlying != "XSP" or not self.execution.paper_trading
        ):
            raise ValueError("held quote recovery is restricted to XSP paper trading")
        if self.position_data.primary_held_quotes and (
            self.strategy.underlying != "XSP" or not self.execution.paper_trading
        ):
            raise ValueError("primary held quote monitoring is restricted to XSP paper trading")
        widths = self.strategy.wing_widths
        if not widths or any(width <= 0 for width in widths) or len(widths) != len(set(widths)):
            raise ValueError("strategy.wing_widths must be unique positive values")
        if set(widths) - self.strategy.max_cost_per_width.keys() or any(
            cost <= 0 for cost in self.strategy.max_cost_per_width.values()
        ):
            raise ValueError(
                "strategy.max_cost_per_width must cover all widths with positive costs"
            )
        if not 0 < self.strategy.rr_min <= self.strategy.rr_target <= self.strategy.rr_max:
            raise ValueError("strategy reward/risk values must satisfy 0 < min <= target <= max")
        if self.strategy.spot_range <= 0 or self.entry.center_tolerance < 0:
            raise ValueError(
                "strategy spot range must be positive and center tolerance nonnegative"
            )
        buckets = self.strategy.vix_width_buckets or []
        if any(a.vix_max >= b.vix_max for a, b in zip(buckets, buckets[1:])):
            raise ValueError("strategy.vix_width_buckets must have increasing vix_max values")
        if any(
            not bucket.widths or any(width <= 0 for width in bucket.widths)
            for bucket in buckets
        ):
            raise ValueError("strategy.vix_width_buckets widths must be positive and nonempty")
        if self.entry.start_time >= self.entry.end_time:
            raise ValueError("entry start_time must precede end_time")
        if min(self.entry.max_vix_age_seconds, self.entry.max_chain_snapshot_age_seconds) <= 0:
            raise ValueError("entry freshness limits must be positive")
        if min(
            self.execution.price_ladder_step,
            self.execution.price_ladder_steps,
            self.execution.retry_interval_seconds,
            self.execution.order_timeout_seconds,
        ) <= 0:
            raise ValueError("execution ladder and timeout values must be positive")
        if min(
            self.risk.max_daily_loss,
            self.risk.max_trades_per_day,
            self.risk.max_position_size,
            self.risk.min_buying_power,
        ) <= 0:
            raise ValueError("risk limits must be positive")
        if self.risk.max_weekly_loss is not None and self.risk.max_weekly_loss <= 0:
            raise ValueError("max_weekly_loss must be positive when enabled")
        return self


def load_config(config_path: str | Path = "config.yaml", env_file: str = ".env") -> AppConfig:
    """Load configuration from YAML file and environment variables."""
    config_path = Path(config_path)
    yaml_data: dict[str, Any] = {}

    if config_path.exists():
        with open(config_path) as f:
            yaml_data = yaml.safe_load(f) or {}

    # Load env vars for Schwab credentials
    load_dotenv(env_file)

    schwab_data = yaml_data.get("schwab", {})
    schwab_data.setdefault("api_key", os.getenv("SCHWAB_API_KEY", ""))
    schwab_data.setdefault("secret_key", os.getenv("SCHWAB_SECRET_KEY", ""))
    schwab_data.setdefault("account_id", os.getenv("SCHWAB_ACCOUNT_ID", ""))

    if os.getenv("SCHWAB_TOKEN_PATH"):
        schwab_data.setdefault("token_path", os.getenv("SCHWAB_TOKEN_PATH"))
    yaml_data["schwab"] = schwab_data

    database_data = yaml_data.get("database", {})
    if os.getenv("DATABASE_PASSWORD") and not os.getenv("DATABASE__PASSWORD"):
        database_data.setdefault("password", os.getenv("DATABASE_PASSWORD"))
    yaml_data["database"] = database_data

    execution_data = yaml_data.get("execution", {})
    # Deployment overrides must win over the checked-in paper default. Pass the
    # string through Pydantic so malformed booleans fail instead of enabling live.
    if "EXECUTION__PAPER_TRADING" in os.environ:
        execution_data["paper_trading"] = os.environ["EXECUTION__PAPER_TRADING"]
    allow_live = os.getenv("ALLOW_LIVE_TRADING", "").lower() in {"1", "true", "yes"}
    if allow_live:
        execution_data["allow_live_trading"] = True
    yaml_data["execution"] = execution_data

    # An alert-owner deployment override must win even when the YAML has settings.
    account_monitor_data = yaml_data.get("account_monitor")
    if account_monitor_data is None:
        account_monitor_data = {}
    if "ACCOUNT_MONITOR__ENABLED" in os.environ:
        account_monitor_data["enabled"] = os.environ["ACCOUNT_MONITOR__ENABLED"]
    yaml_data["account_monitor"] = account_monitor_data

    # Reviewed deployment overrides must take precedence over YAML values.
    for section, fields in (
        ("schwab", ("chain_rate_limit_fail_fast",)),
        ("collector", ("align_offset_seconds",)),
        ("position_data", ("post_exit_gateway", "post_exit_poll_interval_seconds",
                           "recover_held_quotes", "primary_held_quotes",
                           "held_quotes_poll_interval_seconds")),
    ):
        for field in fields:
            env_name = f"{section}__{field}".upper()
            if env_name in os.environ:
                yaml_data.setdefault(section, {})[field] = os.environ[env_name]

    if (offset := os.getenv("BUTTERFLY_COLLECTOR_ALIGN_OFFSET", "")):
        yaml_data.setdefault("collector", {})["align_offset_seconds"] = offset
    if (recover := os.getenv("BUTTERFLY_XSP_RECOVER_HELD_QUOTES", "")):
        yaml_data.setdefault("position_data", {})["recover_held_quotes"] = recover
    if (primary := os.getenv("BUTTERFLY_XSP_PRIMARY_HELD_QUOTES", "").strip()):
        yaml_data.setdefault("position_data", {})["primary_held_quotes"] = primary

    return AppConfig(**yaml_data)
