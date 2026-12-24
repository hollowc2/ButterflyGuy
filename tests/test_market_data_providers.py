from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from prometheus_client import REGISTRY
from schwab_gateway_sdk.client import (
    GatewayAuthenticationError,
    GatewayConnectionTimeoutError,
    GatewayMarketDataClient,
    GatewayRateLimitError,
    GatewayResponseError,
    GatewayTimeoutError,
)
from schwab_gateway_sdk.models import OptionChainResponseV1

from butterfly_guy.core.metrics import readiness_snapshot, set_readiness
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.data.providers import (
    DirectSchwabMarketDataProvider,
    GatewayAuthoritativeMarketDataProvider,
    GatewayMarketDataError,
)


@pytest.fixture(autouse=True)
def _reset_readiness_after_provider_test():
    set_readiness(None)
    yield
    set_readiness(None)


@pytest.mark.asyncio
async def test_direct_provider_delegates_without_transforming_results() -> None:
    expiration = dt.date(2026, 8, 3)
    day = dt.date(2026, 7, 31)
    client = AsyncMock()
    client.get_spot_price.return_value = 6301.25
    client.get_option_chain.return_value = {"callExpDateMap": {}}
    client.get_intraday_bars.return_value = [{"datetime": 1}]
    client.get_intraday_bars_for_day.return_value = [{"datetime": 2}]
    client.get_daily_bars.return_value = [{"datetime": 3}]
    client.get_equity_quotes.return_value = {"AAPL": {"quote": {}}}
    client.get_market_movers.return_value = [{"symbol": "AAPL"}]
    provider = DirectSchwabMarketDataProvider(client)

    assert await provider.get_spot_price("$SPX") == 6301.25
    assert await provider.get_option_chain("$SPX", expiration) == {
        "callExpDateMap": {}
    }
    assert await provider.get_intraday_bars("$SPX", 2) == [{"datetime": 1}]
    assert await provider.get_intraday_bars_for_day(
        "AAPL", day, include_extended_hours=False
    ) == [{"datetime": 2}]
    assert await provider.get_daily_bars("$VIX", 20) == [{"datetime": 3}]
    assert await provider.get_equity_quotes(["AAPL"], batch_size=25) == {
        "AAPL": {"quote": {}}
    }
    assert await provider.get_market_movers(
        "$SPX", sort_order="PERCENT_CHANGE_DOWN", frequency=5
    ) == [{"symbol": "AAPL"}]

    client.get_spot_price.assert_awaited_once_with("$SPX")
    client.get_option_chain.assert_awaited_once_with("$SPX", expiration)
    client.get_intraday_bars.assert_awaited_once_with("$SPX", 2)
    client.get_intraday_bars_for_day.assert_awaited_once_with(
        "AAPL", day, include_extended_hours=False
    )
    client.get_daily_bars.assert_awaited_once_with("$VIX", 20)
    client.get_equity_quotes.assert_awaited_once_with(["AAPL"], batch_size=25)
    client.get_market_movers.assert_awaited_once_with(
        "$SPX", sort_order="PERCENT_CHANGE_DOWN", frequency=5
    )


def _observation(**values):
    fields = {
        "stale": False,
        "age_seconds": 0.2,
        "data_quality_flags": (),
        **values,
    }
    return SimpleNamespace(**fields)


def _contract(option_type: str, symbol: str, strike: float):
    return SimpleNamespace(
        option_type=option_type,
        symbol=symbol,
        expiration=dt.date(2026, 8, 24),
        strike=strike,
        bid=1.0,
        ask=1.2,
        mark=1.1,
        last=1.05,
        total_volume=12,
        open_interest=34,
        volatility=0.2,
        delta=0.3,
        gamma=0.04,
        theta=-0.1,
        vega=0.02,
        bid_size=5,
        ask_size=6,
        rho=0.01,
        intrinsic_value=0.0,
        time_value=1.1,
        in_the_money=False,
        days_to_expiration=0,
        multiplier=100.0,
        theoretical_option_value=1.08,
        stale=False,
        age_seconds=0.2,
        data_quality_flags=(),
    )


