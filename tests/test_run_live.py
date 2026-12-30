from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import signal
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from asyncpg.exceptions import UniqueViolationError
from schwab_gateway_sdk.config import GatewayClientSettings
from schwab_token_store import TokenLockTimeoutError

from butterfly_guy.core.config import (
    AppConfig,
    ExecutionSettings,
    RiskSettings,
    SchwabSettings,
    StrategySettings,
)
from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.data.providers import (
    DirectSchwabMarketDataProvider,
    GatewayAuthoritativeMarketDataProvider,
)
from butterfly_guy.data.schemas import TradeRecord
from butterfly_guy.data.schwab_client import SchwabClientWrapper
from butterfly_guy.db.queries import IntentStatusUpdate
from butterfly_guy.execution.order_manager import (
    ActiveEntry,
    AmbiguousOrderError,
    BrokerFillError,
    EntryOrderReplacedError,
    IntentPersistenceError,
    TerminalOrderError,
    parse_broker_fill,
)
from butterfly_guy.gateway_client.shadow import ShadowComparingMarketDataProvider
from butterfly_guy.risk.risk_engine import RiskEngine
from butterfly_guy.scripts.run_live import (
    ActiveMonitor,
    BrokerStateGate,
    LiveTradingHaltedError,
    _assert_broker_state_matches_db,
    _assert_live_config_supported,
    _broker_option_positions,
    _build_collector_market_data,
    _close_runtime_resources,
    _order_symbols,
    _reconcile_broker_state,
    _sync_startup_risk_pnl,
    broker_reconciler_loop,
    daily_reset_loop,
    entry_loop,
    gateway_market_data_readiness_loop,
    gateway_runtime_phase_delay,
    install_shutdown_handler,
    token_reload_loop,
)
from butterfly_guy.services.position_service import (
    ExitPersistenceError,
    SettlementEvidenceError,
)
from butterfly_guy.strategy.regime_classifier import Regime

LOWER = "SPXW  260625C06000000"
CENTER = "SPXW  260625C06050000"
UPPER = "SPXW  260625C06100000"
OPEN_TRADE = {
    "lower_symbol": LOWER,
    "center_symbol": CENTER,
    "upper_symbol": UPPER,
    "quantity": 1,
}


@pytest.mark.asyncio
async def test_gateway_readiness_loop_only_performs_read_only_warmup() -> None:
    provider = Mock(spec=GatewayAuthoritativeMarketDataProvider)
    provider.warm_readiness = AsyncMock()
    expiration = dt.date(2026, 8, 24)

    with (
        patch(
            "butterfly_guy.scripts.run_live.now_eastern",
            return_value=dt.datetime(2026, 8, 24, 10, tzinfo=EASTERN),
        ),
        patch(
            "butterfly_guy.scripts.run_live.asyncio.sleep",
            side_effect=asyncio.CancelledError,
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await gateway_market_data_readiness_loop(provider, "XSP")

    provider.warm_readiness.assert_awaited_once_with(
        spot_symbol="$XSP",
        chain_symbol="$XSP",
        expiration=expiration,
    )
    provider.begin_readiness_tracking.assert_called_once()
    provider.pause_readiness_tracking.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("underlying", ["NDX", "XSP"])
async def test_gateway_readiness_loop_pauses_and_rewarms_at_market_open(underlying) -> None:
    provider = Mock(spec=GatewayAuthoritativeMarketDataProvider)
    provider.warm_readiness = AsyncMock(side_effect=[RuntimeError("stale"), None])
    # Christmas Eve early close, holiday, weekend, then the next regular session.
    times = [
        dt.datetime(2026, 12, 24, 13, tzinfo=EASTERN),
        dt.datetime(2026, 12, 25, 10, tzinfo=EASTERN),
        dt.datetime(2026, 12, 26, 10, tzinfo=EASTERN),
        dt.datetime(2026, 12, 28, 9, 29, tzinfo=EASTERN),
        dt.datetime(2026, 12, 28, 9, 30, tzinfo=EASTERN),
        dt.datetime(2026, 12, 28, 9, 31, tzinfo=EASTERN),
        dt.datetime(2026, 12, 28, 16, tzinfo=EASTERN),
    ]
    with (
        patch("butterfly_guy.scripts.run_live.now_eastern", side_effect=times),
        patch(
            "butterfly_guy.scripts.run_live.asyncio.sleep",
            side_effect=[None] * (len(times) - 1) + [asyncio.CancelledError],
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await gateway_market_data_readiness_loop(provider, underlying)

    warmup = call.warm_readiness(
        spot_symbol=f"${underlying}",
        chain_symbol=f"${underlying}",
        expiration=dt.date(2026, 12, 28),
    )
    assert provider.mock_calls == [
        call.pause_readiness_tracking(),
        call.begin_readiness_tracking(),
        warmup,
        warmup,
        call.pause_readiness_tracking(),
    ]


def test_collector_market_data_defaults_to_direct_without_a_gateway_client(
    monkeypatch,
):
    for name in (
        "SCHWAB_ACCESS_MODE",
        "SCHWAB_GATEWAY_URL",
        "SCHWAB_GATEWAY_API_KEY",
        "SCHWAB_GATEWAY_SHADOW_READS",
    ):
        monkeypatch.delenv(name, raising=False)
    gateway_constructor = Mock()
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.GatewayMarketDataClient",
        gateway_constructor,
    )

    provider, shadow, gateway = _build_collector_market_data(Mock())

    assert isinstance(provider, DirectSchwabMarketDataProvider)
    assert shadow is None
    assert gateway is None
    gateway_constructor.assert_not_called()


@pytest.mark.asyncio
async def test_collector_market_data_shadow_is_opt_in_and_direct_authoritative(
    monkeypatch,
):
    schwab = Mock(get_spot_price=AsyncMock(return_value=6123.45))
    gateway = Mock(get_spot=AsyncMock(side_effect=RuntimeError("gateway unavailable")))
    gateway_constructor = Mock(return_value=gateway)
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.GatewayMarketDataClient",
        gateway_constructor,
    )
    settings = GatewayClientSettings(
        SCHWAB_ACCESS_MODE="direct",
        SCHWAB_GATEWAY_SHADOW_READS="true",
        SCHWAB_GATEWAY_URL="http://gateway:8011",
        SCHWAB_GATEWAY_API_KEY="internal-key",
    )

    provider, shadow, configured_gateway = _build_collector_market_data(
        schwab, settings
    )

    assert isinstance(provider, ShadowComparingMarketDataProvider)
    assert shadow is provider
    assert configured_gateway is gateway
    assert await provider.get_spot_price("$XSP") == 6123.45
    await provider.wait_for_shadow_reads()
    schwab.get_spot_price.assert_awaited_once_with("$XSP")
    gateway.get_spot.assert_awaited_once_with("$XSP")
    gateway_constructor.assert_called_once_with(
        "http://gateway:8011",
        "internal-key",
        timeout_seconds=12.0,
    )


def test_run_live_gateway_mode_is_authoritative_without_shadow(monkeypatch):
    gateway = AsyncMock()
    constructor = Mock(return_value=gateway)
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.GatewayMarketDataClient", constructor
    )
    settings = GatewayClientSettings(
        SCHWAB_ACCESS_MODE="gateway",
        SCHWAB_GATEWAY_URL="http://gateway:8011",
        SCHWAB_GATEWAY_API_KEY="internal-key",
    )

    provider, shadow, configured_gateway = _build_collector_market_data(Mock(), settings)

    assert isinstance(provider, GatewayAuthoritativeMarketDataProvider)
    assert shadow is None
    assert configured_gateway is gateway
    constructor.assert_called_once_with(
        "http://gateway:8011",
        "internal-key",
        timeout_seconds=12.0,
    )


@pytest.mark.parametrize(
    ("underlying", "clock_seconds", "expected"),
    [
        ("SPX", 100.0, 0.0),
        ("NDX", 100.0, 2.0 / 3.0),
        ("XSP", 100.0, 4.0 / 3.0),
        ("NDX", 100.5, 1.0 / 6.0),
        ("OTHER", 100.25, 1.75),
    ],
)
def test_gateway_runtime_phase_delay_spreads_underlyings_evenly(
    underlying: str,
    clock_seconds: float,
    expected: float,
) -> None:
    assert gateway_runtime_phase_delay(underlying, clock_seconds) == pytest.approx(
        expected
    )


@pytest.mark.asyncio
async def test_runtime_cleanup_drains_shadow_before_closing_clients_and_db():
    events: list[str] = []

    shadow = Mock(
        wait_for_shadow_reads=AsyncMock(side_effect=lambda: events.append("shadow"))
    )
    gateway = Mock(close=AsyncMock(side_effect=lambda: events.append("gateway")))
    schwab = Mock(close=AsyncMock(side_effect=lambda: events.append("schwab")))
    db = Mock(close=AsyncMock(side_effect=lambda: events.append("db")))

    await _close_runtime_resources(shadow, gateway, schwab, db)

    assert events == ["shadow", "gateway", "schwab", "db"]


@pytest.mark.asyncio
async def test_runtime_cleanup_closes_every_resource_when_shadow_drain_fails():
    shadow = Mock(
        wait_for_shadow_reads=AsyncMock(side_effect=RuntimeError("drain failed"))
    )
    gateway = Mock(close=AsyncMock())
    schwab = Mock(close=AsyncMock())
    db = Mock(close=AsyncMock())

    with pytest.raises(RuntimeError, match="drain failed"):
        await _close_runtime_resources(shadow, gateway, schwab, db)

    gateway.close.assert_awaited_once_with()
    schwab.close.assert_awaited_once_with()
    db.close.assert_awaited_once_with()


def _synthetic_position(symbol, *, long=0, short=0):
    return {
        "longQuantity": long,
        "shortQuantity": short,
        "instrument": {"assetType": "OPTION", "symbol": symbol},
    }


def _synthetic_butterfly_snapshot(
    *, quantity=1, center_long=0, center_short=None, extra=()
):
    center_short = 2 * quantity if center_short is None else center_short
    return {
        "securitiesAccount": {
            "positions": [
                _synthetic_position(LOWER, long=quantity),
                _synthetic_position(CENTER, long=center_long, short=center_short),
                _synthetic_position(UPPER, long=quantity),
                *extra,
            ]
        }
    }


def test_broker_option_positions_keep_signed_quantity_for_matching_options():
    snapshot = {
        "securitiesAccount": {
            "positions": [
                {
                    "longQuantity": 1,
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "SPXW  260625C06000000",
                    },
                },
                {
                    "longQuantity": 1,
                    "instrument": {"assetType": "EQUITY", "symbol": "SPY"},
                },
                {
                    "shortQuantity": 2,
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "SPXW  260625P05900000",
                    },
                },
            ]
        }
    }

    assert _broker_option_positions(snapshot, "SPX") == {
        "SPXW  260625C06000000": 1,
        "SPXW  260625P05900000": -2,
    }


def test_order_symbols_walks_child_orders():
    order = {
        "orderLegCollection": [
            {"instrument": {"symbol": "SPXW  260625C06000000"}}
        ],
        "childOrderStrategies": [
            {
                "orderLegCollection": [
                    {"instrument": {"symbol": "SPXW  260625C06100000"}}
                ]
            }
        ],
    }

    assert _order_symbols(order) == {
        "SPXW  260625C06000000",
        "SPXW  260625C06100000",
    }


@pytest.mark.asyncio
async def test_startup_reconciliation_blocks_broker_position_without_open_trade():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {
        "securitiesAccount": {
            "positions": [
                {
                    "longQuantity": 1,
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "SPXW  260625C06000000",
                    },
                }
            ]
        }
    }
    schwab.get_todays_orders.return_value = []

    with pytest.raises(RuntimeError, match="DB has no OPEN trade"):
        await _assert_broker_state_matches_db(schwab, "SPX", [])


@pytest.mark.asyncio
async def test_startup_reconciliation_failure_alerts_without_broker_details():
    schwab = AsyncMock()
    schwab.get_account_snapshot.side_effect = RuntimeError("account identifier redacted")
    critical_notifier = Mock(notify_critical=AsyncMock(return_value=False))

    with pytest.raises(RuntimeError, match="identifier redacted"):
        await _reconcile_broker_state(
            schwab,
            "SPX",
            [],
            None,
            None,
            critical_notifier,
        )

    critical_notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")


@pytest.mark.asyncio
async def test_startup_reconciliation_blocks_open_trade_when_broker_flat():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = []

    with pytest.raises(RuntimeError, match="broker is flat"):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [OPEN_TRADE],
        )


