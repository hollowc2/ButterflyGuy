"""Standalone, DB-free 5-second unconditional SPX 0-DTE quote recorder.

Uses batched ``/marketdata/v1/quotes`` (zero ``get_option_chain`` calls) to record
an unconditional strike band around the active entry/post-entry butterfly range
into append-only JSONL, finalized after the close into verified zstd-9 JSONL plus
a SHA-256 manifest (schema ``spx_subminute_v1``).

Runtime dependencies stay strictly within ButterflyGuy's base image
(``zstandard``, ``schwab-gateway-sdk``, ``structlog``, and stdlib — no ``pyarrow``).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import math
import os
import re
import statistics
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import zstandard

from butterfly_guy.backtest.chain_cache import _append_jsonl_line, _open_text
from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.time_utils import (
    EASTERN,
    is_trading_day,
    market_close_time,
    now_utc,
)
from butterfly_guy.research.fill_aware.models import assert_redacted

log = get_logger(__name__)

SCHEMA_VERSION = "spx_subminute_v1"
MAX_GATEWAY_QUOTE_SYMBOLS = 100
ZSTD_LEVEL = 9
IO_CHUNK = 1 << 20
INDEX_SYMBOLS = ("$SPX", "$VIX")
_SPXW_OCC_RE = re.compile(r"^SPXW  (\d{6})([CP])(\d{8})$")


class RecorderRateLimitError(RuntimeError):
    """Raised when an upstream quote request hits HTTP 429 or gateway cooldown."""


@dataclass(frozen=True)
class RecorderConfig:
    """Configuration for the standalone SPX sub-minute quote recorder."""

    out_dir: Path = Path("data/spx-subminute")
    chain_cache_dir: Path = Path("data/chains")
    underlying: str = "SPX"
    option_root: str = "SPXW"
    interval_seconds: float = 5.0
    degraded_interval_seconds: float = 15.0
    align_offset_seconds: float = 2.0
    sides: Literal["gap", "both"] = "gap"
    max_symbols_per_batch: int = MAX_GATEWAY_QUOTE_SYMBOLS
    recenter_threshold_pts: float = 25.0
    entry_prep_time_et: dt.time = dt.time(9, 59)
    entry_end_time_et: dt.time = dt.time(10, 46)
    backoff_failure_threshold: int = 3
    backoff_cooldown_seconds: float = 300.0
    backoff_recovery_clean_polls: int = 10
    strike_step: int = 5
    spot_range: int = 100
    max_wing_width: int = 65

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0 or self.degraded_interval_seconds < self.interval_seconds:
            raise ValueError("invalid recorder polling intervals")
        if not 3 <= self.max_symbols_per_batch <= MAX_GATEWAY_QUOTE_SYMBOLS:
            raise ValueError(
                f"max_symbols_per_batch must be between 3 and {MAX_GATEWAY_QUOTE_SYMBOLS}"
            )
        if self.sides not in ("gap", "both"):
            raise ValueError(f"sides must be 'gap' or 'both', got {self.sides!r}")


@dataclass(frozen=True)
class QuoteRecord:
    """Normalized single-contract quote captured by a sub-minute batch poll."""

    symbol: str
    strike: float
    option_type: Literal["CALL", "PUT"]
    bid: float | None
    ask: float | None
    mark: float | None
    bid_size: int | None
    ask_size: int | None
    volume: int | None
    event_ts: dt.datetime | None
    age_s: float | None
    stale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "strike": self.strike,
            "option_type": self.option_type,
            "bid": self.bid,
            "ask": self.ask,
            "mark": self.mark,
            "bid_size": self.bid_size,
            "ask_size": self.ask_size,
            "volume": self.volume,
            "event_ts": (
                self.event_ts.astimezone(dt.timezone.utc).isoformat()
                if self.event_ts is not None
                else None
            ),
            "age_s": self.age_s,
            "stale": self.stale,
        }


@dataclass(frozen=True)
class QuoteBatchResult:
    """Combined output of one logical poll across index and option quote batches."""

    request_started_ts: dt.datetime
    receipt_ts: dt.datetime
    transport: str
    spot: float | None
    spot_event_ts: dt.datetime | None
    spot_age_s: float | None
    vix: float | None
    vix_event_ts: dt.datetime | None
    vix_age_s: float | None
    quotes: tuple[QuoteRecord, ...]
    missing_symbols: tuple[str, ...] = ()


class QuoteBatchTransport(Protocol):
    """Read-only quote & bar transport for the sub-minute recorder."""

    transport_name: str

    async def fetch_quotes(
        self,
        option_symbols: Sequence[str],
        *,
        include_indices: bool = True,
    ) -> QuoteBatchResult: ...

    async def get_daily_bars(self, symbol: str, days_back: int = 10) -> list[dict[str, Any]]: ...

    async def get_intraday_bars(self, symbol: str, days_back: int = 1) -> list[dict[str, Any]]: ...

    async def close(self) -> None: ...


# ---------------------------------------------------------------------------
# Symbol parsing, discovery, and unconditional strike-band selection
# ---------------------------------------------------------------------------


def parse_spxw_occ_symbol(
    symbol: str,
) -> tuple[dt.date, Literal["CALL", "PUT"], float] | None:
    """Parse strictly 21-char PM-settled ``SPXW  YYMMDD[C|P]SSSSSSSS`` symbols.

    Rejects AM-settled ``SPX`` contracts and unpadded/malformed strings.
    """
    if len(symbol) != 21:
        return None
    match = _SPXW_OCC_RE.fullmatch(symbol)
    if not match:
        return None
    yymmdd, cp, strike_raw = match.groups()
    try:
        expiration = dt.date(
            2000 + int(yymmdd[0:2]),
            int(yymmdd[2:4]),
            int(yymmdd[4:6]),
        )
    except ValueError:
        return None
    option_type: Literal["CALL", "PUT"] = "CALL" if cp == "C" else "PUT"
    strike = int(strike_raw) / 1000.0
    return expiration, option_type, strike


def format_spxw_occ_symbol(
    expiration: dt.date,
    option_type: Literal["CALL", "PUT"],
    strike: float,
    *,
    root: str = "SPXW",
) -> str:
    """Format a canonical 21-char padded OCC symbol."""
    cp = "C" if option_type == "CALL" else "P"
    return f"{root:<6}{expiration:%y%m%d}{cp}{round(strike * 1000):08d}"


def _journal_candidates_for_day(
    session_date: dt.date,
    chain_cache_dir: Path,
    underlying: str,
) -> list[Path]:
    base = chain_cache_dir / underlying.upper() / f"{session_date.isoformat()}.jsonl"
    return [base, base.with_name(base.name + ".zst")]


def discover_symbols_from_chain_journal(
    session_date: dt.date,
    chain_cache_dir: Path,
    underlying: str = "SPX",
) -> tuple[list[str], float | None]:
    """Read-only scan of the 1-minute collector JSONL for valid 0-DTE SPXW symbols.

    Returns ``(sorted_unique_symbols, latest_spot)`` from the last readable line,
    or ``([], None)`` when no usable snapshot exists yet.
    """
    for path in _journal_candidates_for_day(session_date, chain_cache_dir, underlying):
        if not path.exists():
            continue
        last_snap: dict[str, Any] | None = None
        try:
            with _open_text(path) as handle:
                for raw in handle:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("quotes"):
                        last_snap = parsed
        except (OSError, zstandard.ZstdError, UnicodeDecodeError):
            continue
        if last_snap is None:
            continue
        symbols: set[str] = set()
        for q in last_snap.get("quotes") or ():
            if not isinstance(q, Mapping):
                continue
            sym = q.get("symbol")
            if not isinstance(sym, str):
                continue
            parsed_sym = parse_spxw_occ_symbol(sym)
            if parsed_sym is not None and parsed_sym[0] == session_date:
                symbols.add(sym)
        spot_raw = last_snap.get("spot")
        spot = _opt_finite_float(spot_raw)
        if symbols:
            return sorted(symbols), spot
    return [], None


def synthesize_grid_symbols(
    expiration: dt.date,
    spot: float,
    *,
    sides: Literal["gap", "both"],
    direction: Literal["CALL", "PUT"] | None,
    max_option_symbols: int = MAX_GATEWAY_QUOTE_SYMBOLS - len(INDEX_SYMBOLS),
    strike_step: int = 5,
    root: str = "SPXW",
) -> list[str]:
    """Synthesize a 5-pt SPXW OCC strike band when the 1-min journal is empty."""
    if max_option_symbols <= 0 or not math.isfinite(spot) or spot <= 0:
        return []

    def _side_grid(opt_type: Literal["CALL", "PUT"], count: int) -> list[str]:
        if count <= 0:
            return []
        anchor = spot + 50.0 if opt_type == "CALL" else spot - 50.0
        center_strike = round(anchor / strike_step) * strike_step
        half_low = count // 2
        start = center_strike - half_low * strike_step
        return [
            format_spxw_occ_symbol(expiration, opt_type, float(start + i * strike_step), root=root)
            for i in range(count)
            if start + i * strike_step > 0
        ]

    if sides == "gap" and direction is not None:
        return _side_grid(direction, max_option_symbols)

    call_budget = max_option_symbols // 2
    put_budget = max_option_symbols - call_budget
    return sorted(set(_side_grid("CALL", call_budget)) | set(_side_grid("PUT", put_budget)))


def _rank_closest(
    items: Sequence[tuple[str, float]],
    target: float,
    limit: int,
) -> list[str]:
    if limit <= 0 or not items:
        return []
    ranked = sorted(items, key=lambda pair: (abs(pair[1] - target), pair[1], pair[0]))
    chosen = ranked[:limit]
    chosen.sort(key=lambda pair: (pair[1], pair[0]))
    return [sym for sym, _ in chosen]


def select_unconditional_band_symbols(
    available_symbols: Sequence[str],
    *,
    expiration: dt.date,
    spot: float,
    direction: Literal["CALL", "PUT"] | None,
    sides: Literal["gap", "both"] = "gap",
    max_option_symbols: int = MAX_GATEWAY_QUOTE_SYMBOLS - len(INDEX_SYMBOLS),
    strike_step: int = 5,
    root: str = "SPXW",
) -> tuple[list[str], Literal["gap", "both"], Literal["CALL", "PUT"] | None]:
    """Choose the unconditional entry-window strike band.

    When ``sides == "gap"`` and ``direction`` is ``None`` (missing open/prev_close),
    gracefully falls back to ``"both"`` so no session is silently unrecorded.
    """
    effective_sides: Literal["gap", "both"] = (
        "gap" if sides == "gap" and direction is not None else "both"
    )
    effective_direction: Literal["CALL", "PUT"] | None = (
        direction if effective_sides == "gap" else None
    )

    calls: list[tuple[str, float]] = []
    puts: list[tuple[str, float]] = []
    seen: set[str] = set()
    for sym in available_symbols:
        if sym in seen:
            continue
        parsed = parse_spxw_occ_symbol(sym)
        if parsed is None or parsed[0] != expiration:
            continue
        seen.add(sym)
        _, opt_type, strike = parsed
        if opt_type == "CALL":
            calls.append((sym, strike))
        else:
            puts.append((sym, strike))

    if not calls and not puts:
        synthesized = synthesize_grid_symbols(
            expiration,
            spot,
            sides=effective_sides,
            direction=effective_direction,
            max_option_symbols=max_option_symbols,
            strike_step=strike_step,
            root=root,
        )
        return synthesized, effective_sides, effective_direction

    if effective_sides == "gap" and effective_direction is not None:
        pool = calls if effective_direction == "CALL" else puts
        target = spot + 50.0 if effective_direction == "CALL" else spot - 50.0
        selected = _rank_closest(pool, target, max_option_symbols)
        if not selected:
            selected = synthesize_grid_symbols(
                expiration,
                spot,
                sides="gap",
                direction=effective_direction,
                max_option_symbols=max_option_symbols,
                strike_step=strike_step,
                root=root,
            )
        return selected, effective_sides, effective_direction

    call_budget = max_option_symbols // 2
    put_budget = max_option_symbols - call_budget
    chosen_calls = _rank_closest(calls, spot + 50.0, call_budget)
    chosen_puts = _rank_closest(puts, spot - 50.0, put_budget)
    # Use leftover capacity if one side had fewer contracts than its half-budget.
    remaining = max_option_symbols - (len(chosen_calls) + len(chosen_puts))
    if remaining > 0:
        used = set(chosen_calls) | set(chosen_puts)
        leftover_pool = [(s, k) for s, k in calls + puts if s not in used]
        extra = _rank_closest(leftover_pool, spot, remaining)
        chosen = sorted(used | set(extra))
        return chosen, effective_sides, effective_direction
    return sorted(set(chosen_calls) | set(chosen_puts)), effective_sides, effective_direction


def lock_post_entry_band(
    observed_entry_symbols: Sequence[str],
    *,
    expiration: dt.date,
    entry_spot_min: float,
    entry_spot_max: float,
    direction: Literal["CALL", "PUT"] | None,
    sides: Literal["gap", "both"],
    max_option_symbols: int = MAX_GATEWAY_QUOTE_SYMBOLS - len(INDEX_SYMBOLS),
    spot_range: int = 100,
    max_wing_width: int = 65,
) -> list[str]:
    """Lock the unconditional post-10:45 ET band from the entry-window union."""
    low_bound = entry_spot_min - spot_range - max_wing_width
    high_bound = entry_spot_max + spot_range + max_wing_width
    mid_spot = 0.5 * (entry_spot_min + entry_spot_max)

    calls: list[tuple[str, float]] = []
    puts: list[tuple[str, float]] = []
    seen: set[str] = set()
    for sym in observed_entry_symbols:
        if sym in seen:
            continue
        parsed = parse_spxw_occ_symbol(sym)
        if parsed is None or parsed[0] != expiration:
            continue
        _, opt_type, strike = parsed
        if not (low_bound <= strike <= high_bound):
            continue
        seen.add(sym)
        if opt_type == "CALL":
            calls.append((sym, strike))
        else:
            puts.append((sym, strike))

    if sides == "gap" and direction is not None:
        pool = calls if direction == "CALL" else puts
        target = mid_spot + 50.0 if direction == "CALL" else mid_spot - 50.0
        return _rank_closest(pool, target, max_option_symbols)

    call_budget = max_option_symbols // 2
    put_budget = max_option_symbols - call_budget
    chosen_calls = _rank_closest(calls, mid_spot + 50.0, call_budget)
    chosen_puts = _rank_closest(puts, mid_spot - 50.0, put_budget)
    used = set(chosen_calls) | set(chosen_puts)
    remaining = max_option_symbols - len(used)
    if remaining > 0:
        leftover = [(s, k) for s, k in calls + puts if s not in used]
        used.update(_rank_closest(leftover, mid_spot, remaining))
    return sorted(used)


# ---------------------------------------------------------------------------
# Numeric & timestamp parsing helpers
# ---------------------------------------------------------------------------


def _opt_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _ms_to_utc(value: Any) -> dt.datetime | None:
    num = _opt_finite_float(value)
    if num is None or num <= 0:
        return None
    return dt.datetime.fromtimestamp(num / 1000.0, tz=dt.timezone.utc)


def _chunk_quote_symbols(
    option_symbols: Sequence[str],
    *,
    include_indices: bool,
    max_symbols_per_batch: int,
) -> list[list[str]]:
    deduped = list(dict.fromkeys(option_symbols))
    all_symbols = [*INDEX_SYMBOLS, *deduped] if include_indices else deduped
    if not all_symbols:
        return []
    return [
        all_symbols[i : i + max_symbols_per_batch]
        for i in range(0, len(all_symbols), max_symbols_per_batch)
    ]


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


class GatewayQuoteTransport:
    """Read-only quote/history transport backed by ``schwab_gateway_sdk``."""

    transport_name = "gateway"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        max_symbols_per_batch: int = MAX_GATEWAY_QUOTE_SYMBOLS,
        timeout_seconds: float = 4.0,
        client: Any | None = None,
    ) -> None:
        from schwab_gateway_sdk.client import GatewayMarketDataClient

        self._max_symbols_per_batch = min(max_symbols_per_batch, MAX_GATEWAY_QUOTE_SYMBOLS)
        self._client = client or GatewayMarketDataClient(
            base_url,
            api_key,
            timeout_seconds=timeout_seconds,
        )

    async def fetch_quotes(
        self,
        option_symbols: Sequence[str],
        *,
        include_indices: bool = True,
    ) -> QuoteBatchResult:
        from schwab_gateway_sdk.client import GatewayRateLimitError

        chunks = _chunk_quote_symbols(
            option_symbols,
            include_indices=include_indices,
            max_symbols_per_batch=self._max_symbols_per_batch,
        )
        started = now_utc()
        spot: float | None = None
        spot_event_ts: dt.datetime | None = None
        spot_age_s: float | None = None
        vix: float | None = None
        vix_event_ts: dt.datetime | None = None
        vix_age_s: float | None = None
        records: list[QuoteRecord] = []
        missing: list[str] = []

        for chunk in chunks:
            try:
                response = await self._client.get_available_quotes(chunk)
            except GatewayRateLimitError as exc:
                raise RecorderRateLimitError(str(exc)) from exc
            missing.extend(getattr(response, "missing_symbols", ()) or ())
            for item in getattr(response, "quotes", ()) or ():
                sym = str(item.symbol)
                if sym in ("$SPX", "SPX"):
                    val = item.last if item.last is not None else (
                        item.mark if item.mark is not None else item.close
                    )
                    spot = _opt_finite_float(val)
                    spot_event_ts = item.event_timestamp
                    spot_age_s = _opt_finite_float(item.age_seconds)
                    continue
                if sym in ("$VIX", "VIX"):
                    val = item.last if item.last is not None else (
                        item.mark if item.mark is not None else item.close
                    )
                    vix = _opt_finite_float(val)
                    vix_event_ts = item.event_timestamp
                    vix_age_s = _opt_finite_float(item.age_seconds)
                    continue
                parsed = parse_spxw_occ_symbol(sym)
                if parsed is None:
                    continue
                _, opt_type, strike = parsed
                bid = _opt_finite_float(item.bid)
                ask = _opt_finite_float(item.ask)
                mark = _opt_finite_float(item.mark)
                if mark is None and bid is not None and ask is not None:
                    mark = round(0.5 * (bid + ask), 4)
                records.append(
                    QuoteRecord(
                        symbol=sym,
                        strike=strike,
                        option_type=opt_type,
                        bid=bid,
                        ask=ask,
                        mark=mark,
                        bid_size=_opt_int(item.bid_size),
                        ask_size=_opt_int(item.ask_size),
                        volume=_opt_int(item.volume),
                        event_ts=item.event_timestamp,
                        age_s=_opt_finite_float(item.age_seconds),
                        stale=bool(item.stale),
                    )
                )

        receipt = now_utc()
        records.sort(key=lambda r: (r.option_type, r.strike, r.symbol))
        return QuoteBatchResult(
            request_started_ts=started,
            receipt_ts=receipt,
            transport=self.transport_name,
            spot=spot,
            spot_event_ts=spot_event_ts,
            spot_age_s=spot_age_s,
            vix=vix,
            vix_event_ts=vix_event_ts,
            vix_age_s=vix_age_s,
            quotes=tuple(records),
            missing_symbols=tuple(dict.fromkeys(missing)),
        )

    async def get_daily_bars(self, symbol: str, days_back: int = 10) -> list[dict[str, Any]]:
        response = await self._client.get_history(symbol, frequency="daily", days_back=days_back)
        return [
            {
                "datetime": int(bar.timestamp.timestamp() * 1000),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": int(bar.volume),
            }
            for bar in response.history.bars
        ]

    async def get_intraday_bars(self, symbol: str, days_back: int = 1) -> list[dict[str, Any]]:
        response = await self._client.get_history(symbol, frequency="minute", days_back=days_back)
        return [
            {
                "datetime": int(bar.timestamp.timestamp() * 1000),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": int(bar.volume),
            }
            for bar in response.history.bars
        ]

    async def close(self) -> None:
        close_fn = getattr(self._client, "aclose", None) or getattr(self._client, "close", None)
        if close_fn is not None:
            result = close_fn()
            if asyncio.iscoroutine(result):
                await result


class DirectQuoteTransport:
    """Single-attempt read-only direct Schwab quote transport (no retry storms)."""

    transport_name = "direct"

    def __init__(
        self,
        schwab_wrapper: Any,
        *,
        max_symbols_per_batch: int = MAX_GATEWAY_QUOTE_SYMBOLS,
    ) -> None:
        self._schwab = schwab_wrapper
        self._max_symbols_per_batch = max_symbols_per_batch

    async def fetch_quotes(
        self,
        option_symbols: Sequence[str],
        *,
        include_indices: bool = True,
    ) -> QuoteBatchResult:
        chunks = _chunk_quote_symbols(
            option_symbols,
            include_indices=include_indices,
            max_symbols_per_batch=self._max_symbols_per_batch,
        )
        started = now_utc()
        fields = [self._schwab.client.Quote.Fields.QUOTE]
        spot: float | None = None
        spot_event_ts: dt.datetime | None = None
        spot_age_s: float | None = None
        vix: float | None = None
        vix_event_ts: dt.datetime | None = None
        vix_age_s: float | None = None
        records: list[QuoteRecord] = []
        seen: set[str] = set()
        requested_all: list[str] = []

        for chunk in chunks:
            requested_all.extend(chunk)
            resp = await self._schwab.client.get_quotes(chunk, fields=fields)
            if resp.status_code == 429:
                raise RecorderRateLimitError("HTTP 429 rate limited on direct get_quotes")
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, Mapping):
                continue
            now_snap = now_utc()
            for raw_sym, entry in payload.items():
                if not isinstance(entry, Mapping):
                    continue
                q = entry.get("quote", entry)
                if not isinstance(q, Mapping):
                    continue
                sym = str(raw_sym)
                seen.add(sym)
                event_ts = _ms_to_utc(
                    q.get("quoteTime")
                    if q.get("quoteTime") is not None
                    else q.get("quoteTimeInLong")
                )
                age_s = (
                    round(now_snap.timestamp() - event_ts.timestamp(), 3)
                    if event_ts is not None
                    else None
                )
                if sym in ("$SPX", "SPX"):
                    spot = _opt_finite_float(
                        q.get("lastPrice") or q.get("mark") or q.get("closePrice")
                    )
                    spot_event_ts = event_ts
                    spot_age_s = age_s
                    continue
                if sym in ("$VIX", "VIX"):
                    vix = _opt_finite_float(
                        q.get("lastPrice") or q.get("mark") or q.get("closePrice")
                    )
                    vix_event_ts = event_ts
                    vix_age_s = age_s
                    continue
                parsed = parse_spxw_occ_symbol(sym)
                if parsed is None:
                    continue
                _, opt_type, strike = parsed
                bid = _opt_finite_float(q.get("bidPrice") if "bidPrice" in q else q.get("bid"))
                ask = _opt_finite_float(q.get("askPrice") if "askPrice" in q else q.get("ask"))
                mark = _opt_finite_float(q.get("mark"))
                if mark is None and bid is not None and ask is not None:
                    mark = round(0.5 * (bid + ask), 4)
                records.append(
                    QuoteRecord(
                        symbol=sym,
                        strike=strike,
                        option_type=opt_type,
                        bid=bid,
                        ask=ask,
                        mark=mark,
                        bid_size=_opt_int(q.get("bidSize")),
                        ask_size=_opt_int(q.get("askSize")),
                        volume=_opt_int(q.get("totalVolume")),
                        event_ts=event_ts,
                        age_s=age_s,
                        stale=False,
                    )
                )

        receipt = now_utc()
        missing = tuple(dict.fromkeys(sym for sym in requested_all if sym not in seen))
        records.sort(key=lambda r: (r.option_type, r.strike, r.symbol))
        return QuoteBatchResult(
            request_started_ts=started,
            receipt_ts=receipt,
            transport=self.transport_name,
            spot=spot,
            spot_event_ts=spot_event_ts,
            spot_age_s=spot_age_s,
            vix=vix,
            vix_event_ts=vix_event_ts,
            vix_age_s=vix_age_s,
            quotes=tuple(records),
            missing_symbols=missing,
        )

    async def get_daily_bars(self, symbol: str, days_back: int = 10) -> list[dict[str, Any]]:
        return await self._schwab.get_daily_bars(symbol, days_back=days_back)

    async def get_intraday_bars(self, symbol: str, days_back: int = 1) -> list[dict[str, Any]]:
        return await self._schwab.get_intraday_bars(symbol, days_back=days_back)

    async def close(self) -> None:
        await self._schwab.close()


# ---------------------------------------------------------------------------
# Adaptive circuit breaker
# ---------------------------------------------------------------------------


@dataclass
class CircuitBreaker:
    """Degrades polling cadence on rate limits or consecutive failures."""

    normal_interval_s: float = 5.0
    degraded_interval_s: float = 15.0
    failure_threshold: int = 3
    cooldown_s: float = 300.0
    recovery_clean_polls: int = 10
    consecutive_failures: int = 0
    degraded: bool = False
    degraded_until: float = 0.0
    clean_streak: int = 0
    degraded_transitions: int = 0
    dropped_ticks: int = 0

    def record_failure(self, now_mono: float, *, is_rate_limit: bool = False) -> None:
        self.consecutive_failures += 1
        self.dropped_ticks += 1
        self.clean_streak = 0
        if is_rate_limit or self.consecutive_failures >= self.failure_threshold:
            if not self.degraded:
                self.degraded_transitions += 1
            self.degraded = True
            self.degraded_until = max(self.degraded_until, now_mono + self.cooldown_s)

    def record_success(self, now_mono: float) -> None:
        self.consecutive_failures = 0
        if self.degraded:
            self.clean_streak += 1
            if now_mono >= self.degraded_until and self.clean_streak >= self.recovery_clean_polls:
                self.degraded = False
                self.clean_streak = 0

    def current_interval(self, now_mono: float) -> float:
        return self.degraded_interval_s if self.degraded else self.normal_interval_s


# ---------------------------------------------------------------------------
# Paths, EOD compression, manifest, and read-only probe
# ---------------------------------------------------------------------------


def journal_path(session_date: dt.date, out_dir: Path) -> Path:
    return Path(out_dir) / f"{session_date.isoformat()}.jsonl"


def compressed_journal_path(session_date: dt.date, out_dir: Path) -> Path:
    return Path(out_dir) / f"{session_date.isoformat()}.jsonl.zst"


def manifest_path(session_date: dt.date, out_dir: Path) -> Path:
    return Path(out_dir) / f"{session_date.isoformat()}.manifest.json"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(IO_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _zst_decompressed_sha256(path: Path) -> str:
    decompressor = zstandard.ZstdDecompressor().decompressobj()
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(IO_CHUNK), b""):
            digest.update(decompressor.decompress(chunk))
    if not decompressor.eof:
        raise zstandard.ZstdError(f"{path}: truncated zstd frame")
    return digest.hexdigest()


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _summarize_ticks(plain_path: Path) -> dict[str, Any]:
    tick_count = 0
    first_receipt: str | None = None
    last_receipt: str | None = None
    unique_symbols: set[str] = set()
    entry_ticks = 0
    post_entry_ticks = 0
    latencies_ms: list[float] = []
    missing_events = 0
    truncated_lines = 0

    with plain_path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                tick = json.loads(line)
            except json.JSONDecodeError:
                truncated_lines += 1
                continue
            tick_count += 1
            rec = tick.get("receipt_ts")
            if rec:
                if first_receipt is None:
                    first_receipt = str(rec)
                last_receipt = str(rec)
            if tick.get("phase") == "entry":
                entry_ticks += 1
            else:
                post_entry_ticks += 1
            for q in tick.get("quotes") or ():
                sym = q.get("symbol")
                if sym:
                    unique_symbols.add(str(sym))
            missing_events += len(tick.get("missing_symbols") or ())
            started_s = tick.get("request_started_ts")
            if started_s and rec:
                try:
                    t0 = dt.datetime.fromisoformat(str(started_s))
                    t1 = dt.datetime.fromisoformat(str(rec))
                    latencies_ms.append(max(0.0, (t1 - t0).total_seconds() * 1000.0))
                except ValueError:
                    pass

    latencies_ms.sort()
    p50 = round(statistics.median(latencies_ms), 2) if latencies_ms else None
    p95 = (
        round(latencies_ms[min(len(latencies_ms) - 1, int(0.95 * len(latencies_ms)))], 2)
        if latencies_ms
        else None
    )
    return {
        "tick_count": tick_count,
        "first_receipt_ts": first_receipt,
        "last_receipt_ts": last_receipt,
        "unique_symbols": len(unique_symbols),
        "entry_window_ticks": entry_ticks,
        "post_entry_ticks": post_entry_ticks,
        "latency_ms_p50": p50,
        "latency_ms_p95": p95,
        "missing_symbol_events": missing_events,
        "truncated_lines_skipped": truncated_lines,
    }


def finalize_session(
    session_date: dt.date,
    out_dir: Path,
    *,
    metadata: Mapping[str, Any] | None = None,
    remove_plain: bool = True,
) -> Path:
    """Compress ``YYYY-MM-DD.jsonl`` to verified zstd-9 and write its manifest."""
    plain = journal_path(session_date, out_dir)
    if not plain.exists():
        raise FileNotFoundError(f"session journal not found: {plain}")
    stats = _summarize_ticks(plain)
    uncompressed_bytes = plain.stat().st_size
    uncompressed_sha = _file_sha256(plain)

    target = compressed_journal_path(session_date, out_dir)
    tmp = target.with_name(target.name + ".tmp")
    compressor = zstandard.ZstdCompressor(level=ZSTD_LEVEL, write_checksum=True)
    with plain.open("rb") as src, tmp.open("wb") as dst:
        with compressor.stream_writer(dst, closefd=False) as writer:
            for chunk in iter(lambda: src.read(IO_CHUNK), b""):
                writer.write(chunk)
        dst.flush()
        os.fsync(dst.fileno())

    if _zst_decompressed_sha256(tmp) != uncompressed_sha:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"zstd round-trip SHA-256 mismatch for {plain}")

    tmp.replace(target)
    _fsync_dir(target.parent)
    compressed_bytes = target.stat().st_size
    compressed_sha = _file_sha256(target)

    manifest_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "session_key": session_date.isoformat(),
        "finalized_at_utc": now_utc().isoformat(),
        "journal_file": target.name,
        "uncompressed_bytes": uncompressed_bytes,
        "compressed_bytes": compressed_bytes,
        "uncompressed_sha256": uncompressed_sha,
        "compressed_sha256": compressed_sha,
        **stats,
        **dict(metadata or {}),
    }
    manifest_text = json.dumps(manifest_payload, indent=2, sort_keys=True, default=str) + "\n"
    assert_redacted(manifest_text, context="spx_subminute_manifest")
    m_path = manifest_path(session_date, out_dir)
    m_tmp = m_path.with_name(m_path.name + ".tmp")
    m_tmp.write_text(manifest_text, encoding="utf-8")
    m_tmp.replace(m_path)
    _fsync_dir(m_path.parent)

    if remove_plain:
        plain.unlink()
    return m_path


def _latest_spot_from_recent_journal(
    chain_cache_dir: Path,
    underlying: str = "SPX",
) -> float | None:
    """Best-effort latest spot from the most recent collector journal for off-hours probes."""
    u_dir = chain_cache_dir / underlying.upper()
    if not u_dir.is_dir():
        return None
    candidates = sorted(
        (
            p
            for p in u_dir.iterdir()
            if p.is_file() and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.jsonl(\.zst)?", p.name)
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    for path in candidates[:5]:
        last_spot: float | None = None
        try:
            with _open_text(path) as handle:
                for raw in handle:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    spot_val = (
                        _opt_finite_float(parsed.get("spot"))
                        if isinstance(parsed, dict)
                        else None
                    )
                    if spot_val is not None:
                        last_spot = spot_val
        except (OSError, zstandard.ZstdError, UnicodeDecodeError):
            continue
        if last_spot is not None:
            return last_spot
    return None


async def run_probe(
    transport: QuoteBatchTransport,
    *,
    session_date: dt.date,
    chain_cache_dir: Path,
    sizes: Sequence[int] = (50, 100),
    spot_fallback: float | None = None,
) -> dict[str, Any]:
    """Single-shot read-only probe measuring batch size, latency, and field coverage."""
    available, discovered_spot = discover_symbols_from_chain_journal(
        session_date, chain_cache_dir
    )
    if discovered_spot is not None:
        spot = discovered_spot
        spot_source = "session_journal"
    elif spot_fallback is not None:
        spot = spot_fallback
        spot_source = "explicit_fallback"
    else:
        recent_spot = _latest_spot_from_recent_journal(chain_cache_dir)
        if recent_spot is not None:
            spot = recent_spot
            spot_source = "recent_journal"
        else:
            spot = 7000.0
            spot_source = "default_fallback"
    results: list[dict[str, Any]] = []
    for size in sizes:
        opt_budget = max(1, min(size, MAX_GATEWAY_QUOTE_SYMBOLS) - len(INDEX_SYMBOLS))
        symbols, eff_sides, _ = select_unconditional_band_symbols(
            available,
            expiration=session_date,
            spot=spot,
            direction="CALL",
            sides="gap",
            max_option_symbols=opt_budget,
        )
        batch = await transport.fetch_quotes(symbols, include_indices=True)
        latency_ms = round(
            max(0.0, (batch.receipt_ts - batch.request_started_ts).total_seconds() * 1000.0),
            2,
        )
        event_ts_count = sum(1 for q in batch.quotes if q.event_ts is not None)
        sample = batch.quotes[0].to_dict() if batch.quotes else None
        results.append(
            {
                "requested_total": len(symbols) + len(INDEX_SYMBOLS),
                "requested_options": len(symbols),
                "sides": eff_sides,
                "returned_options": len(batch.quotes),
                "missing_count": len(batch.missing_symbols),
                "has_spx": batch.spot is not None,
                "has_vix": batch.vix is not None,
                "latency_ms": latency_ms,
                "event_ts_present_count": event_ts_count,
                "event_ts_share": (
                    round(event_ts_count / len(batch.quotes), 4) if batch.quotes else 0.0
                ),
                "sample_quote": sample,
            }
        )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "transport": transport.transport_name,
        "session_date": session_date.isoformat(),
        "symbol_source": "chain_journal" if available else "synthesized_grid",
        "spot_used": spot,
        "spot_source": spot_source,
        "probes": results,
    }
    assert_redacted(json.dumps(payload, default=str), context="spx_subminute_probe")
    return payload


# ---------------------------------------------------------------------------
# Session runner
# ---------------------------------------------------------------------------


def _next_aligned_tick(now: dt.datetime, interval_s: float, offset_s: float) -> dt.datetime:
    epoch = now.timestamp()
    shifted = epoch - offset_s
    next_slot = (math.floor(shifted / interval_s) + 1) * interval_s + offset_s
    return dt.datetime.fromtimestamp(next_slot, tz=dt.timezone.utc)


def _direction_from_gap(
    daily_open: float | None,
    prev_close: float | None,
) -> Literal["CALL", "PUT"] | None:
    if daily_open is None or prev_close is None or prev_close <= 0:
        return None
    return "CALL" if daily_open >= prev_close else "PUT"


@dataclass
class SpxSubminuteRecorder:
    """Runs unconditional sub-minute SPX quote collection for one or more sessions."""

    config: RecorderConfig
    transport: QuoteBatchTransport
    _now: Callable[[], dt.datetime] = field(default=now_utc)
    _monotonic: Callable[[], float] = field(default=time.monotonic)
    _sleep: Callable[[float], Awaitable[Any]] = field(default=asyncio.sleep)

    async def _resolve_session_reference(
        self, session_date: dt.date
    ) -> tuple[list[list[Any]], float | None, float | None]:
        prev_bars: list[list[Any]] = []
        prev_close: float | None = None
        daily_open: float | None = None
        try:
            candles = await self.transport.get_daily_bars("$SPX", days_back=10)
            for c in candles:
                if c.get("close") is None:
                    continue
                d = dt.datetime.fromtimestamp(c["datetime"] / 1000.0, tz=dt.timezone.utc).date()
                if d < session_date:
                    prev_bars.append([d.isoformat(), float(c["close"])])
            prev_bars.sort(key=lambda pair: pair[0])
            if prev_bars:
                prev_close = float(prev_bars[-1][1])
        except Exception as exc:
            log.warning("subminute_prev_close_fetch_failed", error=str(exc))

        try:
            bars = await self.transport.get_intraday_bars("$SPX", days_back=1)
            for b in bars:
                ts_et = dt.datetime.fromtimestamp(b["datetime"] / 1000.0, tz=dt.timezone.utc)
                ts_et = ts_et.astimezone(EASTERN)
                if ts_et.date() == session_date and ts_et.time() >= dt.time(9, 30):
                    if b.get("open") is not None:
                        daily_open = float(b["open"])
                        break
        except Exception as exc:
            log.warning("subminute_daily_open_fetch_failed", error=str(exc))

        return prev_bars, prev_close, daily_open

    async def _fetch_official_close(self, session_date: dt.date) -> float | None:
        try:
            candles = await self.transport.get_daily_bars("$SPX", days_back=5)
            for c in candles:
                d = dt.datetime.fromtimestamp(c["datetime"] / 1000.0, tz=dt.timezone.utc).date()
                if d == session_date and c.get("close") is not None:
                    return float(c["close"])
        except Exception as exc:
            log.warning("subminute_official_close_fetch_failed", error=str(exc))
        return None

    async def record_session(
        self,
        session_date: dt.date,
        *,
        stop_event: asyncio.Event | None = None,
        max_polls: int | None = None,
    ) -> Path | None:
        """Record one trading session from ``entry_prep_time_et`` to scheduled close."""
        if not is_trading_day(session_date):
            log.info("subminute_non_trading_day", session_date=session_date.isoformat())
            return None

        cfg = self.config
        close_et = market_close_time(session_date)
        start_utc = dt.datetime.combine(
            session_date, cfg.entry_prep_time_et, tzinfo=EASTERN
        ).astimezone(dt.timezone.utc)
        entry_end_utc = dt.datetime.combine(
            session_date, cfg.entry_end_time_et, tzinfo=EASTERN
        ).astimezone(dt.timezone.utc)
        close_utc = dt.datetime.combine(
            session_date, close_et, tzinfo=EASTERN
        ).astimezone(dt.timezone.utc)

        breaker = CircuitBreaker(
            normal_interval_s=cfg.interval_seconds,
            degraded_interval_s=cfg.degraded_interval_seconds,
            failure_threshold=cfg.backoff_failure_threshold,
            cooldown_s=cfg.backoff_cooldown_seconds,
            recovery_clean_polls=cfg.backoff_recovery_clean_polls,
        )

        # Wait until prep window if started early.
        while self._now() < start_utc:
            if stop_event is not None and stop_event.is_set():
                return None
            wait_s = min(30.0, max(0.05, (start_utc - self._now()).total_seconds()))
            await self._sleep(wait_s)

        prev_bars, prev_close, daily_open = await self._resolve_session_reference(session_date)
        gap_direction = _direction_from_gap(daily_open, prev_close)
        opt_budget = cfg.max_symbols_per_batch - len(INDEX_SYMBOLS)

        active_symbols: list[str] = []
        anchor_spot: float | None = None
        effective_sides: Literal["gap", "both"] = (
            "gap" if cfg.sides == "gap" and gap_direction is not None else "both"
        )
        effective_direction: Literal["CALL", "PUT"] | None = (
            gap_direction if effective_sides == "gap" else None
        )
        observed_entry_symbols: set[str] = set()
        entry_spot_min: float | None = None
        entry_spot_max: float | None = None
        post_entry_locked = False
        polls_done = 0
        out_path = journal_path(session_date, cfg.out_dir)

        log.info(
            "subminute_session_starting",
            session_date=session_date.isoformat(),
            transport=self.transport.transport_name,
            sides=effective_sides,
            direction=effective_direction,
            close_et=close_et.isoformat(),
        )

        while self._now() <= close_utc:
            if stop_event is not None and stop_event.is_set():
                break
            if max_polls is not None and polls_done >= max_polls:
                break

            now = self._now()
            interval = breaker.current_interval(self._monotonic())
            scheduled = _next_aligned_tick(now, interval, cfg.align_offset_seconds)
            if scheduled > close_utc and polls_done > 0:
                break
            sleep_s = max(0.0, (scheduled - now).total_seconds())
            if sleep_s > 0:
                await self._sleep(sleep_s)
            if stop_event is not None and stop_event.is_set():
                break

            tick_now = self._now()
            in_entry = tick_now <= entry_end_utc
            phase = "entry" if in_entry else "post_entry"

            # Symbol discovery / recentering / post-entry lock
            if in_entry:
                if not active_symbols or (
                    anchor_spot is not None
                    and entry_spot_max is not None
                    and (
                        abs((entry_spot_max) - anchor_spot) >= cfg.recenter_threshold_pts
                        or (
                            entry_spot_min is not None
                            and abs(entry_spot_min - anchor_spot) >= cfg.recenter_threshold_pts
                        )
                    )
                ):
                    avail, disc_spot = discover_symbols_from_chain_journal(
                        session_date, cfg.chain_cache_dir, cfg.underlying
                    )
                    ref_spot = (
                        disc_spot
                        or entry_spot_max
                        or daily_open
                        or prev_close
                        or 7000.0
                    )
                    active_symbols, effective_sides, effective_direction = (
                        select_unconditional_band_symbols(
                            avail,
                            expiration=session_date,
                            spot=ref_spot,
                            direction=gap_direction,
                            sides=cfg.sides,
                            max_option_symbols=opt_budget,
                            strike_step=cfg.strike_step,
                            root=cfg.option_root,
                        )
                    )
                    anchor_spot = ref_spot
            elif not post_entry_locked:
                post_entry_locked = True
                spot_lo = entry_spot_min if entry_spot_min is not None else (anchor_spot or 7000.0)
                spot_hi = entry_spot_max if entry_spot_max is not None else spot_lo
                if observed_entry_symbols:
                    active_symbols = lock_post_entry_band(
                        sorted(observed_entry_symbols),
                        expiration=session_date,
                        entry_spot_min=spot_lo,
                        entry_spot_max=spot_hi,
                        direction=effective_direction,
                        sides=effective_sides,
                        max_option_symbols=opt_budget,
                        spot_range=cfg.spot_range,
                        max_wing_width=cfg.max_wing_width,
                    )

            try:
                batch = await self.transport.fetch_quotes(active_symbols, include_indices=True)
                breaker.record_success(self._monotonic())
            except RecorderRateLimitError as exc:
                breaker.record_failure(self._monotonic(), is_rate_limit=True)
                log.warning(
                    "subminute_rate_limited",
                    error=str(exc),
                    degraded_interval_s=breaker.current_interval(self._monotonic()),
                )
                continue
            except Exception as exc:
                breaker.record_failure(self._monotonic(), is_rate_limit=False)
                log.warning(
                    "subminute_poll_failed",
                    error=str(exc),
                    consecutive_failures=breaker.consecutive_failures,
                    degraded_interval_s=breaker.current_interval(self._monotonic()),
                )
                continue

            polls_done += 1
            if batch.spot is not None:
                if in_entry:
                    entry_spot_min = (
                        batch.spot if entry_spot_min is None else min(entry_spot_min, batch.spot)
                    )
                    entry_spot_max = (
                        batch.spot if entry_spot_max is None else max(entry_spot_max, batch.spot)
                    )
                if anchor_spot is None:
                    anchor_spot = batch.spot
            if in_entry:
                observed_entry_symbols.update(q.symbol for q in batch.quotes)

            tick_payload = {
                "schema_version": SCHEMA_VERSION,
                "session_key": session_date.isoformat(),
                "phase": phase,
                "scheduled_ts": scheduled.isoformat(),
                "request_started_ts": batch.request_started_ts.isoformat(),
                "receipt_ts": batch.receipt_ts.isoformat(),
                "transport": batch.transport,
                "band_sides": effective_sides,
                "band_direction": effective_direction,
                "spot": batch.spot,
                "spot_event_ts": (
                    batch.spot_event_ts.isoformat() if batch.spot_event_ts is not None else None
                ),
                "spot_age_s": batch.spot_age_s,
                "vix": batch.vix,
                "vix_event_ts": (
                    batch.vix_event_ts.isoformat() if batch.vix_event_ts is not None else None
                ),
                "vix_age_s": batch.vix_age_s,
                "missing_symbols": list(batch.missing_symbols),
                "quotes": [q.to_dict() for q in batch.quotes],
            }
            await asyncio.to_thread(_append_jsonl_line, out_path, json.dumps(tick_payload))

        if not out_path.exists():
            return None

        official_close = await self._fetch_official_close(session_date)
        metadata = {
            "transport": self.transport.transport_name,
            "interval_seconds": cfg.interval_seconds,
            "degraded_interval_seconds": cfg.degraded_interval_seconds,
            "align_offset_seconds": cfg.align_offset_seconds,
            "band_sides": effective_sides,
            "band_direction": effective_direction,
            "daily_open": daily_open,
            "prev_close_bars": prev_bars,
            "official_close": official_close,
            "dropped_ticks": breaker.dropped_ticks,
            "degraded_transitions": breaker.degraded_transitions,
            "market_close_et": close_et.isoformat(),
        }
        return await asyncio.to_thread(
            finalize_session,
            session_date,
            cfg.out_dir,
            metadata=metadata,
            remove_plain=True,
        )
