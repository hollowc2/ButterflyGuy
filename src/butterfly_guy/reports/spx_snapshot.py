"""Read-only SPX market snapshot for the 10:00 ET entry window.

Buckets, widths, sigma anchors and center targets come from the SPX strategy config
through the same helpers live entry selection uses, so the post cannot drift from
the bot. Ported from equity-scanner (spx_snapshot.py, PR #19); S&P 500 breadth now
reads Schwab's $ADVSP/$DECLSP/$UNCHSP counts instead of quoting every constituent.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import dataclass
from typing import Awaitable, TypeVar

from schwab_gateway_sdk.client import (
    GatewayCapacityError,
    GatewayMarketDataClient,
    GatewayResponseError,
    GatewayTimeoutError,
    GatewayUnavailableError,
)
from schwab_gateway_sdk.models import OptionChainV1, OptionContractV1, PriceBarV1, QuoteV1

from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.time_utils import (
    EASTERN,
    MARKET_OPEN,
    market_close_time,
    now_eastern,
    previous_trading_day,
)
from butterfly_guy.reports.strategy_page import REGIME_NAMES
from butterfly_guy.strategy.butterfly_builder import (
    resolve_wing_widths_for_vix,
    vix_expected_move,
    vix_target_center,
)

log = logging.getLogger(__name__)
T = TypeVar("T")

VOLATILITY_SYMBOLS = ("$VIX", "$VIX1D", "$VIX3M")
BREADTH_SYMBOLS = ("$ADVSP", "$DECLSP", "$UNCHSP")
MARKET_SYMBOLS = ("$SPX", "$VIX", "$VIX1D", "SPY", *BREADTH_SYMBOLS)
MAX_CHAIN_AGE = dt.timedelta(minutes=1)
QUOTE_MAX_AGE = dt.timedelta(minutes=5)
MINUTE = dt.timedelta(minutes=1)
OPENING_RANGE_MINUTES = 15
STRIKE_STEP = 5


class SnapshotDataUnavailableError(Exception):
    """A gateway read came back stale or for the wrong instrument."""


@dataclass(frozen=True)
class Bar:
    start: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True)
class TapeQuote:
    level: float
    observed_at: str


@dataclass(frozen=True)
class OpeningTape:
    close: float
    vwap: float
    direction: str


@dataclass(frozen=True)
class MarketBreadth:
    advances: int
    declines: int
    unchanged: int | None


@dataclass(frozen=True)
class QuotedPrice:
    strike: float
    midpoint: float
    ask: float

    @property
    def ask_premium_pct(self) -> float:
        return 100 * (self.ask / self.midpoint - 1)


@dataclass(frozen=True)
class WidthContext:
    width: int
    target: float | None
    sample: QuotedPrice | None


@dataclass(frozen=True)
class SpxSnapshot:
    as_of: str
    prior_session: str
    spot: TapeQuote | None
    previous_close: float | None
    cash_open: float | None
    opening_gap_points: float | None
    opening_gap_pct: float | None
    gap_status: str | None
    gap_filled: bool | None
    gap_direction: str | None
    vix: TapeQuote | None
    vix_bucket: str | None
    vix_move_points: float | None
    width_context: tuple[WidthContext, ...]
    prior_vix1d_vix: float | None
    prior_vix1d_source: str | None
    prior_vix_vix3m: float | None
    spy_tape: OpeningTape | None
    breadth: MarketBreadth | None
    chain_as_of: str | None
    straddle: QuotedPrice | None


async def _optional_read(label: str, read: Awaitable[T]) -> T | None:
    try:
        return await read
    except (
        GatewayCapacityError,
        GatewayResponseError,
        GatewayTimeoutError,
        GatewayUnavailableError,
        SnapshotDataUnavailableError,
    ) as exc:
        log.warning(
            "spx_snapshot_data_unavailable field=%s error_type=%s", label, type(exc).__name__
        )
        return None


def _bar(price: PriceBarV1) -> Bar | None:
    bar = Bar(
        price.timestamp.astimezone(EASTERN),
        price.open,
        price.high,
        price.low,
        price.close,
        price.volume,
    )
    if (
        not all(math.isfinite(p) for p in (bar.open, bar.high, bar.low, bar.close))
        or not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
        or bar.volume < 0
    ):
        return None
    return bar


async def _daily_bars(client: GatewayMarketDataClient, symbol: str) -> list[Bar]:
    history = (await client.get_history(symbol, frequency="daily", days_back=2)).history
    if history.stale:
        raise SnapshotDataUnavailableError(symbol)
    return [bar for price in history.bars if (bar := _bar(price))]


async def _session_minutes(
    client: GatewayMarketDataClient, symbol: str, session: dt.date
) -> list[Bar]:
    history = (await client.get_session_history(symbol, session, session="regular")).session_history
    if (history.symbol, history.date, history.session) != (symbol, session, "regular"):
        raise GatewayResponseError("gateway session history does not match the request")
    if history.stale:
        raise SnapshotDataUnavailableError(symbol)
    return [bar for price in history.candles if (bar := _bar(price))]


async def _option_chain(client: GatewayMarketDataClient, session: dt.date) -> OptionChainV1:
    chain = (await client.get_option_chain("$SPX", session)).option_chain
    if chain.symbol != "$SPX" or chain.expiration != session:
        raise GatewayResponseError("gateway option-chain identity does not match the request")
    if chain.stale:
        raise SnapshotDataUnavailableError("$SPX chain")
    return chain


def _previous_close(bars: list[Bar], prior: dt.date) -> float | None:
    """The prior session's close, only when that session has exactly one daily bar."""
    closes = [bar.close for bar in bars if bar.start.date() == prior]
    return closes[0] if len(closes) == 1 else None


