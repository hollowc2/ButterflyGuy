import datetime as dt

import httpx
import pytest
from schwab_gateway_sdk.client import GatewayMarketDataClient
from schwab_gateway_sdk.models import QuoteV1

from butterfly_guy.core.config import AppConfig, StrategySettings, VixWidthBucket
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.reports import spx_snapshot

NOW = dt.datetime(2026, 11, 20, 10, tzinfo=EASTERN)
OPEN = NOW.replace(hour=9, minute=30)
PRIOR = NOW - dt.timedelta(days=1)
CONFIG = AppConfig(
    strategy=StrategySettings(
        vix_width_buckets=[
            VixWidthBucket(vix_max=17.0, widths=[20, 25, 30]),
            VixWidthBucket(vix_max=24.5, widths=[20, 30, 40]),
            VixWidthBucket(vix_max=32.0, widths=[40, 45, 50]),
            VixWidthBucket(vix_max=9999.0, widths=[50, 55, 65]),
        ]
    )
)


def _bar(stamp, close, *, open_=None, low=None):
    return {
        "timestamp": stamp.isoformat(),
        "open": close if open_ is None else open_,
        "high": max(close, open_ or close) + 1,
        "low": close - 1 if low is None else low,
        "close": close,
        "volume": 100,
    }


def _contract(strike, side, mid, *, root="SPXW", age=0):
    return {
        "symbol": f"{root}   261120{side[0]}{strike:05d}000",
        "option_type": side,
        "expiration": NOW.date().isoformat(),
        "strike": strike,
        "bid": mid - 0.1,
        "ask": mid + 0.1,
        "mark": mid,
        "event_timestamp": (NOW - dt.timedelta(seconds=age)).isoformat(),
        "stale": False,
    }


def _gateway(calls: list[str]) -> httpx.MockTransport:
    stamp = NOW.isoformat()

    def handler(request):
        path, query = request.url.path, request.url.params
        calls.append(path)
        symbol = query.get("symbol")
        if path == "/v1/history":
            assert query["frequency"] == "daily"
            close = {"$SPX": 6000, "$VIX": 16, "$VIX3M": 20}.get(symbol)
            bars = [_bar(PRIOR, close), _bar(NOW, 300)] if close else []
            return httpx.Response(200, json={"history": {
                "symbol": symbol, "frequency": "daily", "bars": bars,
                "gateway_received_at": stamp, "source": "fixture", "stale": False,
            }})
        if path == "/v1/session-history":
            assert query["date"] == NOW.date().isoformat()
            bars = [
                _bar(OPEN + dt.timedelta(minutes=minute), 6005 if symbol == "$SPX" else 600)
                for minute in range(30)
            ]
            if symbol == "$SPX":
                bars[0] = _bar(OPEN, 6005, open_=6010, low=5999)
            return httpx.Response(200, json={"session_history": {
                "symbol": symbol, "date": query["date"], "session": "regular", "candles": bars,
                "gateway_received_at": stamp, "source": "fixture", "stale": False,
            }})
        if path == "/v1/quotes":
            assert query["allow_partial"] == "true"
            prices = {
                "$SPX": 6005, "$VIX": 17, "SPY": 600, "$VIX1D": 19,
                "$ADVSP": 311, "$DECLSP": 156, "$UNCHSP": 0,
            }
            quotes = [
                {
                    "symbol": key, "event_timestamp": stamp, "gateway_received_at": stamp,
                    "source": "fixture", "session": "regular", "stale": False,
                    "last": price, "close": price - 1,
                }
                for key, price in prices.items()
                if key in query["symbols"].split(",")
            ]
            return httpx.Response(200, json={"quotes": quotes, "missing_symbols": []})
        assert path == "/v1/option-chain"
        assert symbol == "$SPX"
        contracts = [
            _contract(6005, "CALL", 19),
            _contract(6005, "PUT", 20),
            _contract(6005, "PUT", 99, root="SPX"),  # AM settlement must be excluded.
            _contract(6000, "CALL", 10),
            _contract(6020, "CALL", 5),
            _contract(6040, "CALL", 1),
            _contract(6035, "CALL", 4, age=61),
        ]
        return httpx.Response(200, json={"option_chain": {
            "symbol": symbol, "expiration": NOW.date().isoformat(),
            "call_contract_count": 5, "put_contract_count": 2, "strike_count": 5,
            "contracts": contracts, "event_timestamp": stamp,
            "gateway_received_at": stamp, "source": "fixture", "stale": False,
        }})

    return httpx.MockTransport(handler)