@pytest.mark.asyncio
async def test_gateway_provider_adapts_typed_spot_and_full_chain() -> None:
    expiration = dt.date(2026, 8, 24)
    gateway = AsyncMock()
    gateway.get_spot.return_value = SimpleNamespace(
        spot=_observation(symbol="$XSP", price=632.5)
    )
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(
                _contract("CALL", "XSP CALL", 632.0),
                _contract("PUT", "XSP PUT", 632.0),
            ),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    assert await provider.get_spot_price("$XSP") == 632.5
    chain = await provider.get_option_chain("XSP", expiration)

    assert chain["underlyingPrice"] == 632.5
    call = chain["callExpDateMap"]["2026-08-24:0"]["632"][0]
    put = chain["putExpDateMap"]["2026-08-24:0"]["632"][0]
    assert (call["symbol"], put["symbol"]) == ("XSP CALL", "XSP PUT")
    assert call["totalVolume"] == 12
    gateway.get_option_chain.assert_awaited_once_with("$XSP", expiration)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"stale": True}, "stale"),
        ({"age_seconds": 31.0}, "too old"),
        ({"age_seconds": None}, "freshness is unknown"),
        ({"data_quality_flags": ("crossed_market",)}, "quality checks"),
    ],
)
async def test_gateway_provider_fails_closed_on_unusable_spot(
    overrides, message
) -> None:
    fields = {
        "symbol": "$SPX",
        "price": 6300.0,
        "stale": False,
        "age_seconds": 0.1,
        "data_quality_flags": (),
        **overrides,
    }
    gateway = AsyncMock()
    gateway.get_spot.return_value = SimpleNamespace(spot=SimpleNamespace(**fields))
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with pytest.raises(GatewayMarketDataError, match=message):
        await provider.get_spot_price("$SPX")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("supplied_symbol", "expected_symbol"),
    [
        ("SPX", "$SPX"),
        ("$SPX", "$SPX"),
        (" ndx ", "$NDX"),
        (" $ndx ", "$NDX"),
        ("xSp", "$XSP"),
        (" $XSP ", "$XSP"),
        ("AAPL", "AAPL"),
    ],
)
async def test_gateway_provider_canonicalizes_chain_symbol_at_client_boundary(
    supplied_symbol: str,
    expected_symbol: str,
) -> None:
    expiration = dt.date(2026, 8, 24)
    gateway = AsyncMock()
    gateway.get_option_chain.side_effect = RuntimeError("gateway unavailable")
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with pytest.raises(RuntimeError, match="gateway unavailable"):
        await provider.get_option_chain(supplied_symbol, expiration)

    gateway.get_option_chain.assert_awaited_once_with(expected_symbol, expiration)


@pytest.mark.asyncio
async def test_gateway_provider_does_not_retry_deterministic_response_error() -> None:
    expiration = dt.date(2026, 8, 24)
    gateway = AsyncMock()
    gateway.get_option_chain.side_effect = GatewayResponseError("bad request")
    provider = GatewayAuthoritativeMarketDataProvider(gateway, max_attempts=2)

    with pytest.raises(GatewayResponseError, match="bad request"):
        await provider.get_option_chain("SPX", expiration)

    gateway.get_option_chain.assert_awaited_once_with("$SPX", expiration)


@pytest.mark.asyncio
async def test_gateway_provider_honors_retry_after_for_next_chain_poll() -> None:
    expiration = dt.date(2026, 8, 24)
    now = [100.0]
    payload = OptionChainResponseV1.model_validate({
        "option_chain": {
            "symbol": "$XSP",
            "expiration": expiration,
            "underlying_price": 632.5,
            "call_contract_count": 1,
            "put_contract_count": 1,
            "strike_count": 1,
            "contracts": [
                vars(_contract("CALL", "XSP CALL", 632.0)),
                vars(_contract("PUT", "XSP PUT", 632.0)),
            ],
            "gateway_received_at": dt.datetime(2026, 8, 24, 15, tzinfo=dt.UTC),
            "source": "schwab",
            "stale": False,
            "age_seconds": 0.2,
        },
    }).model_dump(mode="json")
    responses = iter([
        httpx.Response(
            503, headers={"Retry-After": "1"}, json={"error": {"code": "upstream_rate_limited"}},
        ),
        httpx.Response(200, json=payload),
    ])
    requests = []
    metric = "butterfly_gateway_cooldown_retries_suppressed_total"
    suppressed_before = REGISTRY.get_sample_value(metric)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return next(responses)

    async with httpx.AsyncClient(
        base_url="http://synthetic", transport=httpx.MockTransport(respond),
    ) as http:
        sdk = GatewayMarketDataClient("http://synthetic", "synthetic", client=http)
        provider = GatewayAuthoritativeMarketDataProvider(
            sdk,
            monotonic_clock=lambda: now[0],
        )

        with patch("butterfly_guy.data.providers.asyncio.sleep", new=AsyncMock()) as sleep:
            with pytest.raises(GatewayRateLimitError) as failure:
                await provider.get_option_chain("XSP", expiration)
            assert failure.value.retry_after_seconds == 1
            assert requests == ["/v1/option-chain"]
            sleep.assert_not_awaited()
            assert REGISTRY.get_sample_value(metric) == suppressed_before + 1
            assert readiness_snapshot() == (False, "gateway_market_data_unavailable")

            with pytest.raises(GatewayRateLimitError) as suppressed:
                await provider.get_option_chain_observed("XSP", expiration)
            assert suppressed.value.retry_after_seconds == 1
            assert requests == ["/v1/option-chain"]
            assert REGISTRY.get_sample_value(metric) == suppressed_before + 2
            sleep.assert_not_awaited()

            now[0] += 1.0
            chain, observation = await provider.get_option_chain_observed("XSP", expiration)

    assert requests == ["/v1/option-chain"] * 2
    assert chain["underlyingPrice"] == 632.5
    assert observation.age_seconds == 0.2 and observation.stale is False
    # The chain alone cannot clear a failed required-surface readiness check.
    assert readiness_snapshot() == (False, "gateway_market_data_unavailable")