def _session_open(bars: list[Bar], start: dt.datetime) -> float | None:
    opens = [bar.open for bar in bars if bar.start == start]
    return opens[0] if len(opens) == 1 else None


def _regular_minutes(bars: list[Bar], start: dt.datetime, cutoff: dt.datetime) -> list[Bar]:
    """Completed one-minute bars from the open, or none if any minute is missing."""
    by_start: dict[dt.datetime, Bar] = {}
    for bar in bars:
        if not start <= bar.start <= cutoff - MINUTE or bar.start.second or bar.start.microsecond:
            continue
        if bar.start in by_start:
            return []
        by_start[bar.start] = bar
    minutes = [by_start[stamp] for stamp in sorted(by_start)]
    if (
        not minutes
        or cutoff - (minutes[-1].start + MINUTE) > MINUTE
        or any(bar.start != start + i * MINUTE for i, bar in enumerate(minutes))
    ):
        return []
    return minutes


def _opening_tape(minutes: list[Bar]) -> OpeningTape | None:
    if len(minutes) <= OPENING_RANGE_MINUTES:
        return None
    opening = minutes[:OPENING_RANGE_MINUTES]
    high = max(bar.high for bar in opening)
    low = min(bar.low for bar in opening)
    volume = sum(bar.volume for bar in minutes)
    if not volume:
        return None
    vwap = sum((bar.high + bar.low + bar.close) / 3 * bar.volume for bar in minutes) / volume
    latest, prior = minutes[-1], minutes[-2]
    if latest.close > max(high, vwap):
        direction = "New upside break" if prior.close <= high else "Upside break holding"
    elif latest.close < min(low, vwap):
        direction = "New downside break" if prior.close >= low else "Downside break holding"
    elif latest.close > vwap:
        direction = "Above VWAP, breakout unconfirmed"
    elif latest.close < vwap:
        direction = "Below VWAP, breakout unconfirmed"
    else:
        direction = "At VWAP"
    return OpeningTape(latest.close, vwap, direction)


def _fresh_quote(quote: QuoteV1, cutoff: dt.datetime) -> bool:
    stamp = quote.event_timestamp
    return (
        not quote.stale
        and stamp is not None
        and stamp.astimezone(EASTERN).date() == cutoff.date()
        and dt.timedelta(0) <= cutoff - stamp <= QUOTE_MAX_AGE
    )


def _tape_quote(quote: QuoteV1 | None, cutoff: dt.datetime) -> TapeQuote | None:
    if quote is None or quote.event_timestamp is None or not _fresh_quote(quote, cutoff):
        return None
    if quote.last is None or not math.isfinite(quote.last) or quote.last <= 0:
        return None
    return TapeQuote(quote.last, quote.event_timestamp.astimezone(EASTERN).isoformat())


