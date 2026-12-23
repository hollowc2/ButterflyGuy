"""Opt-in XSP paper recovery from fresh targeted quotes, never stale estimates."""

from __future__ import annotations

import asyncio
import datetime as dt
import math

from schwab_gateway_sdk.models import QuoteV1

from butterfly_guy.core.time_utils import now_eastern
from butterfly_guy.data.providers import GatewayAuthoritativeMarketDataProvider
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote, TradeRecord

FLOOR_ASK = 0.01
FLOOR_WING_MAX_EVENT_AGE = 3600.0


def fresh_held_quote(quote: QuoteV1, at: dt.datetime) -> bool:
    """Require a fresh event and receipt with a finite executable quote surface."""
    if quote.event_timestamp is None or quote.age_seconds is None:
        return False
    event_age = (at - quote.event_timestamp).total_seconds()
    received_age = (at - quote.gateway_received_at).total_seconds()
    return (
        not quote.stale and not quote.data_quality_flags
        and 0 <= quote.age_seconds <= 30
        and 0 <= event_age <= 30 and 0 <= received_age <= 30
        and all(value is not None and math.isfinite(value) and value >= 0 for value in
                (quote.bid, quote.ask, quote.mark))
        and quote.bid <= quote.mark <= quote.ask
    )


def stale_penny_wing(quote: QuoteV1, at: dt.datetime, role: str) -> bool:
    """A bounded diagnostic candidate, never an authoritative fresh quote."""
    if role == "center" or quote.event_timestamp is None:
        return False
    event_age = (at - quote.event_timestamp).total_seconds()
    received_age = (at - quote.gateway_received_at).total_seconds()
    return (
        quote.stale and quote.bid == 0 and quote.ask == FLOOR_ASK
        and quote.mark is not None and math.isfinite(quote.mark)
        and quote.bid <= quote.mark <= quote.ask
        and set(quote.data_quality_flags) == {"stale"}
        and quote.age_seconds is not None and 300 < quote.age_seconds <= FLOOR_WING_MAX_EVENT_AGE
        and 300 < event_age <= FLOOR_WING_MAX_EVENT_AGE
        and 0 <= received_age <= 30
    )


class HeldQuoteRecovery:
    """One bounded read per 30 seconds; require all held legs from the same response."""

    def __init__(self, provider: GatewayAuthoritativeMarketDataProvider) -> None:
        self.provider = provider
        self.next_attempt_at = 0.0

    async def recover(
        self, trade: TradeRecord, candidate: ButterflyCandidate,
    ) -> tuple[dict[float, OptionQuote] | None, dict]:
        loop = asyncio.get_running_loop()
        if loop.time() < self.next_attempt_at:
            return None, {}
        self.next_attempt_at = loop.time() + 30.0
        symbols = tuple(
            getattr(trade, f"{name}_symbol") or getattr(candidate, f"{name}_symbol")
            for name in ("lower", "center", "upper")
        )
        evidence = {"trade_id": trade.trade_id, "mode": "fresh_targeted_recovery"}
        if not all(symbols) or len(set(symbols)) != 3:
            return None, {**evidence, "status": "held_symbols_unavailable"}
        expected = tuple(
            f"XSP   {trade.trade_date:%y%m%d}{candidate.direction[0]}"
            f"{round(getattr(candidate, f'{name}_strike') * 1000):08d}"
            for name in ("lower", "center", "upper")
        )
        if symbols != expected:
            return None, {**evidence, "status": "held_symbols_mismatch"}
        try:
            response = await asyncio.wait_for(
                self.provider.get_held_quotes_observed(symbols), timeout=3.0,
            )
        except Exception as error:
            return None, {**evidence, "status": "request_failed",
                          "error_type": type(error).__name__}
        by_symbol = {q.symbol: q for q in response.quotes}
        if (response.missing_symbols or len(response.quotes) != 3
                or set(by_symbol) != set(symbols)):
            return None, {**evidence, "status": "incomplete_response"}
        at = now_eastern()
        quotes = {}
        legs = []
        for name, symbol in zip(("lower", "center", "upper"), symbols, strict=True):
            q = by_symbol[symbol]
            floor_wing = stale_penny_wing(q, at, name)
            usable = fresh_held_quote(q, at)
            legs.append({"symbol": symbol, "usable": usable, "floor_candidate": floor_wing,
                         "bid": q.bid,
                         "ask": q.ask, "mark": q.mark, "source": q.source,
                         "event_timestamp": q.event_timestamp.isoformat()
                         if q.event_timestamp else None,
                         "age_seconds": q.age_seconds,
                         "gateway_received_at": q.gateway_received_at.isoformat(),
                         "flags": list(q.data_quality_flags)})
            if usable:
                strike = getattr(candidate, f"{name}_strike")
                quotes[strike] = OptionQuote(
                    symbol=symbol, underlying="XSP", expiration=trade.trade_date,
                    strike=strike, option_type=candidate.direction,
                    bid=q.bid, ask=q.ask, mark=q.mark,
                )
        evidence.update(legs=legs, status="recovered" if len(quotes) == 3 else "unusable_quotes")
        return (quotes if len(quotes) == 3 else None), evidence