@pytest.mark.asyncio
async def test_gateway_option_chain_cooldown_does_not_suppress_spot_read() -> None:
    expiration = dt.date(2026, 8, 24)
    gateway = AsyncMock()
    gateway.get_option_chain.side_effect = GatewayRateLimitError(1)
    gateway.get_spot.return_value = SimpleNamespace(
        spot=_observation(symbol="$SPX", price=6300.0)
    )
    provider = GatewayAuthoritativeMarketDataProvider(
        gateway,
        monotonic_clock=lambda: 100.0,
    )

    with pytest.raises(GatewayRateLimitError):
        await provider.get_option_chain("SPX", expiration)

    assert await provider.get_spot_price("$SPX") == 6300.0
    gateway.get_spot.assert_awaited_once_with("$SPX")


@pytest.mark.asyncio
async def test_gateway_rate_limit_without_retry_budget_does_not_count_suppression() -> None:
    gateway = AsyncMock()
    gateway.get_option_chain.side_effect = GatewayRateLimitError(1)
    provider = GatewayAuthoritativeMarketDataProvider(gateway, max_attempts=1)
    metric = "butterfly_gateway_cooldown_retries_suppressed_total"
    before = REGISTRY.get_sample_value(metric)
    with patch("butterfly_guy.data.providers.asyncio.sleep", new=AsyncMock()) as sleep:
        with pytest.raises(GatewayRateLimitError):
            await provider.get_option_chain("XSP", dt.date(2026, 8, 24))
    gateway.get_option_chain.assert_awaited_once()
    sleep.assert_not_awaited()
    assert REGISTRY.get_sample_value(metric) == before
    assert readiness_snapshot() == (False, "gateway_market_data_unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_type", [GatewayTimeoutError, GatewayConnectionTimeoutError])
async def test_gateway_provider_retries_one_transient_timeout(timeout_type) -> None:
    gateway = AsyncMock()
    gateway.get_spot.side_effect = [
        timeout_type("upstream timed out"),
        SimpleNamespace(spot=_observation(symbol="$SPX", price=6300.0)),
    ]
    provider = GatewayAuthoritativeMarketDataProvider(
        gateway,
        max_attempts=2,
        retry_backoff_seconds=0.25,
    )

    with patch("butterfly_guy.data.providers.asyncio.sleep", new=AsyncMock()) as sleep:
        assert await provider.get_spot_price("$SPX") == 6300.0

    assert gateway.get_spot.await_count == 2
    sleep.assert_awaited_once_with(0.25)


@pytest.mark.asyncio
async def test_gateway_provider_does_not_retry_authentication_failure() -> None:
    gateway = AsyncMock()
    gateway.get_spot.side_effect = GatewayAuthenticationError("bad key")
    provider = GatewayAuthoritativeMarketDataProvider(gateway, max_attempts=2)

    with pytest.raises(GatewayAuthenticationError, match="bad key"):
        await provider.get_spot_price("$SPX")

    gateway.get_spot.assert_awaited_once_with("$SPX")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_attempts": 0}, "max_attempts"),
        ({"retry_backoff_seconds": -0.1}, "retry_backoff_seconds"),
    ],
)
def test_gateway_provider_rejects_invalid_retry_settings(kwargs, message) -> None:
    with pytest.raises(ValueError, match=message):
        GatewayAuthoritativeMarketDataProvider(AsyncMock(), **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("mark", None, "missing bid, ask, or mark"),
        ("bid", 2.0, "invalid market"),
        ("total_volume", -1, "nonnegative integer"),
        ("open_interest", 1.5, "nonnegative integer"),
    ],
)
async def test_gateway_provider_rejects_invalid_option_contracts(
    field, value, message
) -> None:
    expiration = dt.date(2026, 8, 24)
    call = _contract("CALL", "XSP CALL", 632.0)
    setattr(call, field, value)
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(call, _contract("PUT", "XSP PUT", 632.0)),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with pytest.raises(GatewayMarketDataError, match=message):
        await provider.get_option_chain("XSP", expiration)


@pytest.mark.asyncio
async def test_gateway_provider_rejects_negative_time_value_from_gateway_contract() -> None:
    """Pin the 2026-08-25 PAPER cutover failure at the consumer boundary."""
    expiration = dt.date(2026, 8, 24)
    call = _contract("CALL", "XSP CALL", 632.0)
    call.time_value = -14.6
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(call, _contract("PUT", "XSP PUT", 632.0)),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with pytest.raises(
        GatewayMarketDataError,
        match="gateway option contract time_value must be nonnegative",
    ):
        await provider.get_option_chain("XSP", expiration)


@pytest.mark.asyncio
async def test_gateway_provider_defaults_normalized_null_time_value_to_zero() -> None:
    expiration = dt.date(2026, 8, 24)
    call = _contract("CALL", "SPXW  260824C06320000", 6320.0)
    call.time_value = None
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="SPX",
            expiration=expiration,
            underlying_price=6320.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(call, _contract("PUT", "SPXW  260824P06320000", 6320.0)),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    chain = await provider.get_option_chain("SPX", expiration)

    normalized = chain["callExpDateMap"]["2026-08-24:0"]["6320"][0]
    assert normalized["timeValue"] == 0.0
    assert (normalized["bid"], normalized["ask"], normalized["mark"]) == (1.0, 1.2, 1.1)