@pytest.mark.asyncio
async def test_startup_reconciliation_allows_posted_expiration_settlement(monkeypatch):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = []
    schwab.get_transactions_for_day.return_value = [{"settlement": "redacted"}]
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.broker_cash_settlement_from_transactions",
        lambda transactions, trade: Mock() if transactions and trade.trade_id == 177 else None,
    )
    trade = {
        **OPEN_TRADE,
        "id": 177,
        "trade_date": dt.date(2026, 7, 13),
        "direction": "CALL",
        "lower_strike": 6000,
        "center_strike": 6050,
        "upper_strike": 6100,
        "entry_price": 1.0,
    }

    await _assert_broker_state_matches_db(
        schwab,
        "SPX",
        [trade],
        trade_date=dt.date(2026, 7, 14),
    )


@pytest.mark.asyncio
async def test_startup_reconciliation_blocks_incomplete_db_butterfly():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {
        "securitiesAccount": {
            "positions": [
                _synthetic_position(LOWER, long=1),
                _synthetic_position(UPPER, long=1),
            ]
        }
    }
    schwab.get_todays_orders.return_value = []

    with pytest.raises(RuntimeError, match="missing leg symbol"):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [{"lower_symbol": LOWER, "upper_symbol": UPPER, "quantity": 1}],
        )


@pytest.mark.asyncio
async def test_startup_reconciliation_blocks_zero_quantity_db_butterfly():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot()
    schwab.get_todays_orders.return_value = []

    with pytest.raises(RuntimeError, match="invalid leg symbols or quantity"):
        await _assert_broker_state_matches_db(
            schwab,
            "SPX",
            [{**OPEN_TRADE, "quantity": 0}],
        )


@pytest.mark.asyncio
async def test_startup_reconciliation_blocks_extra_broker_leg():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot(
        extra=(_synthetic_position("SPXW  260625C06150000", long=1),)
    )
    schwab.get_todays_orders.return_value = []

    with pytest.raises(RuntimeError, match="unexpected broker leg symbol"):
        await _assert_broker_state_matches_db(schwab, "SPX", [OPEN_TRADE])


@pytest.mark.asyncio
async def test_startup_reconciliation_allows_exact_signed_butterfly_ratio():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot(quantity=2)
    schwab.get_todays_orders.return_value = []

    await _assert_broker_state_matches_db(
        schwab, "SPX", [{**OPEN_TRADE, "quantity": 2}]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("long_quantity", "short_quantity"),
    [(2, 0), (0, 1), (0, 3)],
    ids=["wrong-sign", "partial", "oversized"],
)
async def test_startup_reconciliation_blocks_wrong_center_quantity(
    long_quantity, short_quantity
):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot(
        center_long=long_quantity, center_short=short_quantity
    )
    schwab.get_todays_orders.return_value = []

    with pytest.raises(RuntimeError, match="quantity mismatch"):
        await _assert_broker_state_matches_db(schwab, "SPX", [OPEN_TRADE])


@pytest.mark.asyncio
async def test_runtime_reconciliation_sets_gate_unsafe_for_wrong_ratio(monkeypatch):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot(
        center_short=1
    )
    schwab.get_todays_orders.return_value = []
    trades = AsyncMock()
    trades.get_open_trades.return_value = [{**OPEN_TRADE, "id": 7}]
    intents = AsyncMock()
    intents.intents_for_day.return_value = []
    gate = BrokerStateGate()

    async def stop_after_one_iteration(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", stop_after_one_iteration)
    with pytest.raises(asyncio.CancelledError):
        await broker_reconciler_loop(
            schwab, "SPX", trades, intents, gate, active_monitor=_test_monitor(7),
        )

    assert gate.unsafe
    assert "quantity mismatch" in gate.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["broker authentication failed", "database unavailable"])
async def test_runtime_reconciliation_degrades_readiness_on_dependency_failure(
    monkeypatch, failure
):
    schwab = AsyncMock()
    trades = AsyncMock()
    intents = AsyncMock()
    gate = BrokerStateGate()
    if failure.startswith("broker"):
        trades.get_open_trades.return_value = []
        schwab.get_account_snapshot.side_effect = RuntimeError(failure)
    else:
        trades.get_open_trades.side_effect = RuntimeError(failure)

    async def stop_after_one_iteration(_):
        raise asyncio.CancelledError

    set_readiness(None)
    monkeypatch.setattr(asyncio, "sleep", stop_after_one_iteration)
    critical_notifier = Mock(notify_critical=AsyncMock(return_value=False))
    with pytest.raises(asyncio.CancelledError):
        await broker_reconciler_loop(
            schwab,
            "SPX",
            trades,
            intents,
            gate,
            critical_notifier=critical_notifier,
        )

    assert gate.reason == failure
    assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
    critical_notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")
    set_readiness(None)


@pytest.mark.asyncio
async def test_runtime_reconciliation_resolution_rearms_alert(monkeypatch):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = []
    trades = AsyncMock()
    open_reads = 0

    async def get_open_trades(_underlying):
        nonlocal open_reads
        open_reads += 1
        if open_reads == 1:
            raise RuntimeError("database unavailable")
        return []

    trades.get_open_trades.side_effect = get_open_trades
    intents = AsyncMock()
    intents.intents_for_day.return_value = []
    gate = BrokerStateGate()
    critical_notifier = Mock(
        notify_critical=AsyncMock(),
        resolve_critical=AsyncMock(),
        retry_pending_resolutions=AsyncMock(),
    )
    sleeps = 0

    async def stop_after_recovery(_):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise asyncio.CancelledError

    set_readiness(None)
    monkeypatch.setattr(asyncio, "sleep", stop_after_recovery)
    with pytest.raises(asyncio.CancelledError):
        await broker_reconciler_loop(
            schwab,
            "SPX",
            trades,
            intents,
            gate,
            critical_notifier=critical_notifier,
        )

    critical_notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")
    critical_notifier.resolve_critical.assert_awaited_once_with("reconciliation_failure")
    critical_notifier.retry_pending_resolutions.assert_awaited_once_with()
    assert not gate.unsafe
    assert readiness_snapshot() == (True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [TerminalOrderError("REJECTED", "redacted"), AmbiguousOrderError("unknown")],
)
async def test_entry_loop_stops_after_unsafe_order_error(monkeypatch, error):
    trade_service = Mock()
    trade_service.attempt_entry = AsyncMock(side_effect=error)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    critical_notifier = Mock(notify_critical=AsyncMock())
    await entry_loop(trade_service, Mock(), critical_notifier=critical_notifier)

    trade_service.attempt_entry.assert_awaited_once()
    critical_notifier.notify_critical.assert_awaited_once_with("broker_ambiguity")
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


@pytest.mark.asyncio
async def test_live_entry_loop_halt_raises_so_the_process_restarts(monkeypatch):
    trade_service = Mock()
    trade_service.attempt_entry = AsyncMock(side_effect=AmbiguousOrderError("unknown"))
    position_service = Mock()
    position_service.config.execution.paper_trading = False
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    critical_notifier = Mock(notify_critical=AsyncMock())
    with pytest.raises(LiveTradingHaltedError, match="entry stopped"):
        await entry_loop(trade_service, position_service, critical_notifier=critical_notifier)

    critical_notifier.notify_critical.assert_awaited_once_with("broker_ambiguity")
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


@pytest.mark.asyncio
async def test_startup_refuses_a_working_bot_owned_order_but_runtime_allows_it():
    # After a restart, nothing waits on the previous process's resting exit, and the
    # monitor would hand it to the operator as if it were theirs.
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot()
    working = _runtime_fill(closing=True)
    schwab.get_todays_orders.return_value = [{
        **working, "status": "WORKING", "filledQuantity": 0, "orderActivityCollection": [],
    }]
    intents = AsyncMock()
    intents.intents_for_day.return_value = [
        {"id": 2, "side": "EXIT", "status": "WORKING", "broker_order_id": "55", "trade_id": 7}
    ]
    intents.update_broker_status.return_value = IntentStatusUpdate(True, "WORKING")
    open_rows = [{**OPEN_TRADE, "id": 7}]

    with pytest.raises(RuntimeError, match="working bot-owned"):
        await _assert_broker_state_matches_db(schwab, "SPX", open_rows, intents)
    await _assert_broker_state_matches_db(
        schwab, "SPX", open_rows, intents, allow_repair=False, active_monitor=_test_monitor(7)
    )


def _unresolved_exit_state(status, broker_order_id=None, orders=()):
    # An ambiguous exit submit: the fly's legs still match, the EXIT intent stays active.
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot()
    schwab.get_todays_orders.return_value = list(orders)
    intents = AsyncMock()
    intents.intents_for_day.return_value = [{
        "id": 2, "side": "EXIT", "status": status,
        "broker_order_id": broker_order_id, "trade_id": 7,
    }]
    return schwab, intents


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["UNKNOWN_ABORTED", "SUBMITTING", "SUBMITTED"])
async def test_startup_refuses_an_open_trade_exit_intent_with_no_broker_order(status):
    # The next exit's create_intent would hit the active-exit unique index forever.
    schwab, intents = _unresolved_exit_state(status)

    with pytest.raises(RuntimeError, match=rf"cannot be matched.*\({status}, no order id\)"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents
        )


@pytest.mark.asyncio
async def test_startup_refuses_an_exit_intent_whose_order_is_not_in_todays_orders():
    schwab, intents = _unresolved_exit_state("SUBMITTED", broker_order_id="55")

    with pytest.raises(RuntimeError, match=r"cannot be matched.*\(SUBMITTED, order not found\)"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_status", ["CANCELED", "REJECTED"])
async def test_startup_allows_an_exit_intent_its_final_broker_order_resolves(broker_status):
    order = {
        "orderId": 55, "status": broker_status,
        "orderLegCollection": [{"instrument": {"symbol": s}} for s in (LOWER, CENTER, UPPER)],
    }
    schwab, intents = _unresolved_exit_state(
        "CANCEL_REQUESTED", broker_order_id="55", orders=[order]
    )

    await _assert_broker_state_matches_db(schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents)

    intents.update_broker_status.assert_awaited_once_with(2, broker_status, order)


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_repair", [True, False])
async def test_replaced_exit_intent_requires_reconciliation_only_at_startup(allow_repair):
    legs = [{"instrument": {"symbol": s}} for s in (LOWER, CENTER, UPPER)]
    replaced = {"orderId": 55, "status": "REPLACED", "orderLegCollection": legs}
    canceled = {"orderId": 56, "status": "CANCELED", "orderLegCollection": legs}
    schwab, intents = _unresolved_exit_state(
        "CANCEL_REQUESTED", broker_order_id="55", orders=[replaced, canceled]
    )

    intents.update_broker_status.return_value = IntentStatusUpdate(True, "REPLACED")

    async def reconcile():
        await _assert_broker_state_matches_db(
            schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents,
            allow_repair=allow_repair, active_monitor=None if allow_repair else _test_monitor(7),
        )

    if allow_repair:
        with pytest.raises(
            RuntimeError, match=r"exit intent.*order REPLACED.*manual reconciliation"
        ):
            await reconcile()
    else:
        await reconcile()
    intents.update_broker_status.assert_awaited_once_with(2, "REPLACED", replaced)


@pytest.mark.asyncio
async def test_runtime_leaves_an_in_flight_exit_intent_to_its_monitor():
    # Every live submit has a SUBMITTING intent with no order id for a moment.
    schwab, intents = _unresolved_exit_state("SUBMITTING")

    await _assert_broker_state_matches_db(
        schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents,
        allow_repair=False, active_monitor=_test_monitor(7),
    )


@pytest.mark.asyncio
async def test_startup_ignores_an_unresolved_exit_intent_of_a_trade_that_is_not_open():
    schwab, intents = _unresolved_exit_state("UNKNOWN_ABORTED")

    # Another trade is open and matches the broker.
    await _assert_broker_state_matches_db(schwab, "SPX", [{**OPEN_TRADE, "id": 8}], intents)
    # No trade is open and the broker is flat.
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    await _assert_broker_state_matches_db(schwab, "SPX", [], intents)


@pytest.mark.asyncio
async def test_startup_reports_an_unknown_working_order_before_an_unresolved_exit_intent():
    # The working order is the likely ambiguous submit and the more urgent fact.
    order = {
        "orderId": 99, "status": "WORKING",
        "orderLegCollection": [{"instrument": {"symbol": s}} for s in (LOWER, CENTER, UPPER)],
    }
    schwab, intents = _unresolved_exit_state("UNKNOWN_ABORTED", orders=[order])

    with pytest.raises(RuntimeError, match="unknown active SPX order"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents
        )


@pytest.mark.asyncio
async def test_startup_reports_broker_flat_before_an_unresolved_exit_intent():
    # A filled ambiguous exit: the existing flat-broker refusal keeps its message.
    schwab, intents = _unresolved_exit_state("UNKNOWN_ABORTED")
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}

    with pytest.raises(RuntimeError, match="broker is flat"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents
        )


