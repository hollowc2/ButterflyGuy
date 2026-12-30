"""Tests for configuration loading."""

import pytest
import yaml
from pydantic import ValidationError

from butterfly_guy.core.config import (
    AccountMonitorSettings,
    AppConfig,
    PositionDataSettings,
    load_config,
)


@pytest.mark.parametrize("floor", [0, -1, float("nan"), float("inf")])
def test_account_monitor_rejects_invalid_floor(floor):
    with pytest.raises(ValueError):
        AccountMonitorSettings(minimum_equity=floor)


def test_account_monitor_defaults_and_environment_optout(monkeypatch, tmp_path):
    config = AppConfig()
    assert config.should_monitor_account
    assert config.account_monitor.minimum_equity == 2000
    monkeypatch.setenv("ACCOUNT_MONITOR__ENABLED", "false")
    assert not load_config(tmp_path / "missing.yaml", env_file="/dev/null").account_monitor.enabled


def test_account_monitor_environment_optout_overrides_yaml(monkeypatch, tmp_path):
    path = tmp_path / "monitor.yaml"
    path.write_text("account_monitor:\n  enabled: true\n  minimum_equity: 2100\n")
    monkeypatch.setenv("ACCOUNT_MONITOR__ENABLED", "false")
    config = load_config(path, env_file="/dev/null")
    assert not config.account_monitor.enabled
    assert config.account_monitor.minimum_equity == 2100


@pytest.mark.parametrize("yaml_text", ["account_monitor:\n", "account_monitor: null\n"])
def test_empty_account_monitor_with_environment_optout(monkeypatch, tmp_path, yaml_text):
    path = tmp_path / "monitor.yaml"
    path.write_text(yaml_text)
    monkeypatch.setenv("ACCOUNT_MONITOR__ENABLED", "false")
    assert not load_config(path, env_file="/dev/null").should_monitor_account


@pytest.mark.parametrize("paper,underlying,enabled", [
    (True, "SPX", True), (False, "SPX", False),
    (True, "NDX", False), (True, "XSP", False),
])
def test_account_monitor_default_owner_is_paper_spx(paper, underlying, enabled):
    config = AppConfig(execution={"paper_trading": paper}, strategy={"underlying": underlying})
    assert config.should_monitor_account is enabled


def test_account_monitor_explicit_owner_override():
    config = AppConfig(execution={"paper_trading": False}, account_monitor={"enabled": True})
    assert config.should_monitor_account


def test_load_config_defaults():
    """Loading config with no files should return sensible defaults."""
    config = AppConfig()
    assert config.strategy.underlying == "SPX"
    assert config.risk.max_daily_loss == 500.0
    assert config.risk.max_trades_per_day == 1
    assert 10 in config.strategy.wing_widths
    assert config.position_data.shadow_held_quotes is False
    assert config.position_data.primary_held_quotes is False
    assert config.position_data.held_quotes_poll_interval_seconds == 6.0
    assert config.position_data.poll_interval_seconds == 2.0


@pytest.mark.parametrize("settings", [
    {"shadow_interval_seconds": 0}, {"shadow_interval_seconds": 2},
    {"shadow_timeout_seconds": 0}, {"shadow_timeout_seconds": 11},
    {"poll_interval_seconds": 0.5}, {"poll_interval_seconds": 11},
    {"held_quotes_poll_interval_seconds": 1.5},
    {"held_quotes_poll_interval_seconds": 11},
])
def test_position_shadow_settings_bound_request_rate_and_timeout(settings):
    with pytest.raises(ValidationError):
        PositionDataSettings(**settings)


def test_load_config_from_yaml(tmp_path):
    """Config values from YAML should override defaults."""
    config_data = {
        "strategy": {"underlying": "XSP", "rr_min": 10.0},
        "risk": {"max_daily_loss": 1000.0},
    }
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump(config_data))

    config = load_config(config_path=config_file, env_file=str(tmp_path / ".env"))
    assert config.strategy.underlying == "XSP"
    assert config.strategy.rr_min == 10.0
    assert config.risk.max_daily_loss == 1000.0


def test_allow_live_trading_requires_explicit_env(tmp_path, monkeypatch):
    config_data = {"execution": {"paper_trading": False}}
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.dump(config_data))

    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    config = load_config(config_path=config_file, env_file=str(tmp_path / ".env"))
    assert config.execution.paper_trading is False
    assert config.execution.allow_live_trading is False

    monkeypatch.setenv("ALLOW_LIVE_TRADING", "true")
    config = load_config(config_path=config_file, env_file=str(tmp_path / ".env"))
    assert config.execution.allow_live_trading is True


def test_database_dsn():
    config = AppConfig()
    dsn = config.database.dsn
    assert "postgresql://" in dsn
    assert "butterfly_guy" in dsn