@pytest.mark.asyncio
async def test_gateway_provider_retains_audibly_normalized_crossed_ndx_contract() -> None:
    expiration = dt.date(2026, 8, 24)
    call = _contract("CALL", "NDX 260824C06450000", 6450.0)
    call.bid = 126.0
    call.ask = 126.2
    call.mark = 126.1
    call.data_quality_flags = ("crossed_market_normalized",)
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="NDX",
            expiration=expiration,
            underlying_price=6450.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(call, _contract("PUT", "NDX 260824P06450000", 6450.0)),
            data_quality_flags=("crossed_markets_normalized",),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    chain = await provider.get_option_chain("NDX", expiration)

    normalized = chain["callExpDateMap"]["2026-08-24:0"]["6450"][0]
    assert (normalized["bid"], normalized["ask"], normalized["mark"]) == (
        126.0,
        126.2,
        126.1,
    )


@pytest.mark.asyncio
async def test_gateway_provider_omits_stale_contracts_after_integrity_validation() -> None:
    expiration = dt.date(2026, 8, 24)
    stale_call = _contract("CALL", "XSP STALE CALL", 632.0)
    stale_call.stale = True
    stale_call.data_quality_flags = ("stale",)
    stale_call.age_seconds = 60.0
    unknown_call = _contract("CALL", "XSP UNKNOWN CALL", 634.0)
    unknown_call.age_seconds = None
    unknown_call.data_quality_flags = ("missing_event_timestamp",)
    contracts = (
        stale_call,
        unknown_call,
        _contract("CALL", "XSP FRESH CALL", 633.0),
        _contract("PUT", "XSP PUT 632", 632.0),
        _contract("PUT", "XSP PUT 633", 633.0),
    )
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=3,
            put_contract_count=2,
            strike_count=3,
            contracts=contracts,
            data_quality_flags=(
                "stale_contracts_present",
                "missing_contract_event_timestamp",
            ),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    chain = await provider.get_option_chain("XSP", expiration)

    call_symbols = [
        option["symbol"]
        for strike_options in chain["callExpDateMap"]["2026-08-24:0"].values()
        for option in strike_options
    ]
    assert call_symbols == ["XSP FRESH CALL"]


@pytest.mark.asyncio
async def test_gateway_provider_rejects_chain_without_usable_call_and_put() -> None:
    expiration = dt.date(2026, 8, 24)
    stale_call = _contract("CALL", "XSP STALE CALL", 632.0)
    stale_call.age_seconds = None
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(stale_call, _contract("PUT", "XSP PUT", 632.0)),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with pytest.raises(GatewayMarketDataError, match="calls and puts"):
        await provider.get_option_chain("XSP", expiration)


@pytest.mark.asyncio
async def test_gateway_provider_rejects_aggregate_stale_chain_with_warning_flags() -> None:
    expiration = dt.date(2026, 8, 24)
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(
                _contract("CALL", "XSP CALL", 632.0),
                _contract("PUT", "XSP PUT", 632.0),
            ),
            stale=True,
            data_quality_flags=("stale_contracts_present",),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with pytest.raises(GatewayMarketDataError, match="data is stale"):
        await provider.get_option_chain("XSP", expiration)


def _bar(timestamp: dt.datetime, close: float):
    return SimpleNamespace(
        timestamp=timestamp,
        open=close - 1,
        high=close + 1,
        low=close - 2,
        close=close,
        volume=100,
    )


@pytest.mark.asyncio
async def test_gateway_provider_adapts_history_and_combines_sessions() -> None:
    day = dt.date(2026, 8, 24)
    regular = _observation(
        symbol="$SPX",
        date=day,
        session="regular",
        candles=(_bar(dt.datetime(2026, 8, 24, 13, 30, tzinfo=dt.timezone.utc), 6300),),
    )
    extended = _observation(
        symbol="SPX",
        date=day,
        session="extended",
        candles=(_bar(dt.datetime(2026, 8, 24, 12, 0, tzinfo=dt.timezone.utc), 6290),),
    )
    daily = _observation(
        symbol="SPX",
        bars=(_bar(dt.datetime(2026, 8, 21, 20, 0, tzinfo=dt.timezone.utc), 6280),),
    )
    gateway = AsyncMock()
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=regular),
        SimpleNamespace(session_history=extended),
    )
    gateway.get_history.return_value = SimpleNamespace(history=daily)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    intraday = await provider.get_intraday_bars_for_day("$SPX", day)
    daily_bars = await provider.get_daily_bars("SPX", days_back=10)

    assert [bar["close"] for bar in intraday] == [6290.0, 6300.0]
    assert daily_bars[0]["close"] == 6280.0
    assert gateway.get_session_history.await_args_list[0].kwargs == {
        "session": "regular"
    }
    assert gateway.get_session_history.await_args_list[1].kwargs == {
        "session": "extended"
    }
    gateway.get_history.assert_awaited_once_with(
        "SPX", frequency="daily", days_back=10
    )


