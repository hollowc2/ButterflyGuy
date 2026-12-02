"""Per-trade quote-path provenance for monitor-cadence research eligibility."""

import asyncio
import datetime as dt
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.data.providers import (
    DirectSchwabMarketDataProvider,
    GatewayAuthoritativeMarketDataProvider,
)
from butterfly_guy.data.schemas import TradeRecord
from butterfly_guy.data.schwab_client import SchwabClientWrapper
from butterfly_guy.gateway_client.shadow import ShadowComparingMarketDataProvider
from butterfly_guy.services.position_service import (
    MARKET_DATA_ACCESS_KEY,
    market_data_access,
)
from tests.test_position_service_settlement import (
    _monitor_patches,
    _pos_state,
    _telemetry_service,
)


@pytest.mark.parametrize("cls,mode", [
    (GatewayAuthoritativeMarketDataProvider, "gateway"),
    (DirectSchwabMarketDataProvider, "direct"),
    (SchwabClientWrapper, "direct"),
    # Shadow reads compare the gateway but always return the direct read.
    (ShadowComparingMarketDataProvider, "direct"),
])
def test_quote_path_is_classified_from_the_provider(cls, mode):
    assert market_data_access(MagicMock(spec=cls))["access_mode"] == mode


@pytest.mark.parametrize("provider", [None, object(), AsyncMock()])
def test_unrecognized_quote_paths_are_unknown_never_direct(provider):
    assert market_data_access(provider)["access_mode"] == "unknown"


async def _run_one_poll(service, trade):
    service.position_manager.update_position_value.return_value = _pos_state(1.2, 1.2)
    service.state_machine = MagicMock()
    service.state_machine.state.name = "PROFIT"
    service.state_machine.evaluate.return_value = None
    p = _monitor_patches(trade, AsyncMock(side_effect=asyncio.CancelledError))
    with p[0], p[1], p[2], p[3], p[4], pytest.raises(asyncio.CancelledError):
        await service.monitor_loop(trade, MagicMock())
    for _ in range(3):  # let the background provenance write finish
        await asyncio.sleep(0)


async def test_each_monitor_start_appends_its_quote_path():
    service = _telemetry_service(None)
    direct = MagicMock(spec=DirectSchwabMarketDataProvider)
    direct.get_option_chain = AsyncMock(return_value={})
    service.market_data = direct
    service.trade_queries.append_metadata_item = AsyncMock()
    trade = TradeRecord(trade_id=7, trade_date=dt.date(2026, 12, 2), entry_price=1.0)

    await _run_one_poll(service, trade)
    await _run_one_poll(service, trade)  # a restart re-adopts and appends again

    calls = service.trade_queries.append_metadata_item.await_args_list
    assert [c.args[:2] for c in calls] == [(7, MARKET_DATA_ACCESS_KEY)] * 2
    item = calls[0].args[2]
    assert item["access_mode"] == "direct"
    assert item["provider"] == "DirectSchwabMarketDataProvider"
    assert dt.datetime.fromisoformat(item["monitor_started_at"]).tzinfo is not None


async def test_provenance_write_failure_cannot_stop_monitoring():
    service = _telemetry_service(None)
    service.trade_queries.append_metadata_item = AsyncMock(side_effect=RuntimeError("db"))
    trade = TradeRecord(trade_id=7, trade_date=dt.date(2026, 12, 2), entry_price=1.0)

    await _run_one_poll(service, trade)

    service.position_manager.update_position_value.assert_called()
    assert service._telemetry_failures["market_data_access_metadata"] == 1