def test_database_dsn_encodes_password():
    from urllib.parse import unquote, urlsplit

    password = "p@ss:w/rd #1+%"
    config = AppConfig(database={"password": password})
    parts = urlsplit(config.database.dsn)
    assert parts.hostname == "localhost"
    assert parts.port == 5432
    assert parts.path == "/butterfly_guy"
    assert unquote(parts.password) == password


def test_config_rejects_unknown_keys():
    with pytest.raises(ValidationError, match="extra_forbidden"):
        AppConfig(risk={"max_daily_los": 500})


@pytest.mark.parametrize(
    "override",
    [
        {"strategy": {"wing_widths": [10, 10]}},
        {"strategy": {"rr_min": 12, "rr_target": 10}},
        {"execution": {"price_ladder_steps": 0}},
        {"risk": {"max_position_size": 0}},
        {"entry": {"start_time": "08:00", "end_time": "07:00"}},
    ],
)
def test_config_rejects_unsafe_trading_values(override):
    with pytest.raises(ValidationError):
        AppConfig(**override)


def test_database_password_falls_back_to_compose_env(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("")

    monkeypatch.delenv("DATABASE__PASSWORD", raising=False)
    monkeypatch.setenv("DATABASE_PASSWORD", "compose-secret")

    config = load_config(config_path=config_file, env_file=str(tmp_path / ".env"))

    assert config.database.password == "compose-secret"


def test_nested_database_password_overrides_compose_env(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("")

    monkeypatch.setenv("DATABASE_PASSWORD", "compose-secret")
    monkeypatch.setenv("DATABASE__PASSWORD", "nested-secret")

    config = load_config(config_path=config_file, env_file=str(tmp_path / ".env"))

    assert config.database.password == "nested-secret"


def test_profit_management_regimes():
    # Regimes come from YAML, so test defaults directly
    from butterfly_guy.core.config import ProfitManagementSettings, TimeRegime
    settings = ProfitManagementSettings(
        regimes={
            "morning": TimeRegime(
                start_minutes_after_open=0,
                end_minutes_after_open=120,
                drawdown_threshold=0.50,
            ),
            "late_morning": TimeRegime(
                start_minutes_after_open=120,
                end_minutes_after_open=240,
                drawdown_threshold=0.40,
            ),
            "afternoon": TimeRegime(
                start_minutes_after_open=240,
                end_minutes_after_open=390,
                drawdown_threshold=0.30,
            ),
        }
    )
    assert settings.regimes["morning"].drawdown_threshold == 0.50
    assert settings.regimes["afternoon"].drawdown_threshold == 0.30


def _regimes(morning=(0, 120), late_morning=(120, 240), afternoon=(240, 390)):
    return {
        name: {
            "start_minutes_after_open": start,
            "end_minutes_after_open": end,
            "drawdown_threshold": 0.5,
        }
        for name, (start, end) in (
            ("morning", morning),
            ("late_morning", late_morning),
            ("afternoon", afternoon),
        )
    }


def test_profit_management_rejects_typoed_regime_name():
    from butterfly_guy.core.config import ProfitManagementSettings

    regimes = _regimes()
    regimes["mornin"] = regimes.pop("morning")
    with pytest.raises(ValidationError, match="regimes keys must be exactly"):
        ProfitManagementSettings(regimes=regimes)


def test_profit_management_rejects_missing_regime():
    from butterfly_guy.core.config import ProfitManagementSettings

    regimes = _regimes()
    del regimes["late_morning"]
    with pytest.raises(ValidationError, match="regimes keys must be exactly"):
        ProfitManagementSettings(regimes=regimes)


@pytest.mark.parametrize(
    "bounds",
    [
        {"morning": (10, 120)},  # does not start at 0
        {"late_morning": (130, 240)},  # gap after morning
        {"afternoon": (230, 390)},  # overlaps late_morning
        {"late_morning": (120, 120), "afternoon": (120, 390)},  # empty window
    ],
)
def test_profit_management_rejects_non_contiguous_regimes(bounds):
    from butterfly_guy.core.config import ProfitManagementSettings

    with pytest.raises(ValidationError, match="profit_management.regimes"):
        ProfitManagementSettings(regimes=_regimes(**bounds))


def test_profit_management_allows_unconfigured_regimes():
    from butterfly_guy.core.config import ProfitManagementSettings

    assert ProfitManagementSettings().regimes == {}


@pytest.mark.parametrize(
    "path", ["configs/config.yaml", "configs/config_ndx.yaml", "configs/config_xsp.yaml"]
)
def test_checked_in_configs_keep_default_regime_bounds(path):
    regimes = load_config(config_path=path).profit_management.regimes
    assert list(regimes) == ["morning", "late_morning", "afternoon"]
    assert regimes["morning"].end_minutes_after_open == 120
    assert regimes["late_morning"].end_minutes_after_open == 240


def test_profit_management_strategy_defaults_to_peak_value_trailer():
    config = AppConfig()

    assert config.profit_management.strategy == "peakvaluetrailer"
    assert config.profit_management.profitprotector.profit_lock_floor_profit == 0.75


def test_xsp_config_uses_independent_noisy_product_controls():
    config = load_config(config_path="configs/config_xsp.yaml")

    assert config.strategy.underlying == "XSP"
    assert 2 not in config.strategy.wing_widths
    assert config.strategy.wing_widths == [3, 4, 5]
    assert config.strategy.min_debit == 0.25
    assert config.strategy.vix_width_buckets is not None
    assert config.strategy.vix_width_buckets[1].widths == [3, 4, 5]
    assert config.execution.paper_slippage_per_spread == 0.005
    assert config.execution.paper_commission_per_contract == 0.65
    assert config.risk.max_weekly_loss is None
    assert config.profit_management.regimes["morning"].drawdown_threshold == 0.80
    assert config.profit_management.regimes["morning"].confirmation_polls == 3
    assert config.profit_management.regimes["morning"].min_peak_profit_ratio == 1.25
    assert config.profit_management.regimes["morning"].min_hold_minutes == 30
    assert config.profit_management.quote_quality.enabled is True
    assert config.profit_management.quote_quality.min_bid_to_mark_ratio == 0.75
    assert config.profit_management.quote_quality.max_spread_width_ratio == 0.50
    assert config.profit_management.quote_quality.min_mark_value == 0.25
    assert config.profit_management.peak_tracking.confirmation_polls == 3
    assert config.profit_management.peak_tracking.require_quote_quality is True


def test_ndx_config_uses_larger_weekly_loss_limit():
    config = load_config(config_path="configs/config_ndx.yaml")

    assert config.strategy.underlying == "NDX"
    assert config.risk.max_daily_loss == 500.0
    assert config.risk.max_weekly_loss == 5000.0


def test_spx_goldilocks_width_bucket_uses_20_30_40():
    config = load_config(config_path="configs/config.yaml")

    assert config.strategy.vix_width_buckets is not None
    assert config.strategy.vix_width_buckets[1].vix_max == 24.5
    assert config.strategy.vix_width_buckets[1].widths == [20, 30, 40]


def test_paper_entry_cap_is_loaded_from_spx_environment(monkeypatch):
    monkeypatch.setenv("EXECUTION__PAPER_MAX_ENTRY_DEBIT", "4.0")
    config = load_config(config_path="configs/config.yaml", env_file="/dev/null")

    assert config.execution.cap_paper_entry_debit(5.00) == 4.00
    assert config.execution.cap_paper_entry_debit(3.00) == 3.00
    assert config.execution.model_copy(update={"paper_trading": False}).cap_paper_entry_debit(
        5.00
    ) == 5.00


def test_ndx_config_keeps_spx_style_rr_target_with_10pt_grid_wing_widths():
    config = load_config(config_path="configs/config_ndx.yaml")

    assert config.strategy.underlying == "NDX"
    assert config.strategy.rr_target == 10.0
    assert config.strategy.wing_widths == [80, 100, 150]
    assert config.strategy.max_cost_per_width[100] == 8.0


def test_collector_only_defaults_false_and_is_enabled_for_ndx():
    assert AppConfig().collector.collector_only is False
    assert load_config(config_path="configs/config.yaml").collector.collector_only is False
    assert load_config(config_path="configs/config_xsp.yaml").collector.collector_only is False
    assert load_config(config_path="configs/config_ndx.yaml").collector.collector_only is True


def test_candidate_data_overrides_preserve_existing_yaml_policy(monkeypatch):
    monkeypatch.setenv("BUTTERFLY_XSP_RECOVER_HELD_QUOTES", "true")
    monkeypatch.setenv("BUTTERFLY_COLLECTOR_ALIGN_OFFSET", "20")
    monkeypatch.setenv("SCHWAB__CHAIN_RATE_LIMIT_FAIL_FAST", "true")
    monkeypatch.setenv("POSITION_DATA__POST_EXIT_GATEWAY", "true")
    config = load_config(config_path="configs/config_xsp.yaml")
    assert config.execution.paper_trading
    assert config.position_data.recover_held_quotes
    assert config.position_data.primary_held_quotes
    assert config.position_data.held_quotes_poll_interval_seconds == 6.0
    assert config.position_data.shadow_held_quotes is False
    assert config.position_data.post_exit_gateway
    assert config.collector.align_offset_seconds == 20
    assert config.schwab.chain_rate_limit_fail_fast