TODAY = dt.date(2026, 11, 19)
TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}


class _IntentTable:
    """broker_order_intents in memory, with the two reads' predicates (the SQL itself is
    checked against Postgres in tests/integration/test_database_smoke.py)."""

    def __init__(self, *rows):
        self.rows = [{"underlying": "SPX", "broker_order_id": None, **row} for row in rows]
        self.update_broker_status = AsyncMock(side_effect=self._update)
        self.active_exit_reads = 0

    async def _update(self, intent_id, status, payload):
        row = next(row for row in self.rows if row["id"] == intent_id)
        row.update(status=status, raw_broker_payload=payload)
        return IntentStatusUpdate(True, status)

    async def intents_for_day(self, underlying, trade_date):
        return [
            dict(row) for row in self.rows
            if row["underlying"] == underlying and row["trade_date"] == trade_date
        ]

    async def active_exit_intents_for_trades(self, underlying, trade_ids):
        self.active_exit_reads += 1
        return [
            dict(row) for row in self.rows
            if row["underlying"] == underlying and row["side"] == "EXIT"
            and row["trade_id"] in trade_ids and row["status"] not in TERMINAL
        ]


def _exit_intent(trade_date, status="SUBMITTING", broker_order_id=None, trade_id=7, **row):
    return {"id": 2, "side": "EXIT", "trade_id": trade_id, "trade_date": trade_date,
            "status": status, "broker_order_id": broker_order_id, **row}


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [-1, 1], ids=["dated-before-today", "dated-after-today"])
@pytest.mark.parametrize(
    ("broker_order_id", "reason"), [(None, "no order id"), ("55", "order not found")]
)
async def test_startup_refuses_an_open_trade_exit_intent_dated_outside_the_session(
    days, broker_order_id, reason
):
    # The active-exit index is per trade, not per day, so the date-scoped read missed it.
    schwab, _ = _unresolved_exit_state("SUBMITTING")
    intents = _IntentTable(
        _exit_intent(TODAY + dt.timedelta(days=days), broker_order_id=broker_order_id)
    )

    with pytest.raises(RuntimeError, match=rf"cannot be matched.*\(SUBMITTING, {reason}\)"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents, trade_date=TODAY
        )


@pytest.mark.asyncio
async def test_startup_syncs_an_exit_intent_found_by_both_reads_once():
    # The same row from both reads: one status sync, and its REPLACED order still refuses.
    legs = [{"instrument": {"symbol": s}} for s in (LOWER, CENTER, UPPER)]
    replaced = {"orderId": 55, "status": "REPLACED", "orderLegCollection": legs}
    schwab, _ = _unresolved_exit_state("SUBMITTED", orders=[replaced])
    intents = _IntentTable(_exit_intent(TODAY, "SUBMITTED", "55"))

    with pytest.raises(RuntimeError, match=r"unresolved exit intent \(order REPLACED\)"):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents, trade_date=TODAY
        )

    assert intents.active_exit_reads == 1
    intents.update_broker_status.assert_awaited_once_with(2, "REPLACED", replaced)


@pytest.mark.asyncio
async def test_startup_ignores_old_intents_that_hold_no_open_trade():
    yesterday = TODAY - dt.timedelta(days=1)
    schwab, _ = _unresolved_exit_state("SUBMITTING")
    intents = _IntentTable(
        _exit_intent(yesterday, trade_id=8, id=3),  # a CLOSED trade's
        _exit_intent(yesterday, underlying="NDX", id=4),  # another underlying's
        _exit_intent(yesterday, "CANCELED", "50", id=5),  # final history of the OPEN trade
        _exit_intent(yesterday, "FILLED", "51", id=6),
        {"id": 9, "side": "ENTRY", "trade_id": None, "trade_date": yesterday,
         "status": "UNKNOWN_ABORTED"},  # an old entry: its index key is yesterday's
    )

    await _assert_broker_state_matches_db(
        schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents, trade_date=TODAY
    )

    assert intents.active_exit_reads == 1


@pytest.mark.asyncio
async def test_runtime_does_not_read_exit_intents_outside_the_session():
    # The monitor owns its in-flight exit; the extra read is startup-only.
    schwab, _ = _unresolved_exit_state("SUBMITTING")
    intents = _IntentTable(_exit_intent(TODAY), _exit_intent(TODAY - dt.timedelta(days=1), id=3))

    await _assert_broker_state_matches_db(
        schwab, "SPX", [{**OPEN_TRADE, "id": 7}], intents,
        trade_date=TODAY, allow_repair=False, active_monitor=_test_monitor(7),
    )

    assert intents.active_exit_reads == 0


@pytest.mark.asyncio
async def test_startup_still_settles_a_prior_session_trade_with_posted_settlement(monkeypatch):
    # Broker flat and Schwab's closing transactions posted: they are the settlement evidence.
    yesterday = TODAY - dt.timedelta(days=1)
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": []}}
    schwab.get_todays_orders.return_value = []
    schwab.get_transactions_for_day.return_value = [{"settlement": "redacted"}]
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.broker_cash_settlement_from_transactions",
        lambda transactions, trade: Mock() if transactions else None,
    )
    trade = {
        **OPEN_TRADE, "id": 7, "trade_date": yesterday, "direction": "CALL",
        "lower_strike": 6000, "center_strike": 6050, "upper_strike": 6100, "entry_price": 1.0,
    }
    intents = _IntentTable(_exit_intent(yesterday))

    with pytest.raises(RuntimeError, match="exit intent"):
        await _assert_broker_state_matches_db(schwab, "SPX", [trade], intents, trade_date=TODAY)
    await _assert_broker_state_matches_db(schwab, "SPX", [trade], _IntentTable(), trade_date=TODAY)


LEGS = [{"instrument": {"symbol": s}} for s in (LOWER, CENTER, UPPER)]
FLAT = {"securitiesAccount": {"positions": []}}


def _entry_intent(status, broker_order_id=None, **row):
    return {"id": 3, "side": "ENTRY", "trade_id": None, "trade_date": TODAY,
            "status": status, "broker_order_id": broker_order_id, **row}


def _test_monitor(trade_id):
    monitor = ActiveMonitor()
    monitor.track(trade_id, asyncio.current_task())
    return monitor


def _runtime_open_trade():
    fill = parse_broker_fill(_runtime_fill(), 1)
    return {
        **OPEN_TRADE, "id": 7, "trade_date": TODAY, "underlying": "SPX",
        "status": "OPEN", "entry_time": fill.execution_time, "entry_price": fill.net_fill_price,
        "direction": "CALL", "wing_width": 50, "lower_strike": 6000,
        "center_strike": 6050, "upper_strike": 6100,
    }


def _filled_entry_state():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot()
    schwab.get_todays_orders.return_value = [_runtime_fill()]
    intents = _IntentTable(_entry_intent(
        "FILLED", "55", candidate_snapshot=_runtime_open_trade(), quantity=1,
        raw_broker_payload=_runtime_fill(),
    ))
    trades = AsyncMock()
    trades.get_open_trades.return_value = []
    trades.get_trades_for_date.return_value = []
    return schwab, intents, trades


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "outcome"), [
    ("poll", "monitored"), ("poll", "failed"), ("poll", "cancelled"),
    ("link", "monitored"), ("risk", "monitored"),
])
async def test_runtime_waits_for_entry_handoff(monkeypatch, stage, outcome):
    # Dec 14: the broker reconciler found the fill while the entry still looked WORKING.
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    schwab, intents, trades = _filled_entry_state()
    if stage == "poll":
        intents.rows[0].update(status="WORKING", raw_broker_payload=None)
    else:
        trades.get_open_trades.return_value = [_runtime_open_trade()]
        if stage == "risk":
            intents.rows[0]["trade_id"] = 7
    owner, monitor, gate = ActiveEntry(), ActiveMonitor(), BrokerStateGate()
    submitted, fill_seen, persist, checked = (asyncio.Event() for _ in range(4))
    notifier = AsyncMock()

    async def sync_fill(intent_id, status, _order):
        assert (intent_id, status) == (3, "FILLED")
        intents.rows[0]["status"] = status
        intents.rows[0]["raw_broker_payload"] = _order
        fill_seen.set()
        return IntentStatusUpdate(True, status)

    wait_for_persistence = owner.wait_for_persistence

    async def wait(*args, **kwargs):
        fill_seen.set()
        return await wait_for_persistence(*args, **kwargs)

    monkeypatch.setattr(owner, "wait_for_persistence", wait)

    async def attempt():
        owner.begin(3)
        owner.bind_order("55")
        if stage != "poll":
            owner.observe_fill(3)
        submitted.set()
        await persist.wait()
        if outcome == "failed":
            raise AmbiguousOrderError("persistence failed")
        trades.get_open_trades.return_value = [_runtime_open_trade()]
        intents.rows[0]["trade_id"] = 7
        return Mock(trade_id=7), Mock()

    async def hold_monitor(*_):
        await asyncio.Event().wait()

    async def pause(_seconds):
        if asyncio.current_task().get_name() == "reconciler":
            checked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "sleep", pause)
    intents.update_broker_status.side_effect = sync_fill
    service = Mock(attempt_entry=AsyncMock(side_effect=attempt))
    position = Mock(monitor_loop=hold_monitor)
    position.config.execution.paper_trading = False
    set_readiness(None)
    tasks = [asyncio.create_task(entry_loop(
        service, position, broker_gate=gate, active_monitor=monitor, active_entry=owner,
    ))]
    try:
        await asyncio.wait_for(submitted.wait(), timeout=1)
        tasks.append(asyncio.create_task(broker_reconciler_loop(
            schwab, "SPX", trades, intents, gate, critical_notifier=notifier,
            active_monitor=monitor, active_entry=owner,
        ), name="reconciler"))
        await asyncio.wait_for(fill_seen.wait(), timeout=1)
        assert not checked.is_set()
        notifier.notify_critical.assert_not_awaited()
        if outcome == "cancelled":
            tasks[0].cancel()
        else:
            persist.set()
        await asyncio.wait_for(checked.wait(), timeout=1)
        if outcome == "monitored":
            assert monitor.trade_id == 7 and not gate.unsafe
            assert readiness_snapshot() == (True, None)
            notifier.notify_critical.assert_not_awaited()
        else:
            assert monitor.trade_id is None and gate.unsafe
            assert "broker_reconciliation_unsafe" in readiness_snapshot()[1]
            notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")
            if outcome == "failed":
                with pytest.raises(LiveTradingHaltedError, match="entry stopped"):
                    await tasks[0]
            else:
                assert tasks[0].cancelled()
        service.attempt_entry.assert_awaited_once()
        trades.insert_trade.assert_not_awaited()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["account_snapshot", "todays_orders"])