@pytest.mark.asyncio
async def test_minute_history_uses_interval_bound_during_market() -> None:
    now = dt.datetime(2026, 8, 24, 14, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4)))
    history = _observation(
        symbol="SPX",
        bars=(_bar(now - dt.timedelta(minutes=1), 6300),),
    )
    gateway = AsyncMock()
    gateway.get_history.return_value = SimpleNamespace(history=history)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        bars = await provider.get_intraday_bars("SPX")

    assert bars[0]["close"] == 6300.0

    history.age_seconds = 181.0
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="too old"
    ):
        await provider.get_intraday_bars("SPX")


@pytest.mark.asyncio
async def test_minute_history_accepts_complete_same_day_close_after_hours() -> None:
    now = dt.datetime(2026, 8, 24, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4)))
    close = dt.datetime(2026, 8, 24, 16, 0, tzinfo=now.tzinfo)
    history = _observation(
        symbol="SPX",
        bars=(_bar(close, 6300),),
    )
    history.stale = True
    history.age_seconds = 2 * 60 * 60
    history.data_quality_flags = ("stale",)
    gateway = AsyncMock()
    gateway.get_history.return_value = SimpleNamespace(history=history)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        bars = await provider.get_intraday_bars("SPX")

    assert bars[-1]["close"] == 6300.0


@pytest.mark.asyncio
async def test_gateway_readiness_requires_all_live_surfaces_since_last_failure() -> None:
    expiration = dt.date(2026, 8, 24)
    now = dt.datetime(2026, 8, 24, 14, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4)))
    gateway = AsyncMock()
    gateway.get_spot.return_value = SimpleNamespace(
        spot=_observation(symbol="XSP", price=632.5)
    )
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(
                _contract("CALL", "XSP CALL", 632.0),
                _contract("PUT", "XSP PUT", 632.0),
            ),
        )
    )
    gateway.get_history.return_value = SimpleNamespace(
        history=_observation(
            symbol="XSP",
            bars=(_bar(now - dt.timedelta(minutes=1), 632.5),),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    assert readiness_snapshot() == (False, "gateway_market_data_warming")
    await provider.get_spot_price("XSP")
    await provider.get_option_chain("XSP", expiration)
    assert readiness_snapshot() == (False, "gateway_market_data_warming")
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        await provider.get_intraday_bars("XSP")
    assert readiness_snapshot() == (True, None)

    gateway.get_spot.side_effect = RuntimeError("gateway unavailable")
    with pytest.raises(RuntimeError, match="gateway unavailable"):
        await provider.get_spot_price("XSP")
    assert readiness_snapshot() == (False, "gateway_market_data_unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("gateway unavailable"), GatewayRateLimitError(1)])
async def test_gateway_readiness_warmup_revalidates_all_surfaces_after_failure(failure) -> None:
    expiration = dt.date(2026, 8, 24)
    now = dt.datetime(2026, 8, 24, 14, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4)))
    monotonic = [100.0]
    gateway = AsyncMock()
    gateway.get_spot.return_value = SimpleNamespace(
        spot=_observation(symbol="XSP", price=632.5)
    )
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=1,
            put_contract_count=1,
            strike_count=1,
            contracts=(
                _contract("CALL", "XSP CALL", 632.0),
                _contract("PUT", "XSP PUT", 632.0),
            ),
        )
    )
    gateway.get_history.return_value = SimpleNamespace(
        history=_observation(
            symbol="XSP",
            bars=(_bar(now - dt.timedelta(minutes=1), 632.5),),
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(
        gateway,
        monotonic_clock=lambda: monotonic[0],
    )

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        await provider.warm_readiness(
            spot_symbol="$XSP",
            chain_symbol="$XSP",
            expiration=expiration,
        )
    assert readiness_snapshot() == (True, None)

    # A no-op warmup does not add traffic once every surface is ready.
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        await provider.warm_readiness(
            spot_symbol="$XSP",
            chain_symbol="$XSP",
            expiration=expiration,
        )
    assert gateway.get_spot.await_count == 1
    assert gateway.get_option_chain.await_count == 1
    assert gateway.get_history.await_count == 1

    gateway.get_option_chain.side_effect = failure
    with pytest.raises(type(failure)):
        await provider.get_option_chain("$XSP", expiration)
    assert readiness_snapshot() == (False, "gateway_market_data_unavailable")

    monotonic[0] += 1.0
    gateway.get_option_chain.side_effect = None
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        await provider.warm_readiness(
            spot_symbol="$XSP",
            chain_symbol="$XSP",
            expiration=expiration,
        )
    assert readiness_snapshot() == (True, None)
    assert gateway.get_spot.await_count == 2
    assert gateway.get_option_chain.await_count == 3
    assert gateway.get_history.await_count == 2

    provider.pause_readiness_tracking()
    assert readiness_snapshot() == (False, "gateway_market_closed")

    # Even successful incidental reads during closure cannot make the bot ready.
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        await provider.warm_readiness(
            spot_symbol="$XSP", chain_symbol="$XSP", expiration=expiration,
        )
    assert readiness_snapshot() == (False, "gateway_market_closed")

    set_readiness("broker_state_unknown")
    provider.begin_readiness_tracking()
    assert readiness_snapshot() == (False, "broker_state_unknown,gateway_market_data_warming")
    gateway.get_spot.return_value.spot.stale = True
    with pytest.raises(GatewayMarketDataError, match="spot data is stale"):
        await provider.warm_readiness(
            spot_symbol="$XSP", chain_symbol="$XSP", expiration=expiration,
        )
    assert readiness_snapshot() == (False, "broker_state_unknown,gateway_market_data_unavailable")

    gateway.get_spot.return_value.spot.stale = False
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        await provider.warm_readiness(
            spot_symbol="$XSP", chain_symbol="$XSP", expiration=expiration,
        )
    assert readiness_snapshot() == (False, "broker_state_unknown")
    assert gateway.get_spot.await_count == 5
    assert gateway.get_option_chain.await_count == 5
    assert gateway.get_history.await_count == 4


@pytest.mark.asyncio
async def test_empty_extended_session_is_allowed_but_other_flags_remain_fatal() -> None:
    day = dt.date(2026, 8, 24)
    now = dt.datetime(2026, 8, 25, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4)))
    regular = _observation(
        symbol="SPX",
        date=day,
        session="regular",
        candles=(_bar(dt.datetime(2026, 8, 24, 20, 0, tzinfo=dt.timezone.utc), 6300),),
    )
    extended = _observation(
        symbol="SPX",
        date=day,
        session="extended",
        candles=(),
    )
    extended.stale = True
    extended.age_seconds = None
    extended.data_quality_flags = ("no_bars_returned", "stale")
    gateway = AsyncMock()
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=regular),
        SimpleNamespace(session_history=extended),
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        bars = await provider.get_intraday_bars_for_day("SPX", day)

    assert [bar["close"] for bar in bars] == [6300.0]

    extended.data_quality_flags = (
        "no_bars_returned",
        "malformed_bars_dropped",
        "stale",
    )
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=regular),
        SimpleNamespace(session_history=extended),
    )
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="invalid empty-session flags"
    ):
        await provider.get_intraday_bars_for_day("SPX", day)


