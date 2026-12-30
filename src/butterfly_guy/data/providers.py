"""Narrow read-only provider boundaries for Schwab market data."""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from schwab_gateway_sdk.client import (
    GatewayCapacityError,
    GatewayMarketDataClient,
    GatewayRateLimitError,
    GatewayTimeoutError,
    GatewayUnavailableError,
)
from schwab_gateway_sdk.models import PartialQuoteResponseV1

from butterfly_guy.core.metrics import (
    clear_readiness,
    gateway_cooldown_retries_suppressed,
    set_readiness,
)
from butterfly_guy.core.time_utils import (
    MARKET_OPEN,
    get_us_market_early_closes,
    market_close_time,
)
from butterfly_guy.data.schwab_client import SCHWAB_CHAIN_SYMBOLS, SchwabClientWrapper

EASTERN = ZoneInfo("America/New_York")
MINUTE_HISTORY_LIVE_MAX_AGE_SECONDS = 180.0
MINUTE_HISTORY_POST_CLOSE_MAX_AGE_SECONDS = 8 * 60 * 60.0
SESSION_CLOSE_BAR_TOLERANCE = dt.timedelta(minutes=5)
GATEWAY_REQUIRED_SURFACES = frozenset({"spot", "option_chain", "minute_history"})
GATEWAY_COOLDOWN_SCOPE_BY_SURFACE = {
    "spot": "quotes",
    "option_chain": "chains",
    "minute_history": "price_history",
}
TRANSIENT_GATEWAY_ERRORS = (
    GatewayCapacityError,
    GatewayTimeoutError,
    GatewayUnavailableError,
)


DIRECT_SOURCE = "schwab_direct"


@dataclass(frozen=True)
class ContractTiming:
    """When a kept contract's quote was made, as the gateway reported it."""

    event_timestamp: dt.datetime | None
    age_seconds: float | None


@dataclass(frozen=True)
class OmittedContract:
    """A delivered contract left out of the strategy chain (stale or untimed)."""

    symbol: str
    option_type: str
    strike: float
    stale: bool
    age_seconds: float | None
    flags: tuple[str, ...]
    event_timestamp: dt.datetime | None = None
    bid: float | None = None
    ask: float | None = None
    mark: float | None = None


@dataclass(frozen=True)
class ChainObservation:
    """Timing metadata of one option-chain read; empty for the direct client."""

    source: str
    event_timestamp: dt.datetime | None = None
    gateway_received_at: dt.datetime | None = None
    age_seconds: float | None = None
    stale: bool | None = None
    data_quality_flags: tuple[str, ...] = ()
    contracts: Mapping[str, ContractTiming] = field(default_factory=dict)
    contracts_delivered: int | None = None
    contracts_kept: int | None = None
    omitted: tuple[OmittedContract, ...] = ()


@dataclass(frozen=True)
class SpotObservation:
    """A spot price with its timing metadata; empty for the direct client."""

    price: float
    source: str
    event_timestamp: dt.datetime | None = None
    gateway_received_at: dt.datetime | None = None
    age_seconds: float | None = None
    stale: bool | None = None
    data_quality_flags: tuple[str, ...] = ()


def _now_eastern() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).astimezone(EASTERN)


class GatewayMarketDataError(RuntimeError):
    """Gateway data cannot safely be consumed by a trading strategy."""


def _same_symbol(left: str, right: str) -> bool:
    return left.strip().upper().lstrip("$") == right.strip().upper().lstrip("$")


def canonicalize_schwab_chain_symbol(symbol: str) -> str:
    """Return the Schwab chain symbol for a known index alias."""
    stripped = symbol.strip()
    alias = stripped.upper().removeprefix("$")
    return SCHWAB_CHAIN_SYMBOLS.get(alias, stripped)


def _finite_number(value: object, *, positive: bool = False) -> float:
    if isinstance(value, bool):
        raise GatewayMarketDataError("gateway returned a non-numeric value")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise GatewayMarketDataError("gateway returned a non-numeric value") from exc
    if not math.isfinite(number) or (positive and number <= 0):
        raise GatewayMarketDataError("gateway returned an out-of-range value")
    return number