async def test_runtime_rechecks_stale_entry_after_monitor_handoff(during):
    # Dec 28: the owner finished after the OPEN query, before the broker reads returned.
    schwab, intents, trades = _filled_entry_state()
    monitor, notifier = ActiveMonitor(), AsyncMock()
    broker_read = getattr(schwab, f"get_{during}")

    async def handoff():
        trades.get_open_trades.return_value = [_runtime_open_trade()]
        intents.rows[0]["trade_id"] = 7
        monitor.track(7, asyncio.current_task())
        return broker_read.return_value

    broker_read.side_effect = handoff
    await _reconcile_broker_state(
        schwab, "SPX", None, intents, trades, notifier, TODAY, allow_repair=False,
        active_monitor=monitor, active_entry=ActiveEntry(),
    )

    assert trades.get_open_trades.await_count == 2
    assert schwab.get_todays_orders.await_count == 2
    assert schwab.get_account_snapshot.await_count == 2
    notifier.notify_critical.assert_not_awaited()
    trades.insert_trade.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem", ["wrong_intent", "wrong_order", "expired", "ambiguous", "extra_leg", "wrong_ratio"],
)
async def test_runtime_does_not_defer_an_unsafe_fill(monkeypatch, problem):
    schwab, intents, trades = _filled_entry_state()
    owner, notifier = ActiveEntry(), AsyncMock()
    owner.begin(4 if problem == "wrong_intent" else 3)
    owner.bind_order("56" if problem == "wrong_order" else "55")
    if problem == "expired":
        monkeypatch.setattr("butterfly_guy.execution.order_manager.monotonic", lambda: 1)
        owner.observe_fill(3)
        monkeypatch.setattr("butterfly_guy.execution.order_manager.monotonic", lambda: 100)
    elif problem == "ambiguous":
        intents.rows.append({**intents.rows[0], "id": 4, "broker_order_id": "56"})
    elif problem == "extra_leg":
        schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot(
            extra=(_synthetic_position("SPXW  260625C06150000", long=1),)
        )
    elif problem == "wrong_ratio":
        schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot(center_short=1)

    async with asyncio.timeout(1):
        with pytest.raises((RuntimeError, TimeoutError)):
            await _reconcile_broker_state(
                schwab, "SPX", None, intents, trades, notifier, TODAY, allow_repair=False,
                active_monitor=ActiveMonitor(), active_entry=owner,
            )
    notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")
    trades.insert_trade.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_open", "link", "monitored", "fresh_intent", "fresh_trade"),
    [
        pytest.param(True, None, None, {}, {}, id="unlinked-open"),
        pytest.param(True, None, 7, {}, {}, id="unlinked-monitored"),
        pytest.param(True, 7, None, {}, {}, id="linked-unmonitored"),
        pytest.param(True, 7, 8, {}, {}, id="wrong-monitor"),
        pytest.param(False, 8, 7, {}, {}, id="wrong-link"),
        pytest.param(False, 7, None, {}, {}, id="no-monitor"),
        pytest.param(False, 7, 7, {}, {"quantity": 2}, id="wrong-trade-quantity"),
        pytest.param(False, 7, 7, {}, None, id="read-failed"),
        pytest.param(False, 7, 7, {"quantity": 2}, {}, id="changed-quantity"),
        pytest.param(False, 7, 7, {"broker_order_id": "56"}, {}, id="changed-order"),
    ],
)
async def test_runtime_entry_requires_verified_handoff(
    initial_open, link, monitored, fresh_intent, fresh_trade,
):
    # A matching OPEN row alone is insufficient evidence of a successful handoff.
    schwab, intents, trades = _filled_entry_state()
    monitor, notifier = ActiveMonitor(), AsyncMock()
    row = _runtime_open_trade()
    if monitored:
        monitor.track(monitored, asyncio.current_task())
    intent = {**intents.rows[0], "trade_id": link}
    intents.intents_for_day = AsyncMock(side_effect=[[intent], [{**intent, **fresh_intent}]])
    trades.get_open_trades.side_effect = [
        [row] if initial_open else [],
        RuntimeError("read failed") if fresh_trade is None else [{**row, **fresh_trade}],
    ]

    with pytest.raises(RuntimeError):
        await _reconcile_broker_state(
            schwab, "SPX", None, intents, trades, notifier, TODAY, allow_repair=False,
            active_monitor=monitor, monitored_trade_id=monitor.trade_id, active_entry=ActiveEntry(),
        )
    notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")
    trades.insert_trade.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["another_owner", "duplicate_link"])
async def test_runtime_rejects_ambiguous_ownership_even_with_monitor(conflict):
    schwab, intents, trades = _filled_entry_state()
    monitor, owner, notifier = ActiveMonitor(), ActiveEntry(), AsyncMock()
    monitor.track(7, asyncio.current_task())
    row = {**OPEN_TRADE, "id": 7}
    intents.rows[0]["trade_id"] = 7
    if conflict == "another_owner":
        owner.begin(3)
        owner.bind_order("56")
        trades.get_open_trades.side_effect = [[], [row]]
    else:
        intents.rows.append({**intents.rows[0], "id": 4, "broker_order_id": "56"})
        trades.get_open_trades.return_value = [row]

    with pytest.raises(RuntimeError):
        await _reconcile_broker_state(
            schwab, "SPX", None, intents, trades, notifier, TODAY, allow_repair=False,
            active_monitor=monitor, monitored_trade_id=monitor.trade_id, active_entry=owner,
        )
    notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")


@pytest.mark.asyncio
async def test_runtime_reconciles_fill_before_trade_insert_without_duplicate_entry(monkeypatch):
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    set_readiness(None)
    fill_visible = asyncio.Event()
    allow_insert = asyncio.Event()
    first_check_done = asyncio.Event()
    allow_recheck = asyncio.Event()
    monitor_started = asyncio.Event()
    gate_cleared = asyncio.Event()
    gate = BrokerStateGate()
    real_clear = gate.clear

    def track_clear() -> None:
        real_clear()
        gate_cleared.set()

    gate.clear = track_clear
    active_monitor = ActiveMonitor()
    schwab, intents, trades = _filled_entry_state()
    candidate = Mock()
    trade = Mock(trade_id=7)

    async def persist_entry():
        fill_visible.set()
        await allow_insert.wait()
        trades.get_open_trades.return_value = [_runtime_open_trade()]
        intents.rows[0]["trade_id"] = 7
        return trade, candidate

    async def monitor_position(open_trade, selected):
        assert (open_trade, selected) == (trade, candidate)
        monitor_started.set()
        await asyncio.Event().wait()

    async def pause_between_cycles(_seconds):
        if asyncio.current_task().get_name() == "reconciler" and not first_check_done.is_set():
            first_check_done.set()
            await allow_recheck.wait()
        else:
            await asyncio.Event().wait()

    async def resolve_alert(condition):
        assert condition == "reconciliation_failure"

    monkeypatch.setattr(asyncio, "sleep", pause_between_cycles)
    trade_service = Mock(attempt_entry=AsyncMock(side_effect=persist_entry))
    notifier = AsyncMock(resolve_critical=AsyncMock(side_effect=resolve_alert))
    tasks = [asyncio.create_task(entry_loop(
        trade_service, Mock(monitor_loop=monitor_position),
        broker_gate=gate, active_monitor=active_monitor,
    ))]
    try:
        await asyncio.wait_for(fill_visible.wait(), timeout=1)
        tasks.append(asyncio.create_task(broker_reconciler_loop(
            schwab, "SPX", trades, intents, gate,
            critical_notifier=notifier, active_monitor=active_monitor,
        ), name="reconciler"))
        await asyncio.wait_for(first_check_done.wait(), timeout=1)
        assert gate.unsafe and "with no OPEN trade" in gate.reason
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
        assert active_monitor.trade_id is None
        notifier.notify_critical.assert_awaited_once_with("reconciliation_failure")

        allow_insert.set()
        await asyncio.wait_for(monitor_started.wait(), timeout=1)
        assert active_monitor.trade_id == 7
        allow_recheck.set()
        await asyncio.wait_for(gate_cleared.wait(), timeout=1)
        assert not gate.unsafe
        assert readiness_snapshot() == (True, None)
        trade_service.attempt_entry.assert_awaited_once()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("intent", "orders", "match"),
    [
        (
            _entry_intent("SUBMITTED", "55"),
            [{"orderId": 55, "status": "REPLACED", "orderLegCollection": LEGS},
             {"orderId": 56, "status": "CANCELED", "orderLegCollection": LEGS}],
            r"SPX has an unresolved entry intent \(order REPLACED\); manual reconciliation",
        ),
        (_entry_intent("SUBMITTING"), [], r"entry intent that cannot be matched.*no order id"),
        (_entry_intent("UNKNOWN_ABORTED"), [], r"\(UNKNOWN_ABORTED, no order id\)"),
        (_entry_intent("SUBMITTED", "55"), [], r"\(SUBMITTED, order not found\)"),
    ],
    ids=["replaced", "submitting", "unknown-aborted", "order-not-found"],
)
async def test_startup_refuses_an_unresolved_entry_intent(intent, orders, match):
    # It holds today's active-entry index: re-adopting it would only block every entry.
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = orders

    with pytest.raises(RuntimeError, match=match):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [], _IntentTable(intent), trade_date=TODAY
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replacement", "positions", "match"),
    [
        ("WORKING", FLAT, "unknown active SPX order"),
        ("FILLED", _synthetic_butterfly_snapshot(), "DB has no OPEN trade"),
    ],
)
async def test_startup_reports_the_replacement_before_the_replaced_entry_intent(
    replacement, positions, match
):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = positions
    schwab.get_todays_orders.return_value = [
        {"orderId": 55, "status": "REPLACED", "orderLegCollection": LEGS},
        {"orderId": 56, "status": replacement, "orderLegCollection": LEGS},
    ]

    with pytest.raises(RuntimeError, match=match):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [], _IntentTable(_entry_intent("SUBMITTED", "55")),
            trade_date=TODAY,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_repair", [True, False], ids=["startup", "runtime"])
@pytest.mark.parametrize("intent", [
    _entry_intent("CANCELED", "55"),
    _exit_intent(TODAY, "CANCELED", "55"),
], ids=["entry", "exit"])
async def test_sync_never_reopens_an_intent_closed_by_the_runbook(intent, allow_repair):
    # Schwab lists an order edited in ToS as REPLACED all session. Once the operator has
    # closed its intent by the runbook, the sync must not copy REPLACED back over it.
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = (
        _synthetic_butterfly_snapshot() if intent["side"] == "EXIT" else FLAT
    )
    schwab.get_todays_orders.return_value = [
        {"orderId": 55, "status": "REPLACED", "orderLegCollection": LEGS},
        {"orderId": 56, "status": "CANCELED", "orderLegCollection": LEGS},
    ]
    intents = _IntentTable(intent)
    open_rows = [{**OPEN_TRADE, "id": 7}] if intent["side"] == "EXIT" else []

    await _assert_broker_state_matches_db(
        schwab, "SPX", open_rows, intents, trade_date=TODAY,
        allow_repair=allow_repair, active_monitor=None if allow_repair else _test_monitor(7),
    )

    intents.update_broker_status.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("recorded", "broker", "synced"), [
    ("CANCEL_REQUESTED", "CANCELED", "CANCELED"),  # open -> final
    ("SUBMITTED", "REPLACED", "REPLACED"),  # open -> REPLACED, still refused below
    ("CANCELED", "FILLED", "FILLED"),  # final -> final: a fill is never hidden
])
async def test_sync_still_records_broker_evidence_that_does_not_reopen(
    recorded, broker, synced
):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    order = {"orderId": 55, "status": broker, "orderLegCollection": LEGS}
    schwab.get_todays_orders.return_value = [order]
    intents = _IntentTable(_entry_intent(recorded, "55"))

    with contextlib.suppress(RuntimeError):
        await _assert_broker_state_matches_db(
            schwab, "SPX", [], intents, trade_date=TODAY
        )

    intents.update_broker_status.assert_awaited_once_with(3, synced, order)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CANCELED", "REJECTED", "EXPIRED"])
async def test_startup_accepts_final_entry_intents(status):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = []

    await _assert_broker_state_matches_db(
        schwab, "SPX", [], _IntentTable(_entry_intent(status, "55")), trade_date=TODAY
    )


@pytest.mark.asyncio
async def test_startup_accepts_the_filled_entry_of_its_open_trade():
    schwab, intents, _ = _filled_entry_state()
    intents.rows[0]["trade_id"] = 7
    await _assert_broker_state_matches_db(
        schwab, "SPX", [_runtime_open_trade()], intents, trade_date=TODAY
    )


@pytest.mark.asyncio
async def test_runtime_leaves_an_in_flight_entry_intent_to_its_attempt():
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = []

    active_entry = ActiveEntry()
    active_entry.begin(3)
    accepted = await _assert_broker_state_matches_db(
        schwab, "SPX", [], _IntentTable(_entry_intent("SUBMITTING")),
        trade_date=TODAY, allow_repair=False, active_entry=active_entry,
    )
    assert accepted.pending_entry