@pytest.mark.asyncio
async def test_same_day_stale_empty_extended_session_is_allowed_only_for_extended() -> None:
    day = dt.date(2026, 8, 24)
    now = dt.datetime(2026, 8, 24, 14, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4)))
    regular = _observation(
        symbol="SPX",
        date=day,
        session="regular",
        candles=(_bar(now - dt.timedelta(minutes=1), 6300),),
    )
    empty_extended = _observation(
        symbol="SPX",
        date=day,
        session="extended",
        candles=(),
        stale=True,
        age_seconds=None,
        data_quality_flags=("no_bars_returned", "stale"),
    )
    gateway = AsyncMock()
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=regular),
        SimpleNamespace(session_history=empty_extended),
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        bars = await provider.get_intraday_bars_for_day("SPX", day)

    assert [bar["close"] for bar in bars] == [6300.0]

    empty_regular = _observation(
        symbol="SPX",
        date=day,
        session="regular",
        candles=(),
        stale=True,
        age_seconds=None,
        data_quality_flags=("no_bars_returned", "stale"),
    )
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=empty_regular),
        SimpleNamespace(session_history=empty_extended),
    )
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="data is stale"
    ):
        await provider.get_intraday_bars_for_day("SPX", day)


@pytest.mark.asyncio
async def test_session_history_allows_early_close_flag_for_early_close_date() -> None:
    day = dt.date(2026, 12, 24)
    now = dt.datetime(2026, 12, 25, 10, 0, tzinfo=EASTERN)
    bar_time = dt.datetime(2026, 12, 24, 12, 59, tzinfo=EASTERN)
    history = _observation(
        symbol="$XSP",
        date=day,
        session="regular",
        candles=(_bar(bar_time, 742.5),),
        data_quality_flags=("early_close",),
    )
    gateway = AsyncMock()
    gateway.get_session_history.return_value = SimpleNamespace(session_history=history)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        bars = await provider.get_intraday_bars_for_day(
            "$XSP", day, include_extended_hours=False
        )

    assert bars == [{
        "datetime": int(bar_time.timestamp() * 1000),
        "open": 741.5,
        "high": 743.5,
        "low": 740.5,
        "close": 742.5,
        "volume": 100.0,
    }]
    gateway.get_session_history.assert_awaited_once_with(
        "$XSP", day, session="regular"
    )


@pytest.mark.asyncio
async def test_session_history_rejects_early_close_flag_on_normal_session() -> None:
    day = dt.date(2026, 8, 24)
    now = dt.datetime(2026, 8, 25, 10, 0, tzinfo=EASTERN)
    history = _observation(
        symbol="$XSP",
        date=day,
        session="regular",
        candles=(_bar(dt.datetime(2026, 8, 24, 15, 59, tzinfo=EASTERN), 742.5),),
        data_quality_flags=("early_close",),
    )
    gateway = AsyncMock()
    gateway.get_session_history.return_value = SimpleNamespace(session_history=history)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="failed quality checks: early_close"
    ):
        await provider.get_intraday_bars_for_day(
            "$XSP", day, include_extended_hours=False
        )