async def test_snapshot_follows_open_and_volatility_rules_through_pinned_sdk(monkeypatch):
    monkeypatch.setattr(spx_snapshot, "now_eastern", lambda: NOW)
    calls: list[str] = []
    async with httpx.AsyncClient(
        base_url="https://gateway.invalid", transport=_gateway(calls)
    ) as http:
        client = GatewayMarketDataClient("https://gateway.invalid", "fake-key", client=http)
        snapshot = await spx_snapshot.collect_spx_snapshot(client, NOW, CONFIG)

    assert calls.count("/v1/history") == 4
    assert calls.count("/v1/session-history") == 2
    assert calls.count("/v1/quotes") == 1
    assert snapshot.previous_close == 6000
    assert snapshot.cash_open == 6010
    assert snapshot.opening_gap_points == 10
    assert snapshot.gap_direction == "CALL"
    assert snapshot.gap_status == "Back inside the gap"
    assert snapshot.gap_filled is True
    assert snapshot.vix_bucket == "Goldilocks 1"
    assert [item.width for item in snapshot.width_context] == [20, 30, 40]
    first = snapshot.width_context[0]
    assert first.target == 6020
    assert first.sample is not None
    assert first.sample.midpoint == pytest.approx(1.0)
    assert first.sample.ask_premium_pct == pytest.approx(40.0)
    assert snapshot.prior_vix1d_vix == 1.125
    assert snapshot.prior_vix1d_source == "gateway previous close"
    assert snapshot.prior_vix_vix3m == 0.8
    assert snapshot.straddle is not None and snapshot.straddle.midpoint == 39
    assert snapshot.breadth == spx_snapshot.MarketBreadth(311, 156, 0)
    report = spx_snapshot.format_spx_snapshot(snapshot)
    assert "**S&P 500 breadth** · 311 up / 156 down / 0 flat" in report
    assert "**20-wide** · target 6,020 · 6,020 quoted center" in report


def test_missing_spot_does_not_hide_the_vix_width_bucket():
    vix = spx_snapshot.TapeQuote(24.5, NOW.isoformat())
    bucket, move, widths = spx_snapshot._vix_context(vix, None, None, {}, CONFIG)
    assert bucket == "Goldilocks 2"
    assert move is None
    assert [(item.width, item.target) for item in widths] == [(40, None), (45, None), (50, None)]


def test_stale_breadth_counts_are_unavailable():
    quote = QuoteV1(
        symbol="$ADVSP", session="regular", event_timestamp=NOW, gateway_received_at=NOW,
        source="fixture", stale=True, last=311, close=0,
    )
    declines = quote.model_copy(update={"symbol": "$DECLSP", "stale": False, "last": 156})
    assert spx_snapshot._breadth({"$ADVSP": quote, "$DECLSP": declines}, NOW) is None


def test_prior_session_vix1d_fallback_uses_closing_print_and_rejects_an_intraday_print():
    stamp = PRIOR.replace(hour=16, minute=15)
    quote = QuoteV1(
        symbol="$VIX1D", session="regular", event_timestamp=stamp, gateway_received_at=NOW,
        source="fixture", stale=True, last=18, close=16,
    )
    assert spx_snapshot._vix1d_previous_quote(quote, PRIOR.date(), NOW) == (
        18,
        "prior-session closing print",
    )
    early = quote.model_copy(update={"event_timestamp": stamp.replace(hour=15)})
    assert spx_snapshot._vix1d_previous_quote(early, PRIOR.date(), NOW) == (None, None)