def _breadth(quotes: dict[str, QuoteV1], cutoff: dt.datetime) -> MarketBreadth | None:
    counts = []
    for symbol in BREADTH_SYMBOLS:
        quote = quotes.get(symbol)
        value = quote.last if quote is not None and _fresh_quote(quote, cutoff) else None
        counts.append(
            int(value) if value is not None and math.isfinite(value) and value >= 0 else None
        )
    advances, declines, unchanged = counts
    if advances is None or declines is None or not advances + declines:
        return None
    return MarketBreadth(advances, declines, unchanged)


def _vix1d_previous_quote(
    quote: QuoteV1 | None,
    prior: dt.date,
    cutoff: dt.datetime,
) -> tuple[float | None, str | None]:
    if quote is None or quote.event_timestamp is None or quote.session != "regular":
        return None, None
    if _fresh_quote(quote, cutoff):
        value = quote.close
        source = "gateway previous close"
    else:
        stamp = quote.event_timestamp.astimezone(EASTERN)
        closing = dt.datetime.combine(prior, market_close_time(prior), tzinfo=EASTERN)
        closing += dt.timedelta(minutes=15)
        if abs(stamp - closing) > dt.timedelta(seconds=90):
            return None, None
        value = quote.last
        source = "prior-session closing print"
    if value is None or not math.isfinite(value) or value <= 0:
        return None, None
    return value, source


def _gap_status(
    cash_open: float | None, prior_close: float | None, spot: TapeQuote | None
) -> tuple[float | None, float | None, str | None, str | None]:
    if cash_open is None or prior_close is None:
        return None, None, None, None
    gap = cash_open - prior_close
    direction = "CALL" if gap >= 0 else "PUT"
    if not gap:
        state = "Flat open"
    elif spot is None:
        state = None
    elif (spot.level - prior_close) * gap <= 0:
        state = "At or through prior close"
    elif (spot.level - cash_open) * gap < 0:
        state = "Back inside the gap"
    else:
        state = "At or beyond the cash open"
    return gap, 100 * gap / prior_close, direction, state


def _option_quotes(
    chain: OptionChainV1 | None,
    cutoff: dt.datetime,
) -> tuple[dict[tuple[str, float], OptionContractV1], str | None]:
    if chain is None or chain.stale or chain.expiration != cutoff.date():
        return {}, None
    stamp = chain.event_timestamp
    if stamp is None or not dt.timedelta(0) <= cutoff - stamp <= MAX_CHAIN_AGE:
        return {}, None
    quotes = {}
    for option in chain.contracts:
        quote_time = option.event_timestamp
        if (
            not option.symbol.startswith("SPXW ")
            or option.expiration != cutoff.date()
            or option.stale
            or quote_time is None
            or not dt.timedelta(0) <= cutoff - quote_time <= MAX_CHAIN_AGE
            or "crossed_market_normalized" in option.data_quality_flags
            or not (math.isfinite(option.bid) and math.isfinite(option.ask))
            or not 0 <= option.bid <= option.ask
            or option.ask <= 0
        ):
            continue
        quotes[option.option_type, option.strike] = option
    return quotes, stamp.astimezone(EASTERN).isoformat()


def _quote_mid(option: OptionContractV1) -> float:
    return (option.bid + option.ask) / 2


def _atm_straddle(
    quotes: dict[tuple[str, float], OptionContractV1],
    spot: float,
) -> QuotedPrice | None:
    strikes = {strike for side, strike in quotes if side == "CALL" and ("PUT", strike) in quotes}
    if not strikes:
        return None
    strike = min(strikes, key=lambda price: (abs(price - spot), price))
    if abs(strike - spot) > STRIKE_STEP:
        return None
    call, put = quotes["CALL", strike], quotes["PUT", strike]
    return QuotedPrice(strike, _quote_mid(call) + _quote_mid(put), call.ask + put.ask)