@pytest.mark.asyncio
async def test_session_history_early_close_does_not_allow_stale_when_freshness_required() -> None:
    day = dt.date(2026, 12, 24)
    now = dt.datetime(2026, 12, 24, 12, 0, tzinfo=EASTERN)
    history = _observation(
        symbol="$XSP",
        date=day,
        session="regular",
        candles=(_bar(dt.datetime(2026, 12, 24, 11, 59, tzinfo=EASTERN), 742.5),),
        stale=True,
        age_seconds=600.0,
        data_quality_flags=("early_close", "stale"),
    )
    gateway = AsyncMock()
    gateway.get_session_history.return_value = SimpleNamespace(session_history=history)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="data is stale"
    ):
        await provider.get_intraday_bars_for_day(
            "$XSP", day, include_extended_hours=False
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag", ["malformed_bars_dropped", "no_bars_returned", "unexpected_flag"]
)
async def test_session_history_early_close_does_not_mask_fatal_flags(flag: str) -> None:
    day = dt.date(2026, 12, 24)
    now = dt.datetime(2026, 12, 25, 10, 0, tzinfo=EASTERN)
    history = _observation(
        symbol="$XSP",
        date=day,
        session="regular",
        candles=(_bar(dt.datetime(2026, 12, 24, 12, 59, tzinfo=EASTERN), 742.5),),
        data_quality_flags=("early_close", flag),
    )
    gateway = AsyncMock()
    gateway.get_session_history.return_value = SimpleNamespace(session_history=history)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match=flag
    ):
        await provider.get_intraday_bars_for_day(
            "$XSP", day, include_extended_hours=False
        )


@pytest.mark.asyncio
async def test_early_close_empty_regular_session_is_still_invalid() -> None:
    day = dt.date(2026, 12, 24)
    now = dt.datetime(2026, 12, 25, 10, 0, tzinfo=EASTERN)
    history = _observation(
        symbol="$XSP",
        date=day,
        session="regular",
        candles=(),
        stale=True,
        age_seconds=None,
        data_quality_flags=("early_close", "no_bars_returned", "stale"),
    )
    gateway = AsyncMock()
    gateway.get_session_history.return_value = SimpleNamespace(session_history=history)
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="failed quality checks: no_bars_returned"
    ):
        await provider.get_intraday_bars_for_day(
            "$XSP", day, include_extended_hours=False
        )


@pytest.mark.asyncio
async def test_early_close_empty_extended_session_is_allowed() -> None:
    day = dt.date(2026, 12, 24)
    now = dt.datetime(2026, 12, 25, 10, 0, tzinfo=EASTERN)
    regular = _observation(
        symbol="$XSP",
        date=day,
        session="regular",
        candles=(_bar(dt.datetime(2026, 12, 24, 12, 59, tzinfo=EASTERN), 742.5),),
        data_quality_flags=("early_close",),
    )
    extended = _observation(
        symbol="$XSP",
        date=day,
        session="extended",
        candles=(),
        stale=True,
        age_seconds=None,
        data_quality_flags=("early_close", "no_bars_returned", "stale"),
    )
    gateway = AsyncMock()
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=regular),
        SimpleNamespace(session_history=extended),
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now):
        bars = await provider.get_intraday_bars_for_day("$XSP", day)

    assert [bar["close"] for bar in bars] == [742.5]

    extended.data_quality_flags = (
        "early_close",
        "no_bars_returned",
        "malformed_bars_dropped",
        "stale",
    )
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=regular),
        SimpleNamespace(session_history=extended),
    )
    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="invalid empty-session flags"
    ):
        await provider.get_intraday_bars_for_day("$XSP", day)