@pytest.mark.asyncio
async def test_live_entry_loop_cancelled_mid_attempt_shuts_down_without_a_halt(monkeypatch):
    # SIGTERM during an intent INSERT: a clean cancellation, no halt and no page.
    trade_service = Mock(config=Mock(strategy=Mock(underlying="SPX")))
    trade_service.attempt_entry = AsyncMock(side_effect=asyncio.CancelledError)
    position_service = Mock()
    position_service.config.execution.paper_trading = False
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    critical_notifier = Mock(notify_critical=AsyncMock())
    set_readiness(None)

    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, position_service, critical_notifier=critical_notifier)

    critical_notifier.notify_critical.assert_not_awaited()
    assert readiness_snapshot() == (True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        EntryOrderReplacedError("operator replaced bot entry order"),
        IntentPersistenceError("entry order was rejected at submit (HTTP 400), but ..."),
        IntentPersistenceError("entry intent creation outcome is unknown; "
                               "no broker order submitted; manual reconciliation required"),
    ],
    ids=["replaced", "unrecorded-rejection", "uncertain-create"],
)
async def test_live_entry_loop_halts_on_entry_intent_safety_errors(monkeypatch, error):
    trade_service = Mock(
        config=Mock(strategy=Mock(underlying="SPX")),
        decision_queries=Mock(log_event=AsyncMock()),
    )
    trade_service.attempt_entry = AsyncMock(side_effect=error)
    position_service = Mock()
    position_service.config.execution.paper_trading = False
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    async def no_second_attempt(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", no_second_attempt)
    critical_notifier = Mock(notify_critical=AsyncMock())
    set_readiness(None)
    with pytest.raises(LiveTradingHaltedError, match="entry stopped: ") as caught:
        await entry_loop(trade_service, position_service, critical_notifier=critical_notifier)

    assert caught.value.__cause__ is error

    trade_service.attempt_entry.assert_awaited_once()
    critical_notifier.notify_critical.assert_awaited_once_with("broker_ambiguity")
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, UniqueViolationError])
async def test_entry_loop_repeated_errors_degrade_and_recover(
    monkeypatch, error_type,
):
    trade_service = Mock(
        config=Mock(strategy=Mock(underlying="SPX")),
        decision_queries=Mock(log_event=AsyncMock()),
    )
    trade_service.attempt_entry = AsyncMock(
        side_effect=[
            error_type("invalid SQL"),
            error_type("invalid SQL"),
            error_type("invalid SQL"),
            error_type("invalid SQL"),
            None,
            error_type("invalid SQL"),
            error_type("invalid SQL"),
            error_type("invalid SQL"),
        ]
    )
    metric = Mock()
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.entry_loop_errors.labels",
        Mock(return_value=metric),
    )
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    sleeps = 0

    async def stop_after_two_episodes(_):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 5:
            assert readiness_snapshot() == (True, None)
        if sleeps == 8:
            raise asyncio.CancelledError

    set_readiness(None)
    monkeypatch.setattr(asyncio, "sleep", stop_after_two_episodes)
    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, Mock())

    assert trade_service.attempt_entry.await_count == 8
    assert metric.inc.call_count == 7
    assert trade_service.decision_queries.log_event.await_count == 7
    assert trade_service.decision_queries.log_event.await_args_list[0] == call(
        "entry_loop_error",
        {"error": "invalid SQL", "consecutive_failures": 1},
        underlying="SPX",
    )
    assert readiness_snapshot() == (False, "entry_loop_repeated_failures")
    set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,condition",
    [
        (
            BrokerFillError("missing execution evidence"),
            "broker_ambiguity",
        ),
        (
            SettlementEvidenceError("missing settlement evidence"),
            "settlement_failure",
        ),
        (
            ExitPersistenceError("broker exit fill was not saved"),
            "reconciliation_failure",
        ),
    ],
)
async def test_entry_loop_alerts_after_monitor_safety_error(
    monkeypatch, error, condition
):
    trade_service = Mock(attempt_entry=AsyncMock())
    position_service = Mock()
    position_service.monitor_loop.return_value = _never_awaited()
    monitor_task = Mock()
    monitor_task.done.return_value = True
    monitor_task.cancelled.return_value = False
    monitor_task.exception.return_value = error

    def create_task(coro, **_kwargs):
        coro.close()
        return monitor_task

    monkeypatch.setattr(asyncio, "create_task", create_task)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    critical_notifier = Mock(notify_critical=AsyncMock())
    await entry_loop(
        trade_service,
        position_service,
        recovered_trade=Mock(trade_id=7),
        recovered_candidate=Mock(),
        critical_notifier=critical_notifier,
    )

    trade_service.attempt_entry.assert_not_awaited()
    critical_notifier.notify_critical.assert_awaited_once_with(condition)
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


@pytest.mark.asyncio
async def test_entry_loop_alerts_monitor_failure_after_market_close(monkeypatch):
    trade_service = Mock(attempt_entry=AsyncMock())
    position_service = Mock()
    position_service.monitor_loop.return_value = _never_awaited()
    monitor_task = Mock()
    monitor_task.done.return_value = True
    monitor_task.cancelled.return_value = False
    monitor_task.exception.return_value = SettlementEvidenceError("missing evidence")

    def create_task(coro, **_kwargs):
        coro.close()
        return monitor_task

    async def fail_if_waiting_for_open(_):
        raise AssertionError("monitor failure was deferred until the market opens")

    monkeypatch.setattr(asyncio, "create_task", create_task)
    monkeypatch.setattr(asyncio, "sleep", fail_if_waiting_for_open)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: False)

    critical_notifier = Mock(notify_critical=AsyncMock())
    await entry_loop(
        trade_service,
        position_service,
        recovered_trade=Mock(trade_id=7),
        recovered_candidate=Mock(),
        critical_notifier=critical_notifier,
    )

    trade_service.attempt_entry.assert_not_awaited()
    critical_notifier.notify_critical.assert_awaited_once_with("settlement_failure")
    assert readiness_snapshot() == (False, "broker_order_state_unsafe")
    set_readiness(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("paper_trading,halts", [(False, True), (True, False)])
async def test_live_entry_loop_halts_when_its_monitor_dies_of_any_error(
    monkeypatch, paper_trading, halts
):
    # Halt audit 2026-11-19: a non-broker monitor crash used to re-arm the entry loop.
    # With one trade a day nothing re-enters, so a live fly was left open, unmonitored
    # and unannounced (no halt log line for health.sh, no alert).
    trade_service = Mock(attempt_entry=AsyncMock(return_value=None))
    position_service = Mock()
    position_service.config.execution.paper_trading = paper_trading
    position_service.monitor_loop.return_value = _never_awaited()
    monitor_task = Mock()
    monitor_task.done.return_value = True
    monitor_task.cancelled.return_value = False
    monitor_task.exception.return_value = RuntimeError("unexpected monitor crash")

    def create_task(coro, **_kwargs):
        coro.close()
        return monitor_task

    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "create_task", create_task)
    monkeypatch.setattr(asyncio, "sleep", stop)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    critical_notifier = Mock(notify_critical=AsyncMock())
    set_readiness(None)
    if halts:
        # Live exits non-zero so on-failure restarts into the startup reconcile.
        with pytest.raises(LiveTradingHaltedError, match="unexpected monitor crash"):
            await entry_loop(
                trade_service, position_service, recovered_trade=Mock(trade_id=7),
                recovered_candidate=Mock(), critical_notifier=critical_notifier,
            )
        critical_notifier.notify_critical.assert_awaited_once_with("broker_ambiguity")
        assert readiness_snapshot() == (False, "broker_order_state_unsafe")
        trade_service.attempt_entry.assert_not_awaited()
    else:
        with pytest.raises(asyncio.CancelledError):
            await entry_loop(
                trade_service, position_service, recovered_trade=Mock(trade_id=7),
                recovered_candidate=Mock(), critical_notifier=critical_notifier,
            )
        critical_notifier.notify_critical.assert_not_awaited()
        trade_service.attempt_entry.assert_awaited_once()
    set_readiness(None)


@pytest.mark.asyncio
async def test_entry_loop_registers_recovered_monitor_for_reconciler(monkeypatch):
    started = asyncio.Event()

    async def monitor_loop(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: False)

    active_monitor = ActiveMonitor()
    loop = asyncio.create_task(entry_loop(
        Mock(attempt_entry=AsyncMock()),
        Mock(monitor_loop=monitor_loop),
        recovered_trade=Mock(trade_id=7),
        recovered_candidate=Mock(),
        active_monitor=active_monitor,
    ))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert active_monitor.trade_id == 7

    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop
    # The monitor stopped with its supervisor.
    assert active_monitor.trade_id is None


def _run_daily_reset_once(monkeypatch, today, classify, sleeps_before_stop=2):
    """Drive one daily_reset_loop pass: midnight reset, then regime reclassification."""
    et = dt.timezone(dt.timedelta(hours=-4))
    clock = iter([
        dt.datetime.combine(today - dt.timedelta(days=1), dt.time(23, 0), tzinfo=et),
        dt.datetime.combine(today, dt.time(0, 0), tzinfo=et),
        dt.datetime.combine(today, dt.time(23, 0), tzinfo=et),
    ])
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > sleeps_before_stop:
            raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.now_eastern", lambda: next(clock))
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: today)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.classify_market_regime", classify)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return sleeps


@pytest.mark.asyncio
async def test_daily_reset_reclassifies_regime_before_entry(monkeypatch):
    classify = AsyncMock(return_value=Regime.BULL)
    sleeps = _run_daily_reset_once(monkeypatch, dt.date(2026, 9, 28), classify)
    trade_service = Mock(regime=Regime.UNKNOWN)
    daily_bars = Mock()

    with pytest.raises(asyncio.CancelledError):
        await daily_reset_loop(Mock(get_or_create=AsyncMock()), "SPX", trade_service, daily_bars)

    assert trade_service.regime == Regime.BULL
    classify.assert_awaited_once_with(daily_bars, "SPX")
    # Waits from the midnight reset until 09:45 ET, after the 09:30 daily-bar refresh.
    assert sleeps[1] == 9 * 3600 + 45 * 60


@pytest.mark.asyncio
async def test_daily_reset_skips_regime_on_non_trading_day(monkeypatch):
    classify = AsyncMock(return_value=Regime.BULL)
    # Saturday: the midnight sleep, then straight to the next midnight sleep.
    _run_daily_reset_once(monkeypatch, dt.date(2026, 9, 26), classify, sleeps_before_stop=1)
    trade_service = Mock(regime=Regime.CHOP)

    with pytest.raises(asyncio.CancelledError):
        await daily_reset_loop(Mock(get_or_create=AsyncMock()), "SPX", trade_service, Mock())

    classify.assert_not_awaited()
    assert trade_service.regime == Regime.CHOP


@pytest.mark.asyncio
async def test_daily_reset_keeps_regime_when_reclassification_fails(monkeypatch):
    classify = AsyncMock(side_effect=RuntimeError("db down"))
    _run_daily_reset_once(monkeypatch, dt.date(2026, 9, 28), classify)
    trade_service = Mock(regime=Regime.CHOP)

    with pytest.raises(asyncio.CancelledError):
        await daily_reset_loop(Mock(get_or_create=AsyncMock()), "SPX", trade_service, Mock())

    assert trade_service.regime == Regime.CHOP


async def _never_awaited():
    pass


def test_live_config_rejects_non_spx_live_money(monkeypatch):
    monkeypatch.setenv("LIVE_EXPECTED_SCHWAB_ACCOUNT_ID", "123")
    monkeypatch.setenv("LIVE_ACCOUNT_ALLOCATION", "20000")
    monkeypatch.setenv("LIVE_MAX_ACCOUNT_DAILY_LOSS", "500")
    config = AppConfig(
        schwab=SchwabSettings(account_id="123"),
        strategy=StrategySettings(underlying="NDX"),
        execution=ExecutionSettings(paper_trading=False, allow_live_trading=True),
    )

    with pytest.raises(RuntimeError, match="SPX/XSP-canary-only"):
        _assert_live_config_supported(config, GatewayClientSettings())


def test_live_config_rejects_gateway_market_data(monkeypatch):
    config = AppConfig(
        strategy=StrategySettings(underlying="SPX"),
        execution=ExecutionSettings(paper_trading=False, allow_live_trading=True),
    )
    gateway_settings = GatewayClientSettings(
        SCHWAB_ACCESS_MODE="gateway",
        SCHWAB_GATEWAY_URL="http://gateway:8011",
        SCHWAB_GATEWAY_API_KEY="internal-key",
    )

    with pytest.raises(
        RuntimeError,
        match="SCHWAB_ACCESS_MODE=direct.*force-fresh option-chain contract",
    ):
        _assert_live_config_supported(config, gateway_settings)


def test_paper_config_allows_gateway_market_data():
    config = AppConfig(
        execution=ExecutionSettings(paper_trading=True),
    )
    gateway_settings = GatewayClientSettings(
        SCHWAB_ACCESS_MODE="gateway",
        SCHWAB_GATEWAY_URL="http://gateway:8011",
        SCHWAB_GATEWAY_API_KEY="internal-key",
    )

    _assert_live_config_supported(config, gateway_settings)