def _fly_sample(
    quotes: dict[tuple[str, float], OptionContractV1],
    side: str,
    spot: float,
    target: float,
    width: int,
    tolerance: float,
) -> QuotedPrice | None:
    centers = sorted(
        (
            strike
            for q_side, strike in quotes
            if q_side == side
            and abs(strike - target) <= tolerance
            and (strike > spot if side == "CALL" else strike < spot)
        ),
        key=lambda strike: (abs(strike - target), strike),
    )
    for center in centers:
        lower, body, upper = (
            quotes.get((side, x)) for x in (center - width, center, center + width)
        )
        if lower is None or body is None or upper is None:
            continue
        mid = _quote_mid(lower) + _quote_mid(upper) - 2 * _quote_mid(body)
        ask = lower.ask + upper.ask - 2 * body.bid
        if mid >= 0.05 and ask >= mid:
            return QuotedPrice(center, mid, ask)
    return None


def _vix_bucket_name(vix: float, config: AppConfig) -> str:
    buckets = sorted(config.strategy.vix_width_buckets, key=lambda bucket: bucket.vix_max)
    index = next((i for i, b in enumerate(buckets) if vix < b.vix_max), len(buckets) - 1)
    return REGIME_NAMES[index] if index < len(REGIME_NAMES) else f"Regime {index + 1}"


def _vix_context(
    vix: TapeQuote | None,
    spot: TapeQuote | None,
    direction: str | None,
    quotes: dict[tuple[str, float], OptionContractV1],
    config: AppConfig,
) -> tuple[str | None, float | None, tuple[WidthContext, ...]]:
    if vix is None:
        return None, None, ()
    widths, sigmas = resolve_wing_widths_for_vix(vix.level, config.strategy.vix_width_buckets)
    bucket = _vix_bucket_name(vix.level, config)
    if spot is None:
        return bucket, None, tuple(WidthContext(width, None, None) for width in widths)
    move = vix_expected_move(vix.level, spot.level)
    if direction is None:
        return bucket, move, tuple(WidthContext(width, None, None) for width in widths)
    contexts = []
    for width, sigma in zip(widths, sigmas, strict=True):
        target = vix_target_center(
            vix.level, spot.level, direction, wing_width=width, sigma_fraction=sigma
        )
        sample = _fly_sample(
            quotes, direction, spot.level, target, width, config.entry.center_tolerance
        )
        contexts.append(WidthContext(width, target, sample))
    return bucket, move, tuple(contexts)


async def collect_spx_snapshot(
    client: GatewayMarketDataClient,
    started: dt.datetime,
    config: AppConfig,
) -> SpxSnapshot:
    session = started.date()
    prior = previous_trading_day(session)
    start = dt.datetime.combine(session, MARKET_OPEN, tzinfo=EASTERN)
    prior_closes = {}
    for symbol in ("$SPX", *VOLATILITY_SYMBOLS):
        bars = await _optional_read(symbol, _daily_bars(client, symbol))
        prior_closes[symbol] = _previous_close(bars or [], prior)
    spx_minutes = await _optional_read("$SPX minute", _session_minutes(client, "$SPX", session))
    spy_minutes = await _optional_read("SPY minute", _session_minutes(client, "SPY", session))
    cash_open = _session_open(spx_minutes or [], start)
    market = await client.get_available_quotes(list(MARKET_SYMBOLS))
    quotes = {quote.symbol: quote for quote in market.quotes}
    chain = await _optional_read("SPXW chain", _option_chain(client, session))
    cutoff = now_eastern()
    spot = _tape_quote(quotes.get("$SPX"), cutoff)
    vix = _tape_quote(quotes.get("$VIX"), cutoff)
    previous_close = prior_closes.pop("$SPX")
    vix1d_source = "gateway daily candle" if prior_closes["$VIX1D"] is not None else None
    if vix1d_source is None:
        prior_closes["$VIX1D"], vix1d_source = _vix1d_previous_quote(
            quotes.get("$VIX1D"), prior, cutoff
        )
    gap, gap_pct, direction, gap_status = _gap_status(cash_open, previous_close, spot)
    spx_regular = _regular_minutes(spx_minutes or [], start, cutoff)
    gap_filled = None
    if gap and previous_close is not None:
        if gap_status == "At or through prior close":
            gap_filled = True
        elif spx_regular:
            gap_filled = any(
                bar.low <= previous_close if gap > 0 else bar.high >= previous_close
                for bar in spx_regular
            )
    option_quotes, chain_time = _option_quotes(chain, cutoff)
    bucket, move, widths = _vix_context(vix, spot, direction, option_quotes, config)
    prior_vix, prior_vix1d, prior_vix3m = (prior_closes[symbol] for symbol in VOLATILITY_SYMBOLS)
    return SpxSnapshot(
        as_of=cutoff.isoformat(),
        prior_session=prior.isoformat(),
        spot=spot,
        previous_close=previous_close,
        cash_open=cash_open,
        opening_gap_points=gap,
        opening_gap_pct=gap_pct,
        gap_status=gap_status,
        gap_filled=gap_filled,
        gap_direction=direction,
        vix=vix,
        vix_bucket=bucket,
        vix_move_points=move,
        width_context=widths,
        prior_vix1d_vix=prior_vix1d / prior_vix if prior_vix1d and prior_vix else None,
        prior_vix1d_source=vix1d_source,
        prior_vix_vix3m=prior_vix / prior_vix3m if prior_vix and prior_vix3m else None,
        spy_tape=_opening_tape(_regular_minutes(spy_minutes or [], start, cutoff)),
        breadth=_breadth(quotes, cutoff),
        chain_as_of=chain_time,
        straddle=_atm_straddle(option_quotes, spot.level) if spot else None,
    )