@pytest.mark.asyncio
async def test_early_close_session_history_still_rejects_conflicting_candles() -> None:
    day = dt.date(2026, 12, 24)
    now = dt.datetime(2026, 12, 25, 10, 0, tzinfo=EASTERN)
    timestamp = dt.datetime(2026, 12, 24, 12, 59, tzinfo=EASTERN)
    regular = _observation(
        symbol="$XSP",
        date=day,
        session="regular",
        candles=(_bar(timestamp, 742.5),),
        data_quality_flags=("early_close",),
    )
    extended = _observation(
        symbol="$XSP",
        date=day,
        session="extended",
        candles=(_bar(timestamp, 742.6),),
        data_quality_flags=("early_close",),
    )
    gateway = AsyncMock()
    gateway.get_session_history.side_effect = (
        SimpleNamespace(session_history=regular),
        SimpleNamespace(session_history=extended),
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    with patch("butterfly_guy.data.providers._now_eastern", return_value=now), pytest.raises(
        GatewayMarketDataError, match="conflicting candles"
    ):
        await provider.get_intraday_bars_for_day("$XSP", day)


@pytest.mark.asyncio
async def test_observed_chain_returns_timing_and_leaves_the_strategy_chain_unchanged() -> None:
    expiration = dt.date(2026, 8, 24)
    event = dt.datetime(2026, 8, 24, 14, 0, 1, tzinfo=dt.UTC)
    received = dt.datetime(2026, 8, 24, 14, 0, 3, tzinfo=dt.UTC)
    stale_call = _contract("CALL", "XSP STALE CALL", 632.0)
    stale_call.stale = True
    stale_call.data_quality_flags = ("stale",)
    stale_call.age_seconds = 60.0
    fresh_call = _contract("CALL", "XSP FRESH CALL", 633.0)
    fresh_call.event_timestamp = event
    put = _contract("PUT", "XSP PUT 633", 633.0)
    gateway = AsyncMock()
    gateway.get_option_chain.return_value = SimpleNamespace(
        option_chain=_observation(
            symbol="XSP",
            expiration=expiration,
            underlying_price=632.5,
            call_contract_count=2,
            put_contract_count=1,
            strike_count=2,
            contracts=(stale_call, fresh_call, put),
            data_quality_flags=("stale_contracts_present",),
            event_timestamp=event,
            gateway_received_at=received,
            source="schwab_rest",
        )
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    plain = await provider.get_option_chain("XSP", expiration)
    chain, observed = await provider.get_option_chain_observed("XSP", expiration)

    assert chain == plain
    calls = chain["callExpDateMap"]["2026-08-24:0"]
    assert [o["symbol"] for options in calls.values() for o in options] == ["XSP FRESH CALL"]
    assert observed.source == "schwab_rest"
    assert (observed.event_timestamp, observed.gateway_received_at) == (event, received)
    assert observed.age_seconds == 0.2 and observed.stale is False
    assert observed.data_quality_flags == ("stale_contracts_present",)
    assert (observed.contracts_delivered, observed.contracts_kept) == (3, 2)
    assert observed.contracts["XSP FRESH CALL"].event_timestamp == event
    assert observed.contracts["XSP PUT 633"].age_seconds == 0.2
    assert "XSP STALE CALL" not in observed.contracts
    (omitted,) = observed.omitted
    assert (omitted.symbol, omitted.stale, omitted.age_seconds, omitted.flags) == (
        "XSP STALE CALL", True, 60.0, ("stale",))


@pytest.mark.asyncio
async def test_observed_spot_returns_timing_and_price_is_unchanged() -> None:
    event = dt.datetime(2026, 8, 24, 14, 0, 1, tzinfo=dt.UTC)
    gateway = AsyncMock()
    gateway.get_spot.return_value = SimpleNamespace(
        spot=_observation(symbol="$SPX", price=6400.25, event_timestamp=event,
                          source="schwab_stream")
    )
    provider = GatewayAuthoritativeMarketDataProvider(gateway)

    observed = await provider.get_spot_observed("$SPX")

    assert await provider.get_spot_price("$SPX") == observed.price == 6400.25
    assert (observed.event_timestamp, observed.age_seconds, observed.source) == (
        event, 0.2, "schwab_stream")


@pytest.mark.asyncio
async def test_direct_provider_observations_are_empty() -> None:
    client = AsyncMock()
    client.get_spot_price.return_value = 6400.0
    client.get_option_chain.return_value = {"symbol": "$SPX"}
    provider = DirectSchwabMarketDataProvider(client)

    spot = await provider.get_spot_observed("$SPX")
    chain, observed = await provider.get_option_chain_observed("$SPX", dt.date(2026, 8, 24))

    assert (spot.price, spot.source, spot.event_timestamp) == (6400.0, "schwab_direct", None)
    assert chain == {"symbol": "$SPX"}
    assert observed.source == "schwab_direct" and observed.contracts == {}
    assert observed.contracts_delivered is None and observed.omitted == ()


@pytest.mark.asyncio
async def test_direct_provider_extracts_quote_time_in_long_metadata() -> None:
    expiration = dt.date(2026, 12, 18)
    ts_early_ms = 1766070001500
    ts_late_ms = 1766070002500
    chain_payload = {
        "symbol": "$SPX",
        "callExpDateMap": {
            f"{expiration}:0": {
                "7300.0": [
                    {"symbol": "C7300", "quoteTimeInLong": ts_early_ms},
                    {"symbol": "C7300_BAD_ZERO", "quoteTimeInLong": 0},
                    {"symbol": "C7300_BAD_BOOL", "quoteTimeInLong": True},
                    {"symbol": "C7300_MISSING"},
                ]
            },
            "2026-12-21:3": {
                "7300.0": [{"symbol": "OTHER_EXP", "quoteTimeInLong": ts_late_ms + 5000}]
            },
        },
        "putExpDateMap": {
            f"{expiration}:0": {
                "7200.0": [{"symbol": "P7200", "quoteTimeInLong": ts_late_ms}]
            }
        },
    }
    client = AsyncMock()
    client.get_option_chain.return_value = chain_payload
    provider = DirectSchwabMarketDataProvider(client)

    plain = await provider.get_option_chain("$SPX", expiration)
    chain, observed = await provider.get_option_chain_observed("$SPX", expiration)

    assert chain == plain == chain_payload
    assert observed.source == "schwab_direct"
    assert observed.contracts_delivered == 5
    assert observed.contracts_kept == 5
    assert observed.omitted == ()
    assert set(observed.contracts) == {"C7300", "P7200"}
    assert observed.contracts["C7300"].event_timestamp == dt.datetime.fromtimestamp(
        ts_early_ms / 1000.0, tz=dt.UTC
    )
    assert observed.contracts["P7200"].event_timestamp == dt.datetime.fromtimestamp(
        ts_late_ms / 1000.0, tz=dt.UTC
    )
    assert observed.event_timestamp == observed.contracts["P7200"].event_timestamp
    assert observed.age_seconds == observed.contracts["P7200"].age_seconds