def _nonnegative_integer(value: object, *, field: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GatewayMarketDataError(
            f"gateway option contract {field} must be a nonnegative integer"
        )
    return value


def _optional_number(
    value: object,
    *,
    default: float,
    field: str,
    nonnegative: bool = False,
    positive: bool = False,
) -> float:
    if value is None:
        return default
    number = _finite_number(value, positive=positive)
    if nonnegative and number < 0:
        raise GatewayMarketDataError(
            f"gateway option contract {field} must be nonnegative"
        )
    return number


def _require_usable_observation(
    observation: Any,
    *,
    operation: str,
    max_age_seconds: float | None = None,
    allow_stale: bool = False,
    allowed_quality_flags: frozenset[str] = frozenset(),
) -> None:
    if observation.stale and not allow_stale:
        raise GatewayMarketDataError(f"gateway {operation} data is stale")
    if observation.age_seconds is None and not allow_stale:
        raise GatewayMarketDataError(f"gateway {operation} freshness is unknown")
    if (
        max_age_seconds is not None
        and observation.age_seconds is not None
        and observation.age_seconds > max_age_seconds
    ):
        raise GatewayMarketDataError(f"gateway {operation} data is too old")
    fatal_flags = set(observation.data_quality_flags) - allowed_quality_flags
    if allow_stale:
        fatal_flags.discard("stale")
    if fatal_flags:
        raise GatewayMarketDataError(
            f"gateway {operation} data failed quality checks: "
            f"{','.join(sorted(fatal_flags))}"
        )


class SpotPriceProvider(Protocol):
    async def get_spot_price(self, symbol: str = "$SPX") -> float: ...


class OptionChainProvider(Protocol):
    async def get_option_chain(
        self, symbol: str, expiration: dt.date
    ) -> dict[str, Any]: ...


class PriceHistoryProvider(Protocol):
    async def get_intraday_bars(
        self, symbol: str = "$SPX", days_back: int = 1
    ) -> list[dict]: ...

    async def get_intraday_bars_for_day(
        self,
        symbol: str,
        day: dt.date,
        *,
        include_extended_hours: bool = True,
    ) -> list[dict]: ...

    async def get_daily_bars(
        self, symbol: str, days_back: int = 10
    ) -> list[dict]: ...


class EquityQuoteProvider(Protocol):
    async def get_equity_quotes(
        self, symbols: list[str], *, batch_size: int = 150
    ) -> dict[str, dict[str, Any]]: ...


class MarketMoversProvider(Protocol):
    async def get_market_movers(
        self,
        index: str,
        *,
        sort_order: str = "PERCENT_CHANGE_UP",
        frequency: int | None = None,
    ) -> list[dict[str, Any]]: ...


class CollectorMarketDataProvider(
    SpotPriceProvider,
    OptionChainProvider,
    PriceHistoryProvider,
    Protocol,
):
    """The read-only surface required by ``OptionChainCollector``."""


class GatewayAuthoritativeMarketDataProvider:
    """Adapt the standalone gateway's typed contracts to existing strategy inputs.

    The adapter deliberately has no direct-client fallback. Once gateway mode is
    selected, an unavailable, stale, mismatched, or malformed response raises and
    the caller's existing fail-safe path skips collection/entry/valuation.
    """

    def __init__(
        self,
        client: GatewayMarketDataClient,
        *,
        max_current_age_seconds: float = 30.0,
        max_attempts: int = 2,
        retry_backoff_seconds: float = 0.25,
        held_quote_client: GatewayMarketDataClient | None = None,
        track_readiness: bool = True,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_current_age_seconds <= 0:
            raise ValueError("max_current_age_seconds must be positive")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least one")
        if retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds must be nonnegative")
        self._client = client
        self._held_quote_client = held_quote_client or client
        self._track_readiness = track_readiness
        self._max_current_age_seconds = max_current_age_seconds
        self._max_attempts = max_attempts
        self._retry_backoff_seconds = retry_backoff_seconds
        self._monotonic_clock = monotonic_clock
        self._cooldown_until: dict[str, float] = {}
        self._required_surfaces_ready: set[str] = set()
        if track_readiness:
            self.begin_readiness_tracking()

    def begin_readiness_tracking(self) -> None:
        self._required_surfaces_ready.clear()
        set_readiness("gateway_market_data_warming")
        clear_readiness("gateway_market_data_unavailable")
        clear_readiness("gateway_market_closed")

    def pause_readiness_tracking(self) -> None:
        """Retire the session's warmup state until regular trading resumes."""
        set_readiness("gateway_market_closed")
        self._required_surfaces_ready.clear()
        clear_readiness("gateway_market_data_warming")

    async def warm_readiness(
        self,
        *,
        spot_symbol: str,
        chain_symbol: str,
        expiration: dt.date,
    ) -> None:
        """Exercise each required read surface that has not succeeded yet."""
        operations = (
            ("spot", lambda: self.get_spot_price(spot_symbol)),
            ("option_chain", lambda: self.get_option_chain(chain_symbol, expiration)),
            ("minute_history", lambda: self.get_intraday_bars(spot_symbol)),
        )
        for surface, operation in operations:
            if surface not in self._required_surfaces_ready:
                await operation()

    def _required_surface_succeeded(self, surface: str) -> None:
        if not self._track_readiness:
            return
        self._required_surfaces_ready.add(surface)
        if self._required_surfaces_ready == GATEWAY_REQUIRED_SURFACES:
            clear_readiness("gateway_market_data_warming")
            clear_readiness("gateway_market_data_unavailable")

    def _required_surface_failed(self) -> None:
        if not self._track_readiness:
            return
        self._required_surfaces_ready.clear()
        clear_readiness("gateway_market_data_warming")
        set_readiness("gateway_market_data_unavailable")

    async def _transient_read(
        self,
        operation: Callable[[], Awaitable[Any]],
        *,
        cooldown_scope: str | None = None,
    ) -> Any:
        for attempt in range(1, self._max_attempts + 1):
            remaining = self._active_cooldown_seconds(cooldown_scope)
            if remaining is not None:
                gateway_cooldown_retries_suppressed.inc()
                raise GatewayRateLimitError(math.ceil(remaining))
            try:
                return await operation()
            except GatewayRateLimitError as exc:
                # The gateway owns the cooldown. Return control to the regular poll
                # schedule so this read cannot block or rejoin the same burst.
                self._remember_cooldown(cooldown_scope, exc.retry_after_seconds)
                if attempt < self._max_attempts:
                    gateway_cooldown_retries_suppressed.inc()
                raise
            except TRANSIENT_GATEWAY_ERRORS:
                if attempt == self._max_attempts:
                    raise
                await asyncio.sleep(
                    self._retry_backoff_seconds * (2 ** (attempt - 1))
                )
        raise AssertionError("gateway retry loop exhausted")

    def _active_cooldown_seconds(self, scope: str | None) -> float | None:
        if scope is None:
            return None
        remaining = self._cooldown_until.get(scope, 0.0) - self._monotonic_clock()
        if remaining <= 0:
            self._cooldown_until.pop(scope, None)
            return None
        return remaining

    def _remember_cooldown(self, scope: str | None, seconds: int | None) -> None:
        if scope is None or seconds is None or seconds <= 0:
            return
        deadline = self._monotonic_clock() + seconds
        self._cooldown_until[scope] = max(
            self._cooldown_until.get(scope, 0.0),
            deadline,
        )

    async def _required_read(
        self,
        surface: str,
        operation: Callable[[], Awaitable[Any]],
    ) -> Any:
        try:
            result = await self._transient_read(
                operation,
                cooldown_scope=GATEWAY_COOLDOWN_SCOPE_BY_SURFACE[surface],
            )
        except Exception:
            self._required_surface_failed()
            raise
        self._required_surface_succeeded(surface)
        return result

    async def get_spot_price(self, symbol: str = "$SPX") -> float:
        return (await self.get_spot_observed(symbol)).price

    async def get_spot_observed(self, symbol: str = "$SPX") -> SpotObservation:
        """Collector-only: the spot price with the gateway's timing metadata."""
        return await self._required_read("spot", lambda: self._get_spot_observed(symbol))

    async def _get_spot_observed(self, symbol: str) -> SpotObservation:
        response = await self._client.get_spot(symbol)
        spot = response.spot
        _require_usable_observation(
            spot,
            operation="spot",
            max_age_seconds=self._max_current_age_seconds,
        )
        if not _same_symbol(spot.symbol, symbol):
            raise GatewayMarketDataError("gateway spot symbol does not match request")
        return SpotObservation(
            price=_finite_number(spot.price, positive=True),
            source=getattr(spot, "source", None) or "gateway",
            event_timestamp=getattr(spot, "event_timestamp", None),
            gateway_received_at=getattr(spot, "gateway_received_at", None),
            age_seconds=spot.age_seconds,
            stale=spot.stale,
            data_quality_flags=tuple(spot.data_quality_flags),
        )

    async def get_option_chain(
        self, symbol: str, expiration: dt.date
    ) -> dict[str, Any]:
        return (await self.get_option_chain_observed(symbol, expiration))[0]

    async def get_option_chain_observed(
        self, symbol: str, expiration: dt.date
    ) -> tuple[dict[str, Any], ChainObservation]:
        """Collector-only: the strategy chain plus the read's timing metadata."""
        return await self._required_read(
            "option_chain",
            lambda: self._get_option_chain_observed(symbol, expiration),
        )

    async def get_held_quotes_observed(self, symbols: tuple[str, ...]) -> PartialQuoteResponseV1:
        """One partial-capable read; quotes-scoped cooldown, no retries or readiness changes."""
        remaining = self._active_cooldown_seconds("quotes")
        if remaining is not None:
            gateway_cooldown_retries_suppressed.inc()
            raise GatewayRateLimitError(math.ceil(remaining))
        try:
            response = await self._held_quote_client.get_available_quotes(symbols)
        except GatewayRateLimitError as exc:
            self._remember_cooldown("quotes", exc.retry_after_seconds)
            raise
        returned = {quote.symbol for quote in response.quotes}
        missing = set(response.missing_symbols)
        if returned | missing != set(symbols):
            raise GatewayMarketDataError("gateway held quotes do not match requested symbols")
        return response

    async def _get_option_chain_observed(
        self, symbol: str, expiration: dt.date
    ) -> tuple[dict[str, Any], ChainObservation]:
        request_symbol = canonicalize_schwab_chain_symbol(symbol)
        response = await self._client.get_option_chain(request_symbol, expiration)
        chain = response.option_chain
        _require_usable_observation(
            chain,
            operation="option-chain",
            max_age_seconds=self._max_current_age_seconds,
            allowed_quality_flags=frozenset(
                {
                    "crossed_markets_normalized",
                    "stale_contracts_present",
                    "missing_contract_event_timestamp",
                }
            ),
        )
        if not _same_symbol(chain.symbol, symbol):
            raise GatewayMarketDataError("gateway option-chain symbol does not match request")
        if chain.expiration != expiration:
            raise GatewayMarketDataError(
                "gateway option-chain expiration does not match request"
            )
        underlying_price = _finite_number(chain.underlying_price, positive=True)

        maps: dict[str, dict[str, list[dict[str, Any]]]] = {
            "callExpDateMap": {},
            "putExpDateMap": {},
        }
        expiration_key = f"{expiration.isoformat()}:0"
        seen_symbols: set[str] = set()
        timings: dict[str, ContractTiming] = {}
        omitted: list[OmittedContract] = []
        contract_counts = {"CALL": 0, "PUT": 0}
        strikes: set[float] = set()
        for contract in chain.contracts:
            contract_flags = set(contract.data_quality_flags)
            omittable_flags = {"stale", "missing_event_timestamp"}
            usable_flags = {"crossed_market_normalized"}
            fatal_flags = contract_flags - omittable_flags - usable_flags
            if fatal_flags:
                raise GatewayMarketDataError(
                    "gateway option contract failed quality checks: "
                    f"{','.join(sorted(fatal_flags))}"
                )
            usable_contract = (
                # The gateway's ``stale`` field already applies its option-contract
                # freshness policy. ``age_seconds`` is the time since the last quote
                # event, so a quiet but explicitly fresh contract must remain usable.
                not contract.stale
                and contract.age_seconds is not None
                and not (contract_flags & omittable_flags)
            )
            if contract.expiration != expiration:
                raise GatewayMarketDataError(
                    "gateway option contract expiration does not match request"
                )
            option_type = str(contract.option_type).upper()
            if option_type not in {"CALL", "PUT"}:
                raise GatewayMarketDataError("gateway option contract type is invalid")
            contract_symbol = str(contract.symbol).strip()
            if not contract_symbol or contract_symbol in seen_symbols:
                raise GatewayMarketDataError(
                    "gateway option chain has missing or duplicate symbols"
                )
            seen_symbols.add(contract_symbol)
            strike = _finite_number(contract.strike, positive=True)
            contract_counts[option_type] += 1
            strikes.add(strike)
            if contract.bid is None or contract.ask is None or contract.mark is None:
                raise GatewayMarketDataError(
                    "gateway option contract is missing bid, ask, or mark"
                )
            bid = _finite_number(contract.bid)
            ask = _finite_number(contract.ask)
            mark = _finite_number(contract.mark)
            if min(bid, ask, mark) < 0 or bid > ask:
                raise GatewayMarketDataError(
                    "gateway option contract has an invalid market"
                )
            last = _optional_number(
                contract.last,
                default=0.0,
                field="last",
                nonnegative=True,
            )
            total_volume = _nonnegative_integer(
                contract.total_volume,
                field="total_volume",
            )
            open_interest = _nonnegative_integer(
                contract.open_interest,
                field="open_interest",
            )
            bid_size = _nonnegative_integer(contract.bid_size, field="bid_size")
            ask_size = _nonnegative_integer(contract.ask_size, field="ask_size")
            days_to_expiration = _nonnegative_integer(
                contract.days_to_expiration,
                field="days_to_expiration",
            )
            in_the_money = contract.in_the_money
            if in_the_money is None:
                in_the_money = False
            if not isinstance(in_the_money, bool):
                raise GatewayMarketDataError(
                    "gateway option contract in_the_money must be boolean"
                )
            option = {
                "symbol": contract_symbol,
                "bid": bid,
                "ask": ask,
                "mark": mark,
                "last": last,
                "totalVolume": total_volume,
                "openInterest": open_interest,
                "volatility": _optional_number(
                    contract.volatility,
                    default=0.0,
                    field="volatility",
                    nonnegative=True,
                ),
                "delta": _optional_number(
                    contract.delta, default=0.0, field="delta"
                ),
                "gamma": _optional_number(
                    contract.gamma, default=0.0, field="gamma"
                ),
                "theta": _optional_number(
                    contract.theta, default=0.0, field="theta"
                ),
                "vega": _optional_number(
                    contract.vega, default=0.0, field="vega"
                ),
                "bidSize": bid_size,
                "askSize": ask_size,
                "rho": _optional_number(contract.rho, default=0.0, field="rho"),
                "intrinsicValue": _optional_number(
                    contract.intrinsic_value,
                    default=0.0,
                    field="intrinsic_value",
                    nonnegative=True,
                ),
                "timeValue": _optional_number(
                    contract.time_value,
                    default=0.0,
                    field="time_value",
                    nonnegative=True,
                ),
                "inTheMoney": in_the_money,
                "daysToExpiration": days_to_expiration,
                "multiplier": _optional_number(
                    contract.multiplier,
                    default=100.0,
                    field="multiplier",
                    positive=True,
                ),
                "theoreticalOptionValue": _optional_number(
                    contract.theoretical_option_value,
                    default=0.0,
                    field="theoretical_option_value",
                    nonnegative=True,
                ),
            }
            if not usable_contract:
                omitted.append(OmittedContract(
                    symbol=contract_symbol,
                    option_type=option_type,
                    strike=strike,
                    stale=bool(contract.stale),
                    age_seconds=contract.age_seconds,
                    flags=tuple(sorted(contract_flags)),
                    event_timestamp=getattr(contract, "event_timestamp", None),
                    bid=bid, ask=ask, mark=mark,
                ))
                continue
            timings[contract_symbol] = ContractTiming(
                event_timestamp=getattr(contract, "event_timestamp", None),
                age_seconds=contract.age_seconds,
            )
            map_key = "callExpDateMap" if option_type == "CALL" else "putExpDateMap"
            strike_key = str(int(strike)) if strike.is_integer() else str(strike)
            strike_map = maps[map_key].setdefault(expiration_key, {})
            strike_map.setdefault(strike_key, []).append(option)

        if not seen_symbols or not maps["callExpDateMap"] or not maps["putExpDateMap"]:
            raise GatewayMarketDataError(
                "gateway option chain must contain calls and puts"
            )
        expected_counts = {
            "CALL": _nonnegative_integer(
                chain.call_contract_count,
                field="call_contract_count",
            ),
            "PUT": _nonnegative_integer(
                chain.put_contract_count,
                field="put_contract_count",
            ),
        }
        expected_strikes = _nonnegative_integer(
            chain.strike_count,
            field="strike_count",
        )
        if contract_counts != expected_counts or len(strikes) != expected_strikes:
            raise GatewayMarketDataError(
                "gateway option-chain counts do not match delivered contracts"
            )
        observation = ChainObservation(
            source=getattr(chain, "source", None) or "gateway",
            event_timestamp=getattr(chain, "event_timestamp", None),
            gateway_received_at=getattr(chain, "gateway_received_at", None),
            age_seconds=chain.age_seconds,
            stale=chain.stale,
            data_quality_flags=tuple(chain.data_quality_flags),
            contracts=timings,
            contracts_delivered=len(seen_symbols),
            contracts_kept=len(timings),
            omitted=tuple(omitted),
        )
        return {
            "symbol": chain.symbol,
            "underlyingPrice": underlying_price,
            **maps,
        }, observation

    async def get_intraday_bars(
        self, symbol: str = "$SPX", days_back: int = 1
    ) -> list[dict]:
        return await self._required_read(
            "minute_history",
            lambda: self._get_intraday_bars(symbol, days_back),
        )

    async def _get_intraday_bars(
        self, symbol: str, days_back: int
    ) -> list[dict]:
        response = await self._client.get_history(
            symbol,
            frequency="minute",
            days_back=days_back,
        )
        allow_stale, max_age_seconds = self._minute_history_freshness(
            response.history
        )
        return self._history_bars(
            response.history,
            symbol,
            operation="intraday-history",
            allow_stale=allow_stale,
            max_age_seconds=max_age_seconds,
        )

    async def get_intraday_bars_for_day(
        self,
        symbol: str,
        day: dt.date,
        *,
        include_extended_hours: bool = True,
    ) -> list[dict]:
        today = _now_eastern().date()
        if day > today:
            raise ValueError("session-history day cannot be in the future")
        sessions = ("regular", "extended") if include_extended_hours else ("regular",)
        responses = await asyncio.gather(
            *(
                self._transient_read(
                    lambda session=session: self._client.get_session_history(
                        symbol,
                        day,
                        session=session,
                    ),
                    cooldown_scope="price_history",
                )
                for session in sessions
            )
        )
        historical = day < today
        session_allowed_flags = (
            frozenset({"early_close"})
            if day in get_us_market_early_closes(day.year)
            else frozenset()
        )
        all_bars: list[dict] = []
        for response in responses:
            history = response.session_history
            if history.date != day or history.session not in sessions:
                raise GatewayMarketDataError(
                    "gateway session-history contract does not match request"
                )
            allow_empty = history.session == "extended"
            if historical:
                allow_stale = True
                max_age_seconds = None
            elif history.candles:
                allow_stale, max_age_seconds = self._minute_history_freshness(
                    history,
                    bar_field="candles",
                )
            else:
                # A symbol can legitimately have no extended-hours candles. The
                # empty-session validator below still requires exactly the bounded
                # no-bars/stale flags and never permits an empty regular session.
                allow_stale = history.session == "extended"
                max_age_seconds = None
            all_bars.extend(
                self._history_bars(
                    history,
                    symbol,
                    operation=f"{history.session}-session-history",
                    allow_empty=allow_empty,
                    bar_field="candles",
                    allow_stale=allow_stale,
                    max_age_seconds=max_age_seconds,
                    allowed_quality_flags=session_allowed_flags,
                )
            )
        by_timestamp: dict[int, dict] = {}
        for bar in all_bars:
            prior = by_timestamp.get(bar["datetime"])
            if prior is not None and prior != bar:
                raise GatewayMarketDataError(
                    "gateway session-history returned conflicting candles"
                )
            by_timestamp[bar["datetime"]] = bar
        candles = [by_timestamp[key] for key in sorted(by_timestamp)]
        if not candles:
            raise GatewayMarketDataError("gateway session-history returned no candles")
        return candles

    @staticmethod
    def _minute_history_freshness(
        history: Any,
        *,
        bar_field: str = "bars",
    ) -> tuple[bool, float]:
        bars = tuple(getattr(history, bar_field))
        if not bars:
            return False, MINUTE_HISTORY_LIVE_MAX_AGE_SECONDS

        now = _now_eastern()
        latest = max(bar.timestamp for bar in bars).astimezone(EASTERN)
        close_at = dt.datetime.combine(
            now.date(),
            market_close_time(now.date()),
            tzinfo=EASTERN,
        )
        latest_close_candidate = close_at - SESSION_CLOSE_BAR_TOLERANCE
        if (
            now >= close_at
            and latest.date() == now.date()
            and latest >= latest_close_candidate
        ):
            seconds_since_close = max(0.0, (now - close_at).total_seconds())
            return True, min(
                MINUTE_HISTORY_POST_CLOSE_MAX_AGE_SECONDS,
                seconds_since_close + SESSION_CLOSE_BAR_TOLERANCE.total_seconds(),
            )

        if now.time() < MARKET_OPEN:
            return False, MINUTE_HISTORY_LIVE_MAX_AGE_SECONDS
        return False, MINUTE_HISTORY_LIVE_MAX_AGE_SECONDS

    async def get_daily_bars(
        self, symbol: str, days_back: int = 10
    ) -> list[dict]:
        response = await self._transient_read(
            lambda: self._client.get_history(
                symbol,
                frequency="daily",
                days_back=days_back,
            ),
            cooldown_scope="price_history",
        )
        return self._history_bars(
            response.history,
            symbol,
            operation="daily-history",
            allow_stale=True,
        )

    @staticmethod
    def _history_bars(
        history: Any,
        symbol: str,
        *,
        operation: str,
        allow_empty: bool = False,
        bar_field: str = "bars",
        allow_stale: bool = False,
        max_age_seconds: float | None = None,
        allowed_quality_flags: frozenset[str] = frozenset(),
    ) -> list[dict]:
        if not _same_symbol(history.symbol, symbol):
            raise GatewayMarketDataError(
                f"gateway {operation} symbol does not match request"
            )
        raw_bars = tuple(getattr(history, bar_field))
        if not raw_bars and allow_empty:
            flags = set(history.data_quality_flags)
            allowed_flags = {"no_bars_returned", *allowed_quality_flags}
            if allow_stale:
                allowed_flags.add("stale")
            if "no_bars_returned" not in flags or flags - allowed_flags:
                raise GatewayMarketDataError(
                    f"gateway {operation} returned invalid empty-session flags"
                )
            if history.stale and not allow_stale:
                raise GatewayMarketDataError(f"gateway {operation} data is stale")
            return []
        _require_usable_observation(
            history,
            operation=operation,
            allow_stale=allow_stale,
            max_age_seconds=max_age_seconds,
            allowed_quality_flags=allowed_quality_flags,
        )
        candles: list[dict] = []
        last_timestamp: int | None = None
        for candle in raw_bars:
            timestamp = int(candle.timestamp.timestamp() * 1000)
            if last_timestamp is not None and timestamp <= last_timestamp:
                raise GatewayMarketDataError(
                    f"gateway {operation} candles are not strictly ordered"
                )
            last_timestamp = timestamp
            open_price = _finite_number(candle.open, positive=True)
            high = _finite_number(candle.high, positive=True)
            low = _finite_number(candle.low, positive=True)
            close = _finite_number(candle.close, positive=True)
            volume = _finite_number(candle.volume)
            if high < max(open_price, low, close) or low > min(open_price, high, close):
                raise GatewayMarketDataError(
                    f"gateway {operation} returned invalid OHLC values"
                )
            if volume < 0:
                raise GatewayMarketDataError(
                    f"gateway {operation} returned negative volume"
                )
            candles.append(
                {
                    "datetime": timestamp,
                    "open": open_price,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                }
            )
        if not candles and not allow_empty:
            raise GatewayMarketDataError(f"gateway {operation} returned no candles")
        return candles


class DirectSchwabMarketDataProvider:
    """Delegate to the current client without owning its lifecycle or changing data."""

    def __init__(self, client: SchwabClientWrapper) -> None:
        self._client = client

    async def get_spot_price(self, symbol: str = "$SPX") -> float:
        return await self._client.get_spot_price(symbol)

    async def get_spot_observed(self, symbol: str = "$SPX") -> SpotObservation:
        """The direct client has no timing metadata."""
        return SpotObservation(price=await self.get_spot_price(symbol), source=DIRECT_SOURCE)

    async def get_option_chain(
        self, symbol: str, expiration: dt.date
    ) -> dict[str, Any]:
        return await self._client.get_option_chain(symbol, expiration)

    async def get_option_chain_observed(
        self, symbol: str, expiration: dt.date
    ) -> tuple[dict[str, Any], ChainObservation]:
        """Extract per-contract quote timestamps from Schwab's direct chain response."""
        chain = await self.get_option_chain(symbol, expiration)
        received_at = dt.datetime.now(dt.timezone.utc)
        exp_str = str(expiration)
        contracts: dict[str, ContractTiming] = {}
        delivered = 0
        latest_event_ts: dt.datetime | None = None

        for map_key in ("callExpDateMap", "putExpDateMap"):
            exp_map = chain.get(map_key) or {}
            for exp_key, strikes in exp_map.items():
                if exp_key.split(":", 1)[0] != exp_str:
                    continue
                for options in (strikes or {}).values():
                    for opt in options or ():
                        delivered += 1
                        sym = opt.get("symbol")
                        qts = opt.get("quoteTimeInLong")
                        if (
                            isinstance(sym, str)
                            and sym
                            and isinstance(qts, (int, float))
                            and not isinstance(qts, bool)
                            and math.isfinite(qts)
                            and qts > 0
                        ):
                            ts_s = qts / 1000.0
                            event_ts = dt.datetime.fromtimestamp(ts_s, tz=dt.timezone.utc)
                            age_s = round(received_at.timestamp() - ts_s, 3)
                            contracts[sym] = ContractTiming(
                                event_timestamp=event_ts,
                                age_seconds=age_s,
                            )
                            if latest_event_ts is None or event_ts > latest_event_ts:
                                latest_event_ts = event_ts

        if delivered == 0:
            return chain, ChainObservation(source=DIRECT_SOURCE)

        chain_age_s = (
            round(received_at.timestamp() - latest_event_ts.timestamp(), 3)
            if latest_event_ts is not None
            else None
        )
        return chain, ChainObservation(
            source=DIRECT_SOURCE,
            event_timestamp=latest_event_ts,
            age_seconds=chain_age_s,
            contracts=contracts,
            contracts_delivered=delivered,
            contracts_kept=delivered,
        )

    async def get_intraday_bars(
        self, symbol: str = "$SPX", days_back: int = 1
    ) -> list[dict]:
        return await self._client.get_intraday_bars(symbol, days_back)

    async def get_intraday_bars_for_day(
        self,
        symbol: str,
        day: dt.date,
        *,
        include_extended_hours: bool = True,
    ) -> list[dict]:
        return await self._client.get_intraday_bars_for_day(
            symbol,
            day,
            include_extended_hours=include_extended_hours,
        )

    async def get_daily_bars(
        self, symbol: str, days_back: int = 10
    ) -> list[dict]:
        return await self._client.get_daily_bars(symbol, days_back)

    async def get_equity_quotes(
        self, symbols: list[str], *, batch_size: int = 150
    ) -> dict[str, dict[str, Any]]:
        return await self._client.get_equity_quotes(symbols, batch_size=batch_size)

    async def get_market_movers(
        self,
        index: str,
        *,
        sort_order: str = "PERCENT_CHANGE_UP",
        frequency: int | None = None,
    ) -> list[dict[str, Any]]:
        return await self._client.get_market_movers(
            index,
            sort_order=sort_order,
            frequency=frequency,
        )