def _number(value: float | None, fmt: str = ",.2f") -> str:
    return format(value, fmt) if value is not None else "unavailable"


def format_spx_snapshot(result: SpxSnapshot) -> str:
    at = dt.datetime.fromisoformat(result.as_of)
    lines = [
        f"## SPX Butterfly Snapshot · {at:%a %b %d · %H:%M ET}",
        f"**SPX** {_number(result.spot.level if result.spot else None)} · "
        f"cash open {_number(result.cash_open)} · prior close {_number(result.previous_close)}",
        f"**Opening gap** {_number(result.opening_gap_points, '+.2f')} pts · "
        f"{_number(result.opening_gap_pct, '+.2f')}% · "
        f"{result.gap_direction or 'direction unavailable'} · "
        f"{result.gap_status or 'status unavailable'}",
        f"**VIX** {_number(result.vix.level if result.vix else None)} · "
        f"{result.vix_bucket or 'bucket unavailable'} · "
        f"1σ daily estimate ±{_number(result.vix_move_points)} SPX pts",
        f"**Prior session ({result.prior_session})** · "
        f"VIX1D/VIX {_number(result.prior_vix1d_vix, '.3f')} · "
        f"VIX/VIX3M {_number(result.prior_vix_vix3m, '.3f')}",
    ]
    if result.gap_filled is not None:
        status = "filled since the open" if result.gap_filled else "still unfilled"
        lines.insert(3, f"-# Opening gap {status}")
    if result.vix:
        lines.append(
            f"-# VIX print {dt.datetime.fromisoformat(result.vix.observed_at):%H:%M:%S ET}"
        )
    if result.prior_vix1d_source:
        lines.append(f"-# Prior VIX1D source · {result.prior_vix1d_source}")
    if result.spy_tape:
        tape = result.spy_tape
        lines.append(f"**SPY proxy** · {tape.direction} · est. VWAP {tape.vwap:.2f}")
    if breadth := result.breadth:
        flat = f" / {breadth.unchanged} flat" if breadth.unchanged is not None else ""
        lines.append(
            f"**S&P 500 breadth** · {breadth.advances} up / {breadth.declines} down{flat}"
        )
    else:
        lines.append("**S&P 500 breadth** · unavailable")
    if result.straddle:
        price = result.straddle
        lines.append(
            f"**0DTE SPXW straddle** · {price.strike:,.0f} strike · "
            f"{price.midpoint:.2f} mid / {price.ask:.2f} ask pts"
        )
    else:
        lines.append("**0DTE SPXW straddle** · fresh paired quotes unavailable")
    for context in result.width_context:
        detail = "fresh symmetric legs unavailable"
        if price := context.sample:
            detail = (
                f"{price.strike:,.0f} quoted center · {price.midpoint:.2f} mid / "
                f"{price.ask:.2f} ask · ask {price.ask_premium_pct:+.1f}% vs mid"
            )
        target = _number(context.target, ",.0f")
        lines.append(f"**{context.width}-wide** · target {target} · {detail}")
    return "\n".join(lines)