def test_live_config_rejects_xsp_without_canary_confirmation(monkeypatch):
    monkeypatch.delenv("LIVE_XSP_CANARY", raising=False)
    monkeypatch.setenv("LIVE_EXPECTED_SCHWAB_ACCOUNT_ID", "123")
    monkeypatch.setenv("LIVE_ACCOUNT_ALLOCATION", "20000")
    monkeypatch.setenv("LIVE_MAX_ACCOUNT_DAILY_LOSS", "50")
    config = AppConfig(
        schwab=SchwabSettings(account_id="123"),
        strategy=StrategySettings(underlying="XSP"),
        execution=ExecutionSettings(paper_trading=False, allow_live_trading=True),
        risk=RiskSettings(max_daily_loss=50.0, max_position_size=1),
    )

    with pytest.raises(RuntimeError, match="LIVE_XSP_CANARY=true"):
        _assert_live_config_supported(config, GatewayClientSettings())


def test_live_config_allows_confirmed_xsp_canary(monkeypatch):
    monkeypatch.setenv("LIVE_XSP_CANARY", "true")
    monkeypatch.setenv("LIVE_EXPECTED_SCHWAB_ACCOUNT_ID", "123")
    monkeypatch.setenv("LIVE_ACCOUNT_ALLOCATION", "20000")
    monkeypatch.setenv("LIVE_MAX_ACCOUNT_DAILY_LOSS", "50")
    config = AppConfig(
        schwab=SchwabSettings(account_id="123"),
        strategy=StrategySettings(underlying="XSP"),
        execution=ExecutionSettings(paper_trading=False, allow_live_trading=True),
        risk=RiskSettings(max_daily_loss=50.0, max_position_size=1),
    )

    _assert_live_config_supported(config, GatewayClientSettings())


def test_live_config_rejects_spx_live_without_account_confirmation(monkeypatch):
    monkeypatch.delenv("LIVE_EXPECTED_SCHWAB_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("LIVE_ACCOUNT_ALLOCATION", raising=False)
    monkeypatch.delenv("LIVE_MAX_ACCOUNT_DAILY_LOSS", raising=False)
    config = AppConfig(
        schwab=SchwabSettings(account_id="123"),
        strategy=StrategySettings(underlying="SPX"),
        execution=ExecutionSettings(paper_trading=False, allow_live_trading=True),
    )

    with pytest.raises(RuntimeError, match="LIVE_EXPECTED_SCHWAB_ACCOUNT_ID"):
        _assert_live_config_supported(config, GatewayClientSettings())


def test_live_config_allows_spx_live_when_explicitly_confirmed(monkeypatch):
    monkeypatch.setenv("LIVE_EXPECTED_SCHWAB_ACCOUNT_ID", "123")
    monkeypatch.setenv("LIVE_ACCOUNT_ALLOCATION", "20000")
    monkeypatch.setenv("LIVE_MAX_ACCOUNT_DAILY_LOSS", "500")
    config = AppConfig(
        schwab=SchwabSettings(account_id="123"),
        strategy=StrategySettings(underlying="SPX"),
        execution=ExecutionSettings(paper_trading=False, allow_live_trading=True),
        risk=RiskSettings(max_daily_loss=500.0),
    )

    _assert_live_config_supported(config, GatewayClientSettings())


@pytest.mark.asyncio
async def test_sigterm_cancels_supervised_loops_and_task_group_exits_cleanly():
    """SIGTERM must unwind the TaskGroup without reporting a shutdown as an error.

    The app is PID 1 in its container, so an uncaught SIGTERM is discarded and
    Docker escalates to SIGKILL (exit 137). Cancelling the children lets the
    group exit normally, which is what lets main()'s finally block close the pool.
    """
    running = asyncio.Event()
    cleanup_ran = False

    async def forever() -> None:
        running.set()
        while True:
            await asyncio.sleep(3600)

    try:
        async with asyncio.TaskGroup() as tg:
            supervised = [
                tg.create_task(forever(), name="loop-a"),
                tg.create_task(forever(), name="loop-b"),
            ]
            install_shutdown_handler(supervised)
            await running.wait()
            os.kill(os.getpid(), signal.SIGTERM)
    finally:
        cleanup_ran = True
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)

    # Reaching here at all means the group raised no ExceptionGroup.
    assert cleanup_ran
    assert all(task.cancelled() for task in supervised)


@pytest.mark.asyncio
async def test_sigterm_stops_a_recovered_monitor_before_resource_cleanup(monkeypatch):
    """Review 2026-11-20 finding 5: the monitor runs outside the TaskGroup, so entry_loop
    must cancel and await it before main() closes the broker client and DB."""
    order: list[str] = []
    started = asyncio.Event()

    async def monitor_loop(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            order.append("monitor_stopped")

    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: False)
    position_service = Mock(monitor_loop=monitor_loop)
    try:
        async with asyncio.TaskGroup() as tg:
            supervised = [tg.create_task(entry_loop(
                Mock(), position_service, recovered_trade=Mock(trade_id=7),
                recovered_candidate=Mock(),
            ), name="entry_loop")]
            install_shutdown_handler(supervised)
            await asyncio.wait_for(started.wait(), timeout=1)
            os.kill(os.getpid(), signal.SIGTERM)
    finally:
        order.append("cleanup")
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)

    assert order == ["monitor_stopped", "cleanup"]
    assert supervised[0].cancelled()


@pytest.mark.asyncio
async def test_sibling_failure_stops_a_new_trade_monitor_and_still_propagates(monkeypatch):
    order: list[str] = []
    started = asyncio.Event()

    async def monitor_loop(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            order.append("monitor_stopped")

    async def failing_sibling() -> None:
        await started.wait()
        raise RuntimeError("collector died")

    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    trade_service = Mock(
        attempt_entry=AsyncMock(return_value=(Mock(trade_id=8), Mock())),
        config=AppConfig(),
    )
    position_service = Mock(monitor_loop=monitor_loop, config=AppConfig())
    with pytest.raises(ExceptionGroup) as group:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(entry_loop(trade_service, position_service))
            tg.create_task(failing_sibling())
    order.append("cleanup")

    assert [str(e) for e in group.value.exceptions] == ["collector died"]
    assert order == ["monitor_stopped", "cleanup"]
    trade_service.attempt_entry.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_second_cancel_waits_for_the_monitor_cleanup(monkeypatch):
    """Codex review of #103: a repeated cancel must not end entry_loop mid-cleanup."""
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    monitor: asyncio.Task | None = None

    async def monitor_loop(*_args, **_kwargs):
        nonlocal monitor
        monitor = asyncio.current_task()
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: False)
    loop = asyncio.create_task(entry_loop(
        Mock(), Mock(monitor_loop=monitor_loop),
        recovered_trade=Mock(trade_id=7), recovered_candidate=Mock(),
    ))
    await asyncio.wait_for(started.wait(), timeout=1)
    loop.cancel()
    await asyncio.wait_for(cleaning.wait(), timeout=1)
    loop.cancel()
    await asyncio.sleep(0.05)
    assert not loop.done()  # still draining

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await loop
    assert monitor is not None and monitor.done()


@pytest.mark.asyncio
async def test_position_background_tasks_are_joined_before_cleanup():
    """Codex review of #103: detached pending-exit and post-exit work is joined."""
    from butterfly_guy.services.position_service import PositionService

    stopped: list[str] = []

    async def work(name: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(name)

    service = PositionService.__new__(PositionService)
    pending = asyncio.create_task(work("pending_exit"))
    service._background_tasks = {pending}
    service._post_exit_task = asyncio.create_task(work("post_exit"))
    await asyncio.sleep(0)

    await service.stop_background_tasks()

    assert sorted(stopped) == ["pending_exit", "post_exit"]
    assert pending.cancelled() and service._post_exit_task.cancelled()
    # Nothing started yet (no monitor ran) is a no-op.
    await PositionService.__new__(PositionService).stop_background_tasks()


@pytest.mark.asyncio
async def test_shutdown_handler_tolerates_already_finished_tasks():
    async def done_immediately() -> None:
        return None

    task = asyncio.create_task(done_immediately())
    await task

    try:
        install_shutdown_handler([task])
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0)
    finally:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)

    assert not task.cancelled()


@pytest.mark.asyncio
async def test_token_reload_loop_survives_a_failed_reload(monkeypatch):
    """A reload failure must not take the trading loop down with it.

    The old client still holds a working access token, so the correct response to a
    bad document is to log and try again -- not to fault the TaskGroup.
    """
    outcomes = [RuntimeError("bad document"), True]
    calls: list[bool] = []

    async def reload_if_reauthorized(*, force_reload=False):
        outcome = outcomes[len(calls)]
        calls.append(force_reload)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    schwab = Mock(reload_if_reauthorized=reload_if_reauthorized)
    token_reload_gate = BrokerStateGate()
    errors = Mock()
    monkeypatch.setattr("butterfly_guy.scripts.run_live.log.error", errors)

    task = asyncio.create_task(token_reload_loop(schwab, token_reload_gate, interval=0))
    while len(calls) < 2:
        await asyncio.sleep(0)
    task.cancel()

    assert len(calls) == 2, "loop stopped after the failure instead of retrying"
    assert calls == [False, True]
    errors.assert_called_once()
    assert errors.call_args.args[0] == "schwab_token_reload_failed"
    assert not token_reload_gate.unsafe


@pytest.mark.asyncio
@pytest.mark.parametrize("account_status", [200, 401])
async def test_token_lock_timeout_recovery_validates_unchanged_token(monkeypatch, account_status):
    """An unchanged token must be validated before clearing a transient reload failure."""
    schwab = SchwabClientWrapper(SchwabSettings(account_id="123"))
    old_client = Mock()
    schwab._client = old_client
    schwab._account_hash = "HASH"
    schwab._creation_timestamp = 1000
    read_marker = Mock(
        side_effect=[TokenLockTimeoutError("timed out waiting for the token lock"), 1000]
    )
    monkeypatch.setattr(schwab, "_read_creation_timestamp", read_marker)
    response = Mock(status_code=account_status)
    response.json.return_value = [{"accountNumber": "123", "hashValue": "HASH"}]
    candidate = Mock(
        get_account_numbers=AsyncMock(return_value=response),
        close_async_session=AsyncMock(),
    )
    build_client = Mock(return_value=candidate)
    monkeypatch.setattr(schwab, "_build_client", build_client)
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.asyncio.sleep",
        AsyncMock(side_effect=[None, None, asyncio.CancelledError]),
    )
    token_reload_gate = BrokerStateGate()
    set_readiness(None)

    try:
        with pytest.raises(asyncio.CancelledError):
            await token_reload_loop(schwab, token_reload_gate, interval=0)

        assert read_marker.call_count == 2
        build_client.assert_called_once()
        candidate.get_account_numbers.assert_awaited_once()
        recovered = account_status == 200
        assert token_reload_gate.unsafe is not recovered
        assert readiness_snapshot()[0] is recovered
        assert schwab.client is (candidate if recovered else old_client)
        if recovered:
            old_client.close_async_session.assert_not_called()
        else:
            candidate.close_async_session.assert_awaited_once()
    finally:
        set_readiness(None)


