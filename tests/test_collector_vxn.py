"""Volatility-index spot collection tests ($VIX for SPX, $VXN for NDX, none for XSP)."""

from __future__ import annotations

import datetime as dt
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butterfly_guy.core.config import AppConfig
from butterfly_guy.data import collector as collector_module
from butterfly_guy.data.collector import OptionChainCollector
from butterfly_guy.data.providers import (
    ChainObservation,
    ContractTiming,
    SpotObservation,
)

EXPIRATION = dt.date(2026, 10, 5)
STAMP = dt.datetime(2026, 10, 5, 10, 0, 20, tzinfo=dt.UTC)
EVENT = dt.datetime(2026, 10, 5, 14, 0, 23, tzinfo=dt.UTC)


def _option(symbol: str) -> dict:
    return {"symbol": symbol, "bid": 1.0, "ask": 1.1, "mark": 1.05}


CHAIN = {
    "callExpDateMap": {
        f"{EXPIRATION}:0": {"6000": [_option("C6000")], "6300": [_option("C6300")]}
    },
    "putExpDateMap": {f"{EXPIRATION}:0": {"6000": [_option("P6000")]}},
}
OBSERVED = ChainObservation(
    source="schwab_rest",
    event_timestamp=EVENT,
    gateway_received_at=EVENT,
    age_seconds=0.4,
    stale=False,
    data_quality_flags=(),
    contracts={
        "C6000": ContractTiming(EVENT, 0.5),
        "P6000": ContractTiming(EVENT, 2.0),
        "C6300": ContractTiming(None, 30.0),
    },
    contracts_delivered=3,
    contracts_kept=3,
    omitted=(),
)


def _provider() -> MagicMock:
    provider = MagicMock()
    provider.get_spot_observed = AsyncMock(
        side_effect=lambda symbol: SpotObservation(
            price=24.2 if symbol == "$VXN" else 27000.0,
            source="schwab_stream",
            event_timestamp=EVENT,
            age_seconds=0.2,
        )
    )
    provider.get_option_chain_observed = AsyncMock(return_value=(CHAIN, OBSERVED))
    provider.get_spot_price = AsyncMock(
        side_effect=lambda sym: 24.5 if sym == "$VXN" else 27000.0
    )
    provider.get_option_chain = AsyncMock(return_value=CHAIN)
    return provider


@pytest.fixture(autouse=True)
def _no_side_effects():
    with (
        patch.object(collector_module, "now_eastern", return_value=STAMP),
        patch.object(collector_module, "get_0dte_expiration", return_value=EXPIRATION),
        patch.object(collector_module, "save_snapshot"),
        patch.object(collector_module, "notify", AsyncMock()),
    ):
        yield


@pytest.mark.asyncio
async def test_ndx_collects_vxn_in_timed_and_untimed_modes_and_xsp_skips_vol() -> None:
    provider_timed = _provider()
    config = AppConfig()
    config.strategy.underlying = "NDX"
    config.collector.record_timing = True
    chain_q = MagicMock()
    chain_q.bulk_insert_snapshot = AsyncMock(side_effect=lambda rows: len(rows))
    chain_q.insert_snapshot_meta = AsyncMock()
    spot_q = MagicMock()
    spot_q.insert = AsyncMock()
    collector = OptionChainCollector(config, provider_timed, chain_q, spot_q)

    assert await collector.collect_snapshot() == 3

    assert [c.args[0] for c in provider_timed.get_spot_observed.await_args_list] == ["$NDX", "$VXN"]
    assert [c.args[0] for c in spot_q.insert.await_args_list] == ["NDX", "$VXN"]
    assert spot_q.insert.await_args_list[1].args[1] == 24.2
    assert chain_q.insert_snapshot_meta.await_args.args[0]["vix_age_s"] == 0.2

    # Untimed NDX path
    provider_untimed = _provider()
    config_untimed = AppConfig()
    config_untimed.strategy.underlying = "NDX"
    config_untimed.collector.record_timing = False
    spot_q_untimed = MagicMock()
    spot_q_untimed.insert = AsyncMock()
    collector_untimed = OptionChainCollector(
        config_untimed, provider_untimed, chain_q, spot_q_untimed
    )

    assert await collector_untimed.collect_snapshot() == 3

    assert [c.args[0] for c in provider_untimed.get_spot_price.await_args_list] == ["$NDX", "$VXN"]
    assert [c.args[0] for c in spot_q_untimed.insert.await_args_list] == ["NDX", "$VXN"]
    assert spot_q_untimed.insert.await_args_list[1].args[1] == 24.5

    # XSP skips vol symbols in timed mode
    provider_xsp = _provider()
    config_xsp = AppConfig()
    config_xsp.strategy.underlying = "XSP"
    config_xsp.collector.record_timing = True
    spot_q_xsp = MagicMock()
    spot_q_xsp.insert = AsyncMock()
    collector_xsp = OptionChainCollector(config_xsp, provider_xsp, chain_q, spot_q_xsp)

    assert await collector_xsp.collect_snapshot() == 3

    assert [c.args[0] for c in provider_xsp.get_spot_observed.await_args_list] == ["$XSP"]
    assert [c.args[0] for c in spot_q_xsp.insert.await_args_list] == ["XSP"]