@pytest.mark.asyncio
async def test_failed_token_reload_blocks_new_entries(monkeypatch):
    async def reload_if_reauthorized(*, force_reload=False):
        raise RuntimeError("candidate token rejected")

    token_reload_gate = BrokerStateGate()
    reload_task = asyncio.create_task(
        token_reload_loop(
            Mock(reload_if_reauthorized=reload_if_reauthorized),
            token_reload_gate,
            interval=0,
        )
    )
    while not token_reload_gate.unsafe:
        await asyncio.sleep(0)
    reload_task.cancel()

    trade_service = Mock(attempt_entry=AsyncMock())
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    async def stop_after_blocked_entry(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", stop_after_blocked_entry)
    with pytest.raises(asyncio.CancelledError):
        await entry_loop(
            trade_service,
            Mock(),
            token_reload_gate=token_reload_gate,
        )

    trade_service.attempt_entry.assert_not_awaited()
    set_readiness(None)


class _StatefulRiskQueries:
    """Minimal in-memory daily_risk_state for P&L bookkeeping tests."""

    def __init__(self) -> None:
        self.state = {"trade_count": 1, "realized_pnl": 0.0, "halted": False}
        self.db = Mock()
        self.db.pool.execute = AsyncMock(side_effect=self._execute)

    async def _execute(self, sql, *args):
        if "SET realized_pnl = $1" in sql:
            self.state["realized_pnl"] = args[0]

    async def get_or_create(self, trade_date, underlying):
        return dict(self.state)

    async def update_pnl(self, trade_date, pnl_delta, underlying):
        self.state["realized_pnl"] += pnl_delta

    async def set_halted(self, trade_date, underlying):
        self.state["halted"] = True

    async def get_weekly_pnl(self, underlying, session_date):
        return 0.0

    async def get_recent_closed_pnls(self, underlying, limit):
        return []


@pytest.mark.asyncio
async def test_restart_with_open_trade_does_not_double_count_entry_cost():
    today = dt.date(2026, 6, 25)
    queries = _StatefulRiskQueries()
    engine = RiskEngine(RiskSettings(max_daily_loss=500.0), queries)
    trade = TradeRecord(trade_id=1, trade_date=today, entry_price=2.00, quantity=1)

    await _sync_startup_risk_pnl(engine, 0.0, trade, today)
    assert queries.state["realized_pnl"] == 0.0

    # Exit at $3.00 on a $2.00 entry: +$1.00 x 100 multiplier, recorded on close.
    await engine.record_pnl(100.0, today)

    assert queries.state["realized_pnl"] == pytest.approx(100.0)
    assert not queries.state["halted"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trade_date", "entry_price"),
    [(dt.date(2026, 9, 1), 0.33), (dt.date(2026, 9, 24), 0.39)],
)
async def test_xsp_restart_then_worthless_settlement_books_one_loss(
    trade_date, entry_price
):
    queries = _StatefulRiskQueries()
    engine = RiskEngine(RiskSettings(max_daily_loss=50.0), queries, underlying="XSP")
    trade = TradeRecord(
        trade_id=1, trade_date=trade_date, entry_price=entry_price, quantity=1
    )

    # The old startup path reserved the debit in realized_pnl, then added it
    # again when a worthless fly settled, falsely breaching the $50 limit.
    await _sync_startup_risk_pnl(engine, 0.0, trade, trade_date)
    assert queries.state["realized_pnl"] == 0.0
    assert engine._committed_exposure[trade_date] == pytest.approx(entry_price * 100)

    await engine.record_pnl(-entry_price * 100, trade_date)

    assert queries.state["realized_pnl"] == pytest.approx(-entry_price * 100)
    assert not queries.state["halted"]
    assert trade_date not in engine._committed_exposure


@pytest.mark.asyncio
async def test_restart_open_trade_exposure_blocks_entry_until_closed(monkeypatch):
    today = dt.date(2026, 6, 25)
    queries = _StatefulRiskQueries()
    queries.state.update(trade_count=0, realized_pnl=-100.0)
    engine = RiskEngine(
        RiskSettings(max_daily_loss=500.0, max_trades_per_day=2), queries
    )
    trade = TradeRecord(trade_id=1, trade_date=today, entry_price=4.50, quantity=1)
    monkeypatch.setattr("butterfly_guy.risk.risk_engine.is_market_open", lambda: True)
    monkeypatch.setattr("butterfly_guy.risk.risk_engine.is_trading_day", lambda _d: True)

    await _sync_startup_risk_pnl(engine, -100.0, trade, today)
    allowed, reason = await engine.can_trade(trade_date=today)

    assert not allowed
    assert "open_exposure" in reason
    assert not queries.state["halted"]

    await engine.record_pnl(50.0, today)
    allowed, reason = await engine.can_trade(trade_date=today)

    assert allowed, reason
    assert queries.state["realized_pnl"] == pytest.approx(-50.0)


@pytest.mark.asyncio
async def test_entry_loop_collector_only_exits_without_attempting_entry(monkeypatch):
    trade_service = Mock()
    trade_service.attempt_entry = AsyncMock()
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    await entry_loop(trade_service, Mock(), allow_entries=False)

    trade_service.attempt_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_entry_loop_collector_only_drains_recovered_trade_then_exits(monkeypatch):
    trade_service = Mock()
    trade_service.attempt_entry = AsyncMock()
    position_service = Mock()
    position_service.monitor_loop = AsyncMock()
    trade = TradeRecord(trade_id=42, trade_date=dt.date(2026, 12, 18), entry_price=2.0)
    candidate = Mock()
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)

    await entry_loop(
        trade_service,
        position_service,
        recovered_trade=trade,
        recovered_candidate=candidate,
        recovered_peak=3.5,
        allow_entries=False,
    )

    position_service.monitor_loop.assert_awaited_once_with(
        trade, candidate, recovered_peak=3.5
    )
    trade_service.attempt_entry.assert_not_awaited()


def test_startup_realized_pnl_prefers_confirmed_net_cash_for_live_intraday():
    from butterfly_guy.scripts.run_live import _startup_realized_pnl

    trades = [
        # Live intraday with confirmed, non-stale broker net cash P&L.
        {
            "entry_price": 3.85,
            "exit_price": 1.80,
            "pnl": -2.05,
            "quantity": 1,
            "exit_reason": "drawdown_morning",
            "metadata": {
                "broker_cash_pnl": {
                    "fee_status": "confirmed",
                    "gross_pnl_usd": -205.0,
                    "actual_fees_usd": 9.22,
                    "net_pnl_usd": -214.22,
                }
            },
        },
        # Live intraday with stale broker_cash_pnl falls back to gross ledger.
        {
            "entry_price": 2.00,
            "exit_price": 1.50,
            "pnl": -0.50,
            "quantity": 1,
            "exit_reason": "drawdown_morning",
            "metadata": {
                "broker_cash_pnl": {
                    "fee_status": "confirmed",
                    "gross_pnl_usd": -60.0,
                    "actual_fees_usd": 9.0,
                    "net_pnl_usd": -69.0,
                }
            },
        },
        # Paper trade already includes modeled fees in pnl.
        {
            "entry_price": 1.00,
            "exit_price": 1.25,
            "pnl": 0.20,
            "quantity": 1,
            "exit_reason": "drawdown_morning",
            "metadata": {"paper_fill_model": "ask_mark_v1"},
        },
        # Cash settlement already stores net cash in pnl.
        {
            "entry_price": 1.00,
            "exit_price": 0.00,
            "pnl": -1.04,
            "quantity": 1,
            "exit_reason": "cash_settled",
            "metadata": {},
        },
    ]

    assert _startup_realized_pnl(trades) == pytest.approx(-214.22 - 50.0 + 20.0 - 104.0)


def _runtime_fill(order_id="55", *, closing=False):
    when = "2026-11-19T16:31:00+00:00" if closing else "2026-11-19T16:30:00+00:00"
    return {
        "orderId": order_id,
        "status": "FILLED",
        "orderType": "NET_CREDIT" if closing else "NET_DEBIT",
        "quantity": 1,
        "filledQuantity": 1,
        "remainingQuantity": 0,
        "orderLegCollection": [
            {"legId": index, "quantity": qty, "instruction": instruction,
             "instrument": {"symbol": symbol}}
            for index, (symbol, qty, instruction) in enumerate(zip(
                (LOWER, CENTER, UPPER), (1, 2, 1),
                ("SELL_TO_CLOSE", "BUY_TO_CLOSE", "SELL_TO_CLOSE") if closing
                else ("BUY_TO_OPEN", "SELL_TO_OPEN", "BUY_TO_OPEN"), strict=True,
            ), start=1)
        ],
        "orderActivityCollection": [{"executionLegs": [
            {"legId": index, "price": price, "quantity": qty, "time": when}
            for index, (price, qty) in enumerate(((0.1, 1), (0.2, 2), (0.7, 1)), start=1)
        ]}],
    }


async def _runtime_pass(monkeypatch, schwab, trades, intents, gate, **kwargs):
    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", stop)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    with pytest.raises(asyncio.CancelledError):
        await broker_reconciler_loop(schwab, "SPX", trades, intents, gate, **kwargs)


@pytest.mark.parametrize("already_unsafe", [False, True])
@pytest.mark.parametrize("case", ["flat-fill", "unmonitored-open", "canceled-execution",
                                  "unreadable-working", "mixed-orders", "opening-on-fly",
                                  "malformed-order-id"])
async def test_runtime_rejects_unaccounted_broker_state(monkeypatch, already_unsafe, case):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = []
    trades = AsyncMock()
    trades.get_open_trades.return_value = []
    trades.get_trades_for_date.return_value = []
    intents = _IntentTable()
    monitor = ActiveMonitor()
    fill = _runtime_fill()
    if case == "flat-fill":
        intents = _IntentTable(_entry_intent(
            "FILLED", "55", raw_broker_payload=fill, candidate_snapshot=OPEN_TRADE, quantity=1,
        ))
    if case == "canceled-execution":
        schwab.get_todays_orders.return_value = [{**fill, "status": "CANCELED"}]
    if case == "unreadable-working":
        schwab.get_todays_orders.return_value = [{"orderId": 101, "status": "WORKING"}]
    if case in {"unmonitored-open", "mixed-orders", "opening-on-fly", "malformed-order-id"}:
        schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot()
        trades.get_open_trades.return_value = [{**OPEN_TRADE, "id": 7}]
    if case in {"mixed-orders", "opening-on-fly", "malformed-order-id"}:
        monitor.track(7, asyncio.current_task())
        working = {"orderId": 99, "status": "WORKING",
                   "orderLegCollection": fill["orderLegCollection"]}
        if case == "malformed-order-id":
            working = {
                **_runtime_fill({"unexpected": "object"}, closing=True),
                "status": "WORKING", "filledQuantity": 0, "orderActivityCollection": [],
            }
        schwab.get_todays_orders.return_value = [working]
        if case == "mixed-orders":
            intents = _IntentTable(_exit_intent(TODAY, "CANCELED", "55"))
            schwab.get_todays_orders.return_value = [{
                "orderId": 55, "status": "CANCELED", "childOrderStrategies": [working],
            }]
    gate = BrokerStateGate()
    set_readiness(None)
    try:
        if already_unsafe:
            gate.set_unsafe("prior failure")
            set_readiness("broker_reconciliation_unsafe")
        await _runtime_pass(monkeypatch, schwab, trades, intents, gate, active_monitor=monitor)
        assert gate.unsafe
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")
    finally:
        set_readiness(None)


async def test_runtime_latches_before_notifying(monkeypatch):
    schwab = AsyncMock()
    trades = AsyncMock()
    trades.get_open_trades.side_effect = RuntimeError("read failed")
    gate = BrokerStateGate()
    states_at_notification = []

    async def notify(condition):
        assert condition == "reconciliation_failure"
        states_at_notification.append((gate.unsafe, readiness_snapshot()))

    set_readiness(None)
    try:
        await _runtime_pass(monkeypatch, schwab, trades, _IntentTable(), gate,
                            critical_notifier=Mock(notify_critical=AsyncMock(side_effect=notify)))
        assert states_at_notification == [(True, (False, "broker_reconciliation_unsafe"))]
    finally:
        set_readiness(None)


@pytest.mark.parametrize("already_unsafe", [False, True])
async def test_risk_stall_and_refused_stale_working_keep_gate_latched(monkeypatch, already_unsafe):
    schwab, intents, trades = _filled_entry_state()
    owner, monitor, gate = ActiveEntry(), ActiveMonitor(), BrokerStateGate()
    at_risk, finish_risk = asyncio.Event(), asyncio.Event()
    entered_monitor = asyncio.Event()
    clock = [100.0]
    monkeypatch.setattr("butterfly_guy.execution.order_manager.monotonic", lambda: clock[0])
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    set_readiness(None)

    async def attempt():
        attempt_id = owner.begin(3)
        owner.bind_order(" 55 ", attempt_id=attempt_id)
        owner.mark_order_persisted(3, "55", attempt_id=attempt_id)
        owner.observe_fill(3, order_id="55", attempt_id=attempt_id)
        assert intents.rows[0]["status"] == "FILLED"
        trades.get_open_trades.return_value = [_runtime_open_trade()]  # INSERT
        intents.rows[0]["trade_id"] = 7  # LINK
        at_risk.set()
        await finish_risk.wait()
        return Mock(trade_id=7), Mock()

    async def monitor_position(*_):
        entered_monitor.set()
        await asyncio.Event().wait()

    async def pause_entry(_):
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "sleep", pause_entry)
    position = Mock(monitor_loop=monitor_position)
    position.config.execution.paper_trading = False
    task = asyncio.create_task(entry_loop(
        Mock(attempt_entry=AsyncMock(side_effect=attempt)),
        position, broker_gate=gate, active_monitor=monitor, active_entry=owner,
    ))
    try:
        await asyncio.wait_for(at_risk.wait(), timeout=1)
        # Expire before the first wait, with the row inserted and linked but no monitor.
        clock[0] = owner.snapshot().deadline
        if already_unsafe:
            gate.set_unsafe("prior failure")
            set_readiness("broker_reconciliation_unsafe")
        await _runtime_pass(monkeypatch, schwab, trades, intents, gate,
                            active_entry=owner, active_monitor=monitor)
        assert gate.unsafe and monitor.trade_id is None

        working = {**_runtime_fill(), "status": "WORKING", "filledQuantity": 0,
                   "orderActivityCollection": []}
        schwab.get_todays_orders.return_value = [working]
        durable = dict(intents.rows[0])
        read_intents = intents.intents_for_day
        stale = {**durable, "status": "WORKING", "raw_broker_payload": None}
        intents.intents_for_day = AsyncMock(side_effect=[[stale], [durable]])
        intents.update_broker_status.side_effect = None
        intents.update_broker_status.return_value = IntentStatusUpdate(False, "FILLED")
        await _runtime_pass(monkeypatch, schwab, trades, intents, gate,
                            active_entry=owner, active_monitor=monitor)
        intents.update_broker_status.assert_awaited_once_with(3, "WORKING", working)
        assert gate.unsafe and monitor.trade_id is None
        assert readiness_snapshot() == (False, "broker_reconciliation_unsafe")

        monkeypatch.setattr(asyncio, "sleep", pause_entry)
        finish_risk.set()
        await asyncio.wait_for(entered_monitor.wait(), timeout=1)
        schwab.get_todays_orders.return_value = [_runtime_fill()]
        intents.intents_for_day = read_intents
        await _runtime_pass(monkeypatch, schwab, trades, intents, gate,
                            active_entry=owner, active_monitor=monitor)
        assert monitor.trade_id == 7 and not gate.unsafe
        assert readiness_snapshot() == (True, None)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        set_readiness(None)


@pytest.mark.parametrize("already_unsafe", [False, True])
@pytest.mark.parametrize("after_wait", ["managed", "extra-position", "new-order", "rapid-close",
                                       "orphan", "contradictory-id", "conflicting-executions"])
async def test_runtime_refreshes_evidence_after_ack_race_and_handoff(
    monkeypatch, already_unsafe, after_wait,
):
    schwab, intents, trades = _filled_entry_state()
    intents.rows[0].update(status="SUBMITTING", broker_order_id=None, raw_broker_payload=None)
    working = {**_runtime_fill(), "status": "WORKING", "filledQuantity": 0,
               "orderActivityCollection": []}
    schwab.get_todays_orders.return_value = [working]
    owner, monitor, gate = ActiveEntry(), ActiveMonitor(), BrokerStateGate()
    at_ack, checking, finish = (asyncio.Event() for _ in range(3))
    real_wait = owner.wait_for_persistence

    async def wait_for_exact_attempt(intent_id, order_id, *, attempt_id):
        assert (intent_id, order_id, attempt_id) == (3, "55", owner.attempt_id)
        assert owner.snapshot().first_fill_observed_at is not None
        checking.set()
        return await real_wait(intent_id, order_id, attempt_id=attempt_id)

    monkeypatch.setattr(owner, "wait_for_persistence", wait_for_exact_attempt)

    async def handoff():
        attempt_id = owner.begin(3)
        owner.bind_order(" 55 ", attempt_id=attempt_id)
        at_ack.set()
        await finish.wait()
        fill = _runtime_fill(" 55 ")
        intents.rows[0].update(
            status="FILLED", broker_order_id=" 55 ", trade_id=7, raw_broker_payload=fill,
        )
        row = _runtime_open_trade()
        owner.mark_order_persisted(3, "55", attempt_id=attempt_id)
        if after_wait == "extra-position":
            schwab.get_account_snapshot.return_value = _synthetic_butterfly_snapshot(
                extra=(_synthetic_position("SPXW  260625C06150000", long=1),),
            )
        if after_wait == "contradictory-id":
            fill = {**fill, "order_id": "unrelated"}
        if after_wait == "conflicting-executions":
            fill = _runtime_fill("55")
            fill["orderActivityCollection"][0]["executionLegs"][0]["price"] = 1.2
        orders = [fill]
        if after_wait == "new-order":
            orders.append({**working, "orderId": "new"})
        if after_wait in {"rapid-close", "orphan"}:
            schwab.get_account_snapshot.return_value = FLAT
            if after_wait == "rapid-close":
                closing = _runtime_fill("operator", closing=True)
                exit_fill = parse_broker_fill(closing, 1)
                orders.append(closing)
                trades.get_trades_for_date.return_value = [{
                    **row, "status": "CLOSED", "exit_time": exit_fill.execution_time,
                    "exit_price": exit_fill.net_fill_price,
                    "metadata": {"exit_order_id": "operator"},
                }]
        else:
            trades.get_open_trades.return_value = [row]
            monitor.track(7, asyncio.current_task())
        schwab.get_todays_orders.return_value = orders
        owner.complete(3, "55", attempt_id=attempt_id)
        await asyncio.Event().wait()

    set_readiness(None)
    if already_unsafe:
        gate.set_unsafe("prior failure")
        set_readiness("broker_reconciliation_unsafe")
    entry_task = asyncio.create_task(handoff())
    reconcile = None
    try:
        await asyncio.wait_for(at_ack.wait(), timeout=1)
        reconcile = asyncio.create_task(_runtime_pass(
            monkeypatch, schwab, trades, intents, gate, active_entry=owner, active_monitor=monitor,
        ))
        await asyncio.wait_for(checking.wait(), timeout=1)
        assert gate.unsafe == already_unsafe
        finish.set()
        await asyncio.wait_for(reconcile, timeout=1)
        assert gate.unsafe == (after_wait not in {"managed", "rapid-close"})
        assert schwab.get_account_snapshot.await_count >= 2
        assert schwab.get_todays_orders.await_count >= 2
        assert trades.insert_trade.await_count == trades.close_trade.await_count == 0
    finally:
        tasks = [entry_task] if reconcile is None else [entry_task, reconcile]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        set_readiness(None)


@pytest.mark.parametrize("already_unsafe", [False, True])
@pytest.mark.parametrize("monitor_state", ["done", "cancelling", "cancelled-during-read"])
async def test_runtime_requires_live_monitor_through_last_async_read(
    monkeypatch, already_unsafe, monitor_state,
):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = [_runtime_fill("operator", closing=True)]
    trades = AsyncMock()
    trades.get_open_trades.return_value = [_runtime_open_trade()]
    monitor, gate = ActiveMonitor(), BrokerStateGate()
    worker = asyncio.create_task(asyncio.Event().wait())
    monitor.track(7, worker)

    async def read_closed(*_):
        if monitor_state == "cancelled-during-read":
            worker.cancel()
        return []

    trades.get_trades_for_date.side_effect = read_closed
    set_readiness(None)
    try:
        if already_unsafe:
            gate.set_unsafe("prior failure")
            set_readiness("broker_reconciliation_unsafe")
        if monitor_state in {"done", "cancelling"}:
            worker.cancel()
        if monitor_state == "done":
            await asyncio.gather(worker, return_exceptions=True)
        await _runtime_pass(monkeypatch, schwab, trades, _IntentTable(), gate,
                            active_monitor=monitor)
        assert gate.unsafe
        assert monitor.trade_id is None
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        set_readiness(None)


@pytest.mark.parametrize(("status", "order_id"), [
    ("FILLED", "55"), ("FILLED", None), ("CANCELED", "55"), ("PARTIALLY_FILLED", "55"),
])
async def test_runtime_does_not_forget_execution_when_history_omits_it(
    monkeypatch, status, order_id,
):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    # The FILLED case also takes the conflict-refresh path within each iteration.
    order = {**_runtime_fill(order_id), "status": status}
    schwab.get_todays_orders.side_effect = [[order], [], [], []]
    trades = AsyncMock()
    trades.get_open_trades.return_value = []
    trades.get_trades_for_date.return_value = []
    gate = BrokerStateGate()
    passes = 0

    async def stop_after_second_pass(_):
        nonlocal passes
        assert gate.unsafe
        passes += 1
        if passes == 2:
            raise asyncio.CancelledError

    set_readiness(None)
    monkeypatch.setattr(asyncio, "sleep", stop_after_second_pass)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.session_date", lambda: TODAY)
    try:
        with pytest.raises(asyncio.CancelledError):
            await broker_reconciler_loop(schwab, "SPX", trades, _IntentTable(), gate)
        assert passes == 2
    finally:
        set_readiness(None)


@pytest.mark.parametrize("already_unsafe", [False, True])
async def test_runtime_requires_new_durable_evidence_after_refused_update(
    monkeypatch, already_unsafe,
):
    schwab, intents, trades = _filled_entry_state()
    schwab.get_account_snapshot.return_value = FLAT
    cancelled = {**_runtime_fill(), "status": "CANCELED", "filledQuantity": 0,
                 "orderActivityCollection": []}
    schwab.get_todays_orders.return_value = [cancelled]
    durable = dict(intents.rows[0])
    stale = {**durable, "status": "CANCELED", "raw_broker_payload": None}
    intents.intents_for_day = AsyncMock(side_effect=[[stale], [durable], [durable]])
    intents.update_broker_status.side_effect = None
    intents.update_broker_status.return_value = IntentStatusUpdate(False, "FILLED")
    gate = BrokerStateGate()
    set_readiness(None)
    try:
        if already_unsafe:
            gate.set_unsafe("previous unsafe state")
        await _runtime_pass(monkeypatch, schwab, trades, intents, gate)
        assert gate.unsafe and "Filled entry intent" in gate.reason
        intents.update_broker_status.assert_awaited_once_with(3, "CANCELED", cancelled)
    finally:
        set_readiness(None)


@pytest.mark.parametrize("extra_after_read", [False, True])
async def test_runtime_proves_settlement_then_reads_broker_again(monkeypatch, extra_after_read):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = []
    trades = AsyncMock()
    trades.get_open_trades.return_value = [_runtime_open_trade()]
    gate = BrokerStateGate()
    monitor = _test_monitor(7)
    gate.set_unsafe("waiting for settlement")
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.now_eastern",
        lambda: dt.datetime.combine(TODAY, dt.time(17), tzinfo=EASTERN),
    )
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.broker_cash_settlement_from_transactions",
        lambda transactions, trade: Mock() if transactions and trade.trade_id == 7 else None,
    )

    async def transactions(day):
        assert day == TODAY
        if extra_after_read:
            schwab.get_todays_orders.return_value = [{
                **_runtime_fill(), "status": "WORKING", "filledQuantity": 0,
                "orderActivityCollection": [],
            }]
        return [{"settlement": "redacted"}]

    schwab.get_transactions_for_day.side_effect = transactions
    set_readiness(None)
    try:
        await _runtime_pass(
            monkeypatch, schwab, trades, _IntentTable(), gate, active_monitor=monitor,
        )
        assert gate.unsafe == extra_after_read
        assert schwab.get_todays_orders.await_count == 2
        assert schwab.get_account_snapshot.await_count == 2
    finally:
        set_readiness(None)


@pytest.mark.parametrize("already_unsafe", [False, True])
async def test_runtime_owned_working_entry_is_pending_and_does_not_clear_gate(
    monkeypatch, already_unsafe,
):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    working = {**_runtime_fill(), "status": "WORKING", "filledQuantity": 0,
               "orderActivityCollection": []}
    schwab.get_todays_orders.return_value = [working]
    trades = AsyncMock()
    trades.get_open_trades.return_value = []
    intents = _IntentTable(_entry_intent(
        "WORKING", "55", candidate_snapshot=OPEN_TRADE, quantity=1, raw_broker_payload=working,
    ))
    owner, gate = ActiveEntry(), BrokerStateGate()
    owner.begin(3)
    owner.bind_order("55")
    set_readiness(None)
    try:
        if already_unsafe:
            gate.set_unsafe("waiting on verification")
            set_readiness("broker_reconciliation_unsafe")
        await _runtime_pass(monkeypatch, schwab, trades, intents, gate, active_entry=owner)
        assert gate.unsafe == already_unsafe
        assert readiness_snapshot()[0] is not already_unsafe
    finally:
        set_readiness(None)


async def test_operator_fill_does_not_hide_a_second_unresolved_bot_exit(monkeypatch):
    schwab = AsyncMock()
    schwab.get_account_snapshot.return_value = FLAT
    schwab.get_todays_orders.return_value = [_runtime_fill("operator", closing=True)]
    trades = AsyncMock()
    trades.get_open_trades.return_value = [_runtime_open_trade()]
    trades.get_trades_for_date.return_value = []
    gate = BrokerStateGate()
    set_readiness(None)
    try:
        await _runtime_pass(
            monkeypatch, schwab, trades, _IntentTable(_exit_intent(TODAY, "WORKING", "bot")),
            gate, active_monitor=_test_monitor(7),
        )
        assert gate.unsafe and "exit order outcome is unresolved" in gate.reason
    finally:
        set_readiness(None)
