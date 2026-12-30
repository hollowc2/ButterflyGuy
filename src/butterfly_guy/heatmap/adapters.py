"""Pluggable read-only data adapters for the SPX Butterfly Fly-Surface Heatmap."""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import io
import json
import logging
import math
import os
import re
import threading
import time
from abc import ABC, abstractmethod
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from butterfly_guy.core.time_utils import EASTERN, MARKET_OPEN
from butterfly_guy.data.chain_utils import select_pm_settled_rows
from butterfly_guy.data.schemas import OptionQuote
from butterfly_guy.heatmap.models import (
    ChainSnapshot,
    SessionSummary,
    SessionTimeline,
    TimelineFrame,
    format_expiration_label,
)

logger = logging.getLogger(__name__)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VIX_SYMBOLS: tuple[str, str] = ("$VIX", "VIX")
_REPO_ROOT = Path(__file__).resolve().parents[3]
_MAX_LIVE_CACHE = 16
_MAX_EXP_CACHE = 32
_MAX_TIMELINE_CACHE = 32
_MAX_SNAPSHOT_CACHE = 64
_VIX_MAX_AGE = dt.timedelta(minutes=30)
_ADMISSION_CAP = 4
_ADMISSION_WAIT_SECONDS = 0.5
_DB_PING_TIMEOUT_SECONDS = 3.0
_LIVE_SESSION_CACHE_TTL = 30.0
_HISTORICAL_SESSION_CACHE_TTL = 600.0


class SessionNotFoundError(LookupError):
    """Raised when a requested session date or expiration is unavailable."""


class AdapterUnavailableError(RuntimeError):
    """Raised when an adapter cannot fulfill a request or is unconfigured."""


def _ensure_utc(ts: dt.datetime) -> dt.datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=dt.timezone.utc)
    return ts.astimezone(dt.timezone.utc)


def _parse_iso_ts(value: str | dt.datetime) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return _ensure_utc(value)
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    return _ensure_utc(dt.datetime.fromisoformat(text))


def _coerce_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        text = value.strip()[:10]
        if _DATE_RE.match(text):
            try:
                return dt.date.fromisoformat(text)
            except ValueError:
                return None
    return None


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_float(value: Any, default: float = 0.0) -> float:
    num = _finite_float(value)
    return num if num is not None else default


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return int(num) if math.isfinite(num) else default


def _normalize_option_type(raw: Any) -> Literal["CALL", "PUT"] | None:
    text = str(raw or "").strip().upper()
    if text in ("CALL", "C"):
        return "CALL"
    if text in ("PUT", "P"):
        return "PUT"
    return None


def _format_occ_symbol(
    underlying: str,
    expiration: dt.date,
    option_type: Literal["CALL", "PUT"],
    strike: float,
) -> str:
    root = "SPXW" if underlying.upper() == "SPX" else underlying.upper().lstrip("$")
    cp = "C" if option_type == "CALL" else "P"
    return f"{root:<6}{expiration:%y%m%d}{cp}{round(strike * 1000):08d}"


def _canonical_chain_symbol(underlying: str) -> str:
    clean = underlying.strip().upper().removeprefix("$")
    if clean in ("SPX", "NDX", "VIX", "RUT"):
        return f"${clean}"
    return clean


def _minutes_from_open(ts_utc: dt.datetime, session_date: dt.date) -> float:
    ts_et = ts_utc.astimezone(EASTERN)
    open_dt = dt.datetime.combine(session_date, MARKET_OPEN, tzinfo=EASTERN)
    return round((ts_et - open_dt).total_seconds() / 60.0, 4)


def _format_time_et(ts_utc: dt.datetime) -> str:
    return ts_utc.astimezone(EASTERN).strftime("%H:%M:%S")


def _session_utc_bounds(session_date: dt.date) -> tuple[dt.datetime, dt.datetime]:
    start_et = dt.datetime.combine(session_date, dt.time(0, 0), tzinfo=EASTERN)
    end_et = start_et + dt.timedelta(days=1)
    return start_et.astimezone(dt.timezone.utc), end_et.astimezone(dt.timezone.utc)


def _compute_timeline_extremes(
    frames: Sequence[TimelineFrame],
    open_spot_override: float | None = None,
) -> tuple[float | None, float | None, int | None, float | None, int | None, float | None]:
    if not frames:
        return open_spot_override, None, None, None, None, None
    open_spot = open_spot_override if open_spot_override is not None else frames[0].spot
    high_idx = 0
    low_idx = 0
    high_spot = frames[0].spot
    low_spot = frames[0].spot
    for frame in frames[1:]:
        if frame.spot > high_spot:
            high_spot = frame.spot
            high_idx = frame.idx
        if frame.spot < low_spot:
            low_spot = frame.spot
            low_idx = frame.idx
    close_spot = frames[-1].spot
    return open_spot, high_spot, high_idx, low_spot, low_idx, close_spot


def _asof_lookup_pair(
    sorted_keys: Sequence[Any],
    values: Sequence[float],
    target: Any,
) -> tuple[float | None, Any | None]:
    if not sorted_keys:
        return None, None
    pos = bisect_right(sorted_keys, target) - 1
    if pos < 0:
        return None, None
    return values[pos], sorted_keys[pos]


def _lru_put(cache: OrderedDict[Any, Any], key: Any, value: Any, max_size: int) -> None:
    if max_size <= 0:
        return
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


def _lru_get_lock(
    locks: OrderedDict[Any, asyncio.Lock],
    key: Any,
    max_size: int,
) -> asyncio.Lock:
    lock = locks.get(key)
    if lock is not None:
        locks.move_to_end(key)
        return lock
    lock = asyncio.Lock()
    locks[key] = lock
    locks.move_to_end(key)
    if len(locks) > max_size:
        for old_key in list(locks.keys()):
            if old_key != key and not locks[old_key].locked():
                del locks[old_key]
                if len(locks) <= max_size:
                    break
    return lock


class HeatmapAdapter(ABC):
    """Abstract read-only adapter supplying normalized chain timelines and snapshots."""

    name: str
    label: str
    supports_live: bool = False

    @abstractmethod
    async def list_sessions(self, underlying: str = "SPX") -> list[SessionSummary]:
        """Return available sessions sorted newest-first."""

    @abstractmethod
    async def get_timeline(
        self,
        session_date: dt.date,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> SessionTimeline:
        """Return scrubber timeline metadata and available expirations for a session."""

    @abstractmethod
    async def get_snapshot(
        self,
        session_date: dt.date,
        idx: int,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        """Return the normalized option chain snapshot at timeline index *idx*."""

    async def get_live_snapshot(
        self,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        """Return the latest live option chain snapshot if supported."""
        raise AdapterUnavailableError(f"Adapter {self.name!r} does not support live snapshots")

    async def close(self) -> None:
        """Release any held resources (pools, HTTP clients)."""

    def metadata(self) -> dict[str, Any]:
        """Return lightweight UI descriptor metadata for this adapter."""
        return {
            "name": self.name,
            "label": self.label,
            "supports_live": self.supports_live,
        }


# ---------------------------------------------------------------------------
# Parquet Research Cache Adapter
# ---------------------------------------------------------------------------


_CompactParquetRow = tuple[
    float, float, float, float, float, float, float, float, float, float, float
]


@dataclass(slots=True)
class _ParquetSessionData:
    session_date: dt.date
    open_spot: float | None
    frames: list[TimelineFrame]
    ts_us_list: list[int]
    vix_ts_list: list[dt.datetime | None]
    frame_rows: list[tuple[_CompactParquetRow, ...]]


class ParquetResearchAdapter(HeatmapAdapter):
    """Read-only adapter for ButterflyGuy's Parquet 0-DTE SPX research cache."""

    name = "parquet"
    label = "Parquet Research Cache"
    supports_live = False

    def __init__(self, root_dir: Path | None = None, cache_size: int = 3) -> None:
        if root_dir is None:
            env_root = os.getenv("BUTTERFLY_RESEARCH_CACHE")
            if env_root:
                root_dir = Path(env_root) / "spx_0dte"
            else:
                root_dir = _REPO_ROOT / "data" / "research_cache" / "spx_0dte"
        self.root_dir = Path(root_dir)
        self.cache_size = max(1, cache_size)
        self._cache: OrderedDict[dt.date, _ParquetSessionData] = OrderedDict()
        self._load_locks: OrderedDict[dt.date, asyncio.Lock] = OrderedDict()
        self._aux_lock = threading.Lock()
        self._aux_loaded = False
        self._daily_open: dict[dt.date, float] = {}
        self._vix_daily: dict[dt.date, float] = {}
        self._vix_intraday_ts: list[int] = []
        self._vix_intraday_val: list[float] = []

    def _sessions_dir(self) -> Path:
        return self.root_dir / "sessions"

    def _load_aux_sync(self) -> None:
        if self._aux_loaded:
            return
        with self._aux_lock:
            if self._aux_loaded:
                return
            self._load_aux_unlocked()
            self._aux_loaded = True

    def _load_aux_unlocked(self) -> None:
        try:
            import pyarrow.compute as pc
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise AdapterUnavailableError(
                "pyarrow is required for ParquetResearchAdapter"
            ) from exc

        daily_path = self.root_dir / "daily_bars.parquet"
        if daily_path.exists():
            table = pq.read_table(daily_path, columns=["date", "underlying", "open", "close"])
            dates = table.column("date").to_pylist()
            underlyings = table.column("underlying").to_pylist()
            opens = table.column("open").to_pylist()
            closes = table.column("close").to_pylist()
            for raw_d, und, op, cl in zip(dates, underlyings, opens, closes, strict=False):
                d = _coerce_date(raw_d)
                if d is None:
                    continue
                und_u = str(und or "").upper()
                if und_u in ("SPX", "$SPX"):
                    op_val = _finite_float(op)
                    if op_val is not None and op_val > 0:
                        self._daily_open[d] = op_val
                elif und_u in ("$VIX", "VIX"):
                    cl_val = _finite_float(cl)
                    if cl_val is not None and cl_val > 0:
                        self._vix_daily[d] = cl_val

        vix_daily_path = self.root_dir / "aux" / "vol_index_daily.parquet"
        if vix_daily_path.exists():
            table = pq.read_table(vix_daily_path, columns=["date", "index", "close"])
            filtered = table.filter(pc.equal(table.column("index"), "VIX"))
            for raw_d, cl in zip(
                filtered.column("date").to_pylist(),
                filtered.column("close").to_pylist(),
                strict=False,
            ):
                d = _coerce_date(raw_d)
                cl_val = _finite_float(cl)
                if d is not None and cl_val is not None and cl_val > 0:
                    self._vix_daily.setdefault(d, cl_val)

        vix_intra_path = self.root_dir / "aux" / "vol_index_intraday.parquet"
        if vix_intra_path.exists():
            table = pq.read_table(vix_intra_path, columns=["ts_us", "index", "close"])
            filtered = table.filter(pc.equal(table.column("index"), "VIX"))
            pairs = [
                (int(ts), float(cl))
                for ts, cl in zip(
                    filtered.column("ts_us").to_pylist(),
                    filtered.column("close").to_pylist(),
                    strict=False,
                )
                if ts is not None and _finite_float(cl) is not None and float(cl) > 0
            ]
            pairs.sort(key=lambda item: item[0])
            self._vix_intraday_ts = [p[0] for p in pairs]
            self._vix_intraday_val = [p[1] for p in pairs]

    def _list_sessions_sync(self, underlying: str) -> list[SessionSummary]:
        if underlying.upper() != "SPX":
            return []
        sessions_dir = self._sessions_dir()
        if not sessions_dir.is_dir():
            return []

        pq_mod: Any = None
        try:
            import pyarrow.parquet as pq_mod  # type: ignore[no-redef]
        except ImportError:
            pq_mod = None

        summaries: list[SessionSummary] = []
        for entry in sorted(sessions_dir.iterdir(), key=lambda p: p.name, reverse=True):
            if not entry.is_dir() or not _DATE_RE.match(entry.name):
                continue
            chain_path = entry / "chain.parquet"
            if not chain_path.exists():
                continue
            frame_count: int | None = None
            clock_path = entry / "clock.parquet"
            if pq_mod is not None and clock_path.exists():
                try:
                    frame_count = int(pq_mod.read_metadata(clock_path).num_rows)
                except Exception:
                    frame_count = None
            summaries.append(
                SessionSummary(
                    source=self.name,
                    session_date=entry.name,
                    underlying="SPX",
                    expirations=[entry.name],
                    frame_count=frame_count,
                    sides=["CALL", "PUT"],
                )
            )
        return summaries

    def _load_session_sync(self, session_date: dt.date) -> _ParquetSessionData:
        cached = self._cache.get(session_date)
        if cached is not None:
            self._cache.move_to_end(session_date)
            return cached

        session_dir = self._sessions_dir() / session_date.isoformat()
        chain_path = session_dir / "chain.parquet"
        if not chain_path.exists():
            raise SessionNotFoundError(f"Parquet session not found: {session_date.isoformat()}")

        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise AdapterUnavailableError(
                "pyarrow is required for ParquetResearchAdapter"
            ) from exc

        self._load_aux_sync()

        clock_spot_by_ts: dict[int, float] = {}
        clock_path = session_dir / "clock.parquet"
        if clock_path.exists():
            clock_tbl = pq.read_table(clock_path, columns=["ts_us", "spot"])
            for ts_raw, spot_raw in zip(
                clock_tbl.column("ts_us").to_pylist(),
                clock_tbl.column("spot").to_pylist(),
                strict=False,
            ):
                spot_val = _finite_float(spot_raw)
                if ts_raw is not None and spot_val is not None and spot_val > 0:
                    clock_spot_by_ts[int(ts_raw)] = spot_val

        cols = [
            "ts_us",
            "strike",
            "spot",
            "C_bid",
            "C_ask",
            "C_mark",
            "C_iv",
            "C_delta",
            "P_bid",
            "P_ask",
            "P_mark",
            "P_iv",
            "P_delta",
        ]
        table = pq.read_table(chain_path, columns=cols)
        data = table.to_pydict()
        grouped: dict[int, list[tuple[float, ...]]] = {}
        spot_by_ts: dict[int, float] = {}

        n_rows = table.num_rows
        for i in range(n_rows):
            ts_raw = data["ts_us"][i]
            strike = _finite_float(data["strike"][i])
            if ts_raw is None or strike is None:
                continue
            ts_us = int(ts_raw)
            spot_val = _finite_float(data["spot"][i])
            if spot_val is not None and spot_val > 0 and ts_us not in spot_by_ts:
                spot_by_ts[ts_us] = spot_val

            row_tuple = (
                strike,
                _safe_float(data["C_bid"][i], math.nan),
                _safe_float(data["C_ask"][i], math.nan),
                _safe_float(data["C_mark"][i], math.nan),
                _safe_float(data["C_iv"][i], 0.0),
                _safe_float(data["C_delta"][i], 0.0),
                _safe_float(data["P_bid"][i], math.nan),
                _safe_float(data["P_ask"][i], math.nan),
                _safe_float(data["P_mark"][i], math.nan),
                _safe_float(data["P_iv"][i], 0.0),
                _safe_float(data["P_delta"][i], 0.0),
            )
            grouped.setdefault(ts_us, []).append(row_tuple)

        ts_us_list = sorted(grouped.keys())
        frames: list[TimelineFrame] = []
        vix_ts_list: list[dt.datetime | None] = []
        frame_rows: list[tuple[tuple[Any, ...], ...]] = []
        daily_vix_fallback = self._vix_daily.get(session_date)

        for idx, ts_us in enumerate(ts_us_list):
            ts_dt = dt.datetime.fromtimestamp(ts_us / 1_000_000, tz=dt.timezone.utc)
            spot = clock_spot_by_ts.get(ts_us) or spot_by_ts.get(ts_us) or 0.0
            vix, vix_ts_us = _asof_lookup_pair(
                self._vix_intraday_ts,
                self._vix_intraday_val,
                ts_us,
            )
            if vix is not None and vix_ts_us is not None:
                vix_ts: dt.datetime | None = dt.datetime.fromtimestamp(
                    vix_ts_us / 1_000_000,
                    tz=dt.timezone.utc,
                )
            else:
                vix = daily_vix_fallback
                vix_ts = None
            frames.append(
                TimelineFrame(
                    idx=idx,
                    ts=ts_dt.isoformat(),
                    time_et=_format_time_et(ts_dt),
                    minutes_from_open=_minutes_from_open(ts_dt, session_date),
                    spot=spot,
                    vix=vix,
                )
            )
            vix_ts_list.append(vix_ts)
            rows_sorted = sorted(grouped[ts_us], key=lambda r: r[0])
            frame_rows.append(tuple(rows_sorted))

        open_spot = self._daily_open.get(session_date)
        if open_spot is None and frames:
            open_spot = frames[0].spot

        parsed = _ParquetSessionData(
            session_date=session_date,
            open_spot=open_spot,
            frames=frames,
            ts_us_list=ts_us_list,
            vix_ts_list=vix_ts_list,
            frame_rows=frame_rows,
        )
        _lru_put(self._cache, session_date, parsed, self.cache_size)
        return parsed

    async def _load_session(self, session_date: dt.date) -> _ParquetSessionData:
        cached = self._cache.get(session_date)
        if cached is not None:
            self._cache.move_to_end(session_date)
            return cached
        lock = _lru_get_lock(self._load_locks, session_date, max(8, self.cache_size * 4))
        async with lock:
            cached = self._cache.get(session_date)
            if cached is not None:
                self._cache.move_to_end(session_date)
                return cached
            return await asyncio.to_thread(self._load_session_sync, session_date)

    def _validate_request(
        self,
        session_date: dt.date,
        underlying: str,
        expiration: dt.date | None,
    ) -> dt.date:
        if underlying.upper() != "SPX":
            raise SessionNotFoundError(
                f"Parquet research cache only supports SPX, got {underlying!r}"
            )
        exp = expiration or session_date
        if exp != session_date:
            raise SessionNotFoundError(
                f"Parquet research cache only contains 0-DTE expiration {session_date.isoformat()}"
            )
        return exp

    async def list_sessions(self, underlying: str = "SPX") -> list[SessionSummary]:
        return await asyncio.to_thread(self._list_sessions_sync, underlying)

    async def get_timeline(
        self,
        session_date: dt.date,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> SessionTimeline:
        exp = self._validate_request(session_date, underlying, expiration)
        parsed = await self._load_session(session_date)
        open_s, high_s, high_i, low_s, low_i, close_s = _compute_timeline_extremes(
            parsed.frames,
            open_spot_override=parsed.open_spot,
        )
        exp_iso = exp.isoformat()
        return SessionTimeline(
            source=self.name,
            underlying="SPX",
            session_date=session_date.isoformat(),
            expiration=exp_iso,
            expirations=[
                {
                    "expiration": exp_iso,
                    "dte": 0,
                    "label": format_expiration_label(exp, session_date),
                    "frame_count": len(parsed.frames),
                }
            ],
            open_spot=open_s,
            high_spot=high_s,
            high_idx=high_i,
            low_spot=low_s,
            low_idx=low_i,
            close_spot=close_s,
            frames=parsed.frames,
        )

    async def get_snapshot(
        self,
        session_date: dt.date,
        idx: int,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        exp = self._validate_request(session_date, underlying, expiration)
        parsed = await self._load_session(session_date)
        if idx < 0 or idx >= len(parsed.frames):
            raise IndexError(
                f"Snapshot index {idx} out of range for session {session_date.isoformat()} "
                f"(0..{len(parsed.frames) - 1})"
            )

        frame = parsed.frames[idx]
        ts_dt = dt.datetime.fromtimestamp(parsed.ts_us_list[idx] / 1_000_000, tz=dt.timezone.utc)
        quotes: list[OptionQuote] = []
        for row in parsed.frame_rows[idx]:
            strike, c_bid, c_ask, c_mark, c_iv, c_delta, p_bid, p_ask, p_mark, p_iv, p_delta = row
            for opt_type, bid, ask, mark, iv, delta in (
                ("CALL", c_bid, c_ask, c_mark, c_iv, c_delta),
                ("PUT", p_bid, p_ask, p_mark, p_iv, p_delta),
            ):
                if not (math.isfinite(bid) and math.isfinite(ask) and math.isfinite(mark)):
                    continue
                if bid < 0 or ask < 0 or mark < 0 or bid > ask:
                    continue
                quotes.append(
                    OptionQuote(
                        symbol=_format_occ_symbol("SPX", exp, opt_type, strike),
                        underlying="SPX",
                        expiration=exp,
                        strike=strike,
                        option_type=opt_type,
                        bid=bid,
                        ask=ask,
                        mark=mark,
                        iv=iv if math.isfinite(iv) else 0.0,
                        delta=delta if math.isfinite(delta) else 0.0,
                        days_to_expiration=0,
                    )
                )

        return ChainSnapshot(
            source=self.name,
            underlying="SPX",
            session_date=session_date,
            expiration=exp,
            timestamp=ts_dt,
            spot=frame.spot,
            vix=frame.vix,
            open_spot=parsed.open_spot,
            quotes=quotes,
            dte=0,
            vix_timestamp=parsed.vix_ts_list[idx],
            iv_unit="percent",
            available_greeks=frozenset({"delta"}),
            is_live=False,
        )


# ---------------------------------------------------------------------------
# Sub-Minute 5s Journal Adapter
# ---------------------------------------------------------------------------

_CompactSubminuteQuote = tuple[
    str, float, Literal["CALL", "PUT"], float, float, float, int, int, int
]


@dataclass(slots=True)
class _SubminuteSessionData:
    session_date: dt.date
    open_spot: float | None
    sides: list[str]
    frames: list[TimelineFrame]
    timestamps: list[dt.datetime]
    frame_quotes: list[tuple[_CompactSubminuteQuote, ...]]


def _sides_from_manifest(manifest: Mapping[str, Any]) -> list[str]:
    band_sides = str(manifest.get("band_sides") or "").strip().lower()
    if band_sides == "both":
        return ["CALL", "PUT"]
    band_dir = str(manifest.get("band_direction") or "").strip().upper()
    if band_dir in ("CALL", "PUT"):
        return [band_dir]
    return ["CALL", "PUT"]


class SubminuteJournalAdapter(HeatmapAdapter):
    """Read-only adapter for zstd-compressed 5-second SPX sub-minute journals."""

    name = "subminute"
    label = "Sub-Minute 5s Journal"
    supports_live = False

    def __init__(self, root_dir: Path | None = None, cache_size: int = 2) -> None:
        self.root_dir = (
            Path(root_dir) if root_dir is not None else (_REPO_ROOT / "data" / "spx-subminute")
        )
        self.cache_size = max(1, cache_size)
        self._cache: OrderedDict[dt.date, _SubminuteSessionData] = OrderedDict()
        self._load_locks: OrderedDict[dt.date, asyncio.Lock] = OrderedDict()

    def _discover_entries_sync(self) -> dict[str, tuple[Path, dict[str, Any]]]:
        entries: dict[str, tuple[Path, dict[str, Any]]] = {}
        if not self.root_dir.is_dir():
            return entries

        for manifest_path in sorted(self.root_dir.glob("*.manifest.json")):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                logger.warning("Failed to read subminute manifest %s", manifest_path)
                continue
            session_key = str(
                manifest.get("session_key") or manifest_path.name.removesuffix(".manifest.json")
            )
            if not _DATE_RE.match(session_key):
                continue
            journal_name = manifest.get("journal_file") or f"{session_key}.jsonl.zst"
            journal_path = self.root_dir / str(journal_name)
            if journal_path.exists():
                entries[session_key] = (journal_path, manifest)

        for journal_path in sorted(self.root_dir.glob("*.jsonl.zst")):
            session_key = journal_path.name.removesuffix(".jsonl.zst")
            if _DATE_RE.match(session_key) and session_key not in entries:
                entries[session_key] = (journal_path, {"session_key": session_key})

        return entries

    def _list_sessions_sync(self, underlying: str) -> list[SessionSummary]:
        if underlying.upper() != "SPX":
            return []
        entries = self._discover_entries_sync()
        summaries: list[SessionSummary] = []
        for session_key in sorted(entries.keys(), reverse=True):
            _, manifest = entries[session_key]
            tick_count = manifest.get("tick_count")
            frame_count = int(tick_count) if isinstance(tick_count, (int, float)) else None
            summaries.append(
                SessionSummary(
                    source=self.name,
                    session_date=session_key,
                    underlying="SPX",
                    expirations=[session_key],
                    frame_count=frame_count,
                    sides=_sides_from_manifest(manifest),
                )
            )
        return summaries

    def _load_session_sync(self, session_date: dt.date) -> _SubminuteSessionData:
        cached = self._cache.get(session_date)
        if cached is not None:
            self._cache.move_to_end(session_date)
            return cached

        entries = self._discover_entries_sync()
        session_key = session_date.isoformat()
        if session_key not in entries:
            raise SessionNotFoundError(f"Sub-minute journal not found: {session_key}")
        journal_path, manifest = entries[session_key]

        try:
            import zstandard as zstd
        except ImportError as exc:
            raise AdapterUnavailableError(
                "zstandard is required for SubminuteJournalAdapter"
            ) from exc

        frames: list[TimelineFrame] = []
        timestamps: list[dt.datetime] = []
        frame_quotes: list[tuple[_CompactSubminuteQuote, ...]] = []
        detected_sides: set[str] = set()

        dctx = zstd.ZstdDecompressor()
        with journal_path.open("rb") as fh, dctx.stream_reader(fh) as reader:
            text_stream = io.TextIOWrapper(reader, encoding="utf-8")
            for raw_line in text_stream:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                receipt_ts = rec.get("receipt_ts")
                spot = _finite_float(rec.get("spot"))
                if not receipt_ts or spot is None or spot <= 0:
                    continue
                try:
                    ts_dt = _parse_iso_ts(receipt_ts)
                except ValueError:
                    continue
                vix = _finite_float(rec.get("vix"))
                if vix is not None and vix <= 0:
                    vix = None

                compact_quotes: list[_CompactSubminuteQuote] = []
                for q in rec.get("quotes") or ():
                    opt_type = _normalize_option_type(q.get("option_type"))
                    strike = _finite_float(q.get("strike"))
                    bid = _finite_float(q.get("bid"))
                    ask = _finite_float(q.get("ask"))
                    mark = _finite_float(q.get("mark"))
                    if (
                        opt_type is None
                        or strike is None
                        or bid is None
                        or ask is None
                        or mark is None
                    ):
                        continue
                    if bid < 0 or ask < 0 or mark < 0 or bid > ask:
                        continue
                    detected_sides.add(opt_type)
                    symbol = str(
                        q.get("symbol") or _format_occ_symbol("SPX", session_date, opt_type, strike)
                    )
                    compact_quotes.append(
                        (
                            symbol,
                            strike,
                            opt_type,
                            bid,
                            ask,
                            mark,
                            _safe_int(q.get("bid_size")),
                            _safe_int(q.get("ask_size")),
                            _safe_int(q.get("volume")),
                        )
                    )

                idx = len(frames)
                frames.append(
                    TimelineFrame(
                        idx=idx,
                        ts=ts_dt.isoformat(),
                        time_et=_format_time_et(ts_dt),
                        minutes_from_open=_minutes_from_open(ts_dt, session_date),
                        spot=spot,
                        vix=vix,
                    )
                )
                timestamps.append(ts_dt)
                frame_quotes.append(tuple(compact_quotes))

        open_spot = _finite_float(manifest.get("daily_open"))
        if open_spot is None or open_spot <= 0:
            open_spot = frames[0].spot if frames else None

        sides = sorted(detected_sides) if detected_sides else _sides_from_manifest(manifest)
        parsed = _SubminuteSessionData(
            session_date=session_date,
            open_spot=open_spot,
            sides=sides,
            frames=frames,
            timestamps=timestamps,
            frame_quotes=frame_quotes,
        )
        _lru_put(self._cache, session_date, parsed, self.cache_size)
        return parsed

    async def _load_session(self, session_date: dt.date) -> _SubminuteSessionData:
        cached = self._cache.get(session_date)
        if cached is not None:
            self._cache.move_to_end(session_date)
            return cached
        lock = _lru_get_lock(self._load_locks, session_date, max(8, self.cache_size * 4))
        async with lock:
            cached = self._cache.get(session_date)
            if cached is not None:
                self._cache.move_to_end(session_date)
                return cached
            return await asyncio.to_thread(self._load_session_sync, session_date)

    def _validate_request(
        self,
        session_date: dt.date,
        underlying: str,
        expiration: dt.date | None,
    ) -> dt.date:
        if underlying.upper() != "SPX":
            raise SessionNotFoundError(
                f"Sub-minute journal only supports SPX, got {underlying!r}"
            )
        exp = expiration or session_date
        if exp != session_date:
            raise SessionNotFoundError(
                f"Sub-minute journal only contains 0-DTE expiration {session_date.isoformat()}"
            )
        return exp

    async def list_sessions(self, underlying: str = "SPX") -> list[SessionSummary]:
        return await asyncio.to_thread(self._list_sessions_sync, underlying)

    async def get_timeline(
        self,
        session_date: dt.date,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> SessionTimeline:
        exp = self._validate_request(session_date, underlying, expiration)
        parsed = await self._load_session(session_date)
        open_s, high_s, high_i, low_s, low_i, close_s = _compute_timeline_extremes(
            parsed.frames,
            open_spot_override=parsed.open_spot,
        )
        exp_iso = exp.isoformat()
        return SessionTimeline(
            source=self.name,
            underlying="SPX",
            session_date=session_date.isoformat(),
            expiration=exp_iso,
            expirations=[
                {
                    "expiration": exp_iso,
                    "dte": 0,
                    "label": format_expiration_label(exp, session_date),
                    "frame_count": len(parsed.frames),
                }
            ],
            open_spot=open_s,
            high_spot=high_s,
            high_idx=high_i,
            low_spot=low_s,
            low_idx=low_i,
            close_spot=close_s,
            frames=parsed.frames,
        )

    async def get_snapshot(
        self,
        session_date: dt.date,
        idx: int,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        exp = self._validate_request(session_date, underlying, expiration)
        parsed = await self._load_session(session_date)
        if idx < 0 or idx >= len(parsed.frames):
            raise IndexError(
                f"Snapshot index {idx} out of range for session {session_date.isoformat()} "
                f"(0..{len(parsed.frames) - 1})"
            )

        frame = parsed.frames[idx]
        snap_ts = parsed.timestamps[idx]
        quotes = [
            OptionQuote(
                symbol=sym,
                underlying="SPX",
                expiration=exp,
                strike=strike,
                option_type=opt_type,
                bid=bid,
                ask=ask,
                mark=mark,
                bid_size=bid_size,
                ask_size=ask_size,
                volume=volume,
                days_to_expiration=0,
            )
            for sym, strike, opt_type, bid, ask, mark, bid_size, ask_size, volume in (
                parsed.frame_quotes[idx]
            )
        ]
        return ChainSnapshot(
            source=self.name,
            underlying="SPX",
            session_date=session_date,
            expiration=exp,
            timestamp=snap_ts,
            spot=frame.spot,
            vix=frame.vix,
            open_spot=parsed.open_spot,
            quotes=quotes,
            dte=0,
            vix_timestamp=snap_ts if frame.vix is not None else None,
            iv_unit="percent",
            available_greeks=frozenset(),
            is_live=False,
        )


# ---------------------------------------------------------------------------
# TimescaleDB Adapter (read-only)
# ---------------------------------------------------------------------------


def _row_to_option_quote(
    row: Mapping[str, Any],
    underlying: str,
    expiration: dt.date,
    session_date: dt.date,
) -> OptionQuote | None:
    opt_type = _normalize_option_type(row.get("option_type"))
    strike = _finite_float(row.get("strike"))
    bid = _finite_float(row.get("bid"))
    ask = _finite_float(row.get("ask"))
    mark = _finite_float(row.get("mark"))
    if opt_type is None or strike is None or bid is None or ask is None or mark is None:
        return None
    if bid < 0 or ask < 0 or mark < 0 or bid > ask:
        return None
    dte = max(0, (expiration - session_date).days)
    symbol = str(row.get("symbol") or _format_occ_symbol(underlying, expiration, opt_type, strike))
    return OptionQuote(
        symbol=symbol,
        underlying=underlying,
        expiration=expiration,
        strike=strike,
        option_type=opt_type,
        bid=bid,
        ask=ask,
        mark=mark,
        last=_safe_float(row.get("last")),
        volume=_safe_int(row.get("volume")),
        open_interest=_safe_int(row.get("open_interest")),
        iv=_safe_float(row.get("iv")),
        delta=_safe_float(row.get("delta")),
        gamma=_safe_float(row.get("gamma")),
        theta=_safe_float(row.get("theta")),
        vega=_safe_float(row.get("vega")),
        bid_size=_safe_int(row.get("bid_size")),
        ask_size=_safe_int(row.get("ask_size")),
        rho=_safe_float(row.get("rho")),
        intrinsic_value=_safe_float(row.get("intrinsic_value")),
        time_value=_safe_float(row.get("time_value")),
        in_the_money=bool(row.get("in_the_money", False)),
        days_to_expiration=_safe_int(row.get("days_to_expiration"), default=dte),
        multiplier=_safe_float(row.get("multiplier"), default=100.0),
        theoretical_value=_safe_float(row.get("theoretical_value")),
    )


class TimescaleDBAdapter(HeatmapAdapter):
    """Read-only TimescaleDB adapter backed by an asyncpg pool."""

    name = "timescaledb"
    label = "TimescaleDB"
    supports_live = True

    def __init__(
        self,
        dsn: str | None = None,
        pool: Any | None = None,
        connect_timeout: float = 5.0,
        command_timeout: float = 10.0,
        min_size: int = 1,
        max_size: int = 2,
        sessions_cache_ttl: float = 60.0,
        live_cache_ttl: float = 4.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.dsn = dsn
        self._pool = pool
        self._owns_pool = False
        self.connect_timeout = connect_timeout
        self.command_timeout = command_timeout
        self.min_size = min_size
        self.max_size = max_size
        self.sessions_cache_ttl = sessions_cache_ttl
        self.live_cache_ttl = live_cache_ttl
        self._clock = clock or time.monotonic
        self._admission_sem = asyncio.Semaphore(_ADMISSION_CAP)
        self._pool_lock = asyncio.Lock()
        self._sessions_cache: dict[str, tuple[float, list[SessionSummary]]] = {}
        self._exp_cache: OrderedDict[tuple[str, dt.date], tuple[float, list[dict[str, Any]]]] = (
            OrderedDict()
        )
        self._exp_locks: OrderedDict[tuple[str, dt.date], asyncio.Lock] = OrderedDict()
        self._timeline_cache: OrderedDict[
            tuple[str, dt.date, dt.date], tuple[float, list[tuple[dt.datetime, float]]]
        ] = OrderedDict()
        self._timeline_locks: OrderedDict[tuple[str, dt.date, dt.date], asyncio.Lock] = (
            OrderedDict()
        )
        self._snapshot_cache: OrderedDict[
            tuple[str, dt.date, dt.date, dt.datetime], ChainSnapshot
        ] = OrderedDict()
        self._live_cache: OrderedDict[tuple[str, dt.date | None], tuple[float, ChainSnapshot]] = (
            OrderedDict()
        )
        self._live_locks: OrderedDict[tuple[str, dt.date | None], asyncio.Lock] = OrderedDict()

    @classmethod
    async def create(
        cls,
        dsn: str,
        *,
        connect_timeout: float = 5.0,
        command_timeout: float = 10.0,
        min_size: int = 1,
        max_size: int = 2,
    ) -> TimescaleDBAdapter | None:
        """Create and connect a pool within *connect_timeout*, returning None on failure."""
        try:
            import asyncpg
        except ImportError:
            logger.warning("asyncpg is not installed; skipping TimescaleDB adapter")
            return None

        try:
            pool = await asyncio.wait_for(
                asyncpg.create_pool(
                    dsn,
                    min_size=min_size,
                    max_size=max_size,
                    command_timeout=command_timeout,
                    timeout=connect_timeout,
                    server_settings={"statement_timeout": "8000"},
                ),
                timeout=connect_timeout,
            )
        except Exception as exc:
            logger.warning("TimescaleDB connection failed (%s); adapter disabled", exc)
            return None

        adapter = cls(
            dsn=dsn,
            pool=pool,
            connect_timeout=connect_timeout,
            command_timeout=command_timeout,
            min_size=min_size,
            max_size=max_size,
        )
        adapter._owns_pool = True
        return adapter

    @asynccontextmanager
    async def _acquire_admission(self) -> AsyncIterator[None]:
        try:
            await asyncio.wait_for(
                self._admission_sem.acquire(),
                timeout=_ADMISSION_WAIT_SECONDS,
            )
        except TimeoutError as exc:
            raise AdapterUnavailableError("Database busy; retry shortly") from exc
        try:
            yield
        finally:
            self._admission_sem.release()

    async def _db_fetch(self, pool: Any, query: str, *args: Any) -> Any:
        async with self._acquire_admission():
            return await pool.fetch(query, *args)

    async def _db_fetchval(self, pool: Any, query: str, *args: Any) -> Any:
        async with self._acquire_admission():
            return await pool.fetchval(query, *args)

    async def _db_fetchrow(self, pool: Any, query: str, *args: Any) -> Any:
        async with self._acquire_admission():
            return await pool.fetchrow(query, *args)

    def _session_cache_ttl(self, session_date: dt.date) -> float:
        today_et = dt.datetime.now(EASTERN).date()
        if session_date >= today_et:
            return _LIVE_SESSION_CACHE_TTL
        return _HISTORICAL_SESSION_CACHE_TTL

    async def _require_pool(self) -> Any:
        if self._pool is not None:
            return self._pool
        if not self.dsn:
            raise AdapterUnavailableError("TimescaleDBAdapter has no pool or DSN configured")
        async with self._pool_lock:
            if self._pool is not None:
                return self._pool
            created = await TimescaleDBAdapter.create(
                self.dsn,
                connect_timeout=self.connect_timeout,
                command_timeout=self.command_timeout,
                min_size=self.min_size,
                max_size=self.max_size,
            )
            if created is None:
                raise AdapterUnavailableError("Could not connect to TimescaleDB")
            self._pool = created._pool
            self._owns_pool = True
            return self._pool

    async def ping(self) -> bool:
        """Check database connectivity within a short timeout."""

        async def _check() -> bool:
            pool = await self._require_pool()
            await pool.fetchval("SELECT 1")
            return True

        try:
            return await asyncio.wait_for(_check(), timeout=_DB_PING_TIMEOUT_SECONDS)
        except Exception:
            return False

    async def close(self) -> None:
        if self._pool is not None and self._owns_pool:
            await self._pool.close()
        self._pool = None
        self._owns_pool = False

    async def list_sessions(self, underlying: str = "SPX") -> list[SessionSummary]:
        pool = await self._require_pool()
        und = underlying.upper()
        now_mono = self._clock()
        cached = self._sessions_cache.get(und)
        if cached is not None and (now_mono - cached[0]) < self.sessions_cache_ttl:
            return list(cached[1])

        # Fast path: daily_bars (~14-45 ms) + 7-day chunk-bounded latest snapshot (~30 ms)
        # avoids scanning millions of option_chain_snapshots rows on TimescaleDB.
        today_et = dt.datetime.now(EASTERN).date()
        bar_cutoff = today_et - dt.timedelta(days=270)
        bar_rows = await self._db_fetch(
            pool,
            """
            SELECT date
            FROM daily_bars
            WHERE underlying = $1
              AND date >= $2
            ORDER BY date DESC
            LIMIT 180
            """,
            und,
            bar_cutoff,
        )
        recent_cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
        latest_ts = await self._db_fetchval(
            pool,
            """
            SELECT snapshot_time
            FROM option_chain_snapshots
            WHERE underlying = $1
              AND snapshot_time >= $2
            ORDER BY snapshot_time DESC
            LIMIT 1
            """,
            und,
            recent_cutoff,
        )
        dates: set[dt.date] = set()
        for row in bar_rows:
            s_date = _coerce_date(row["date"])
            if s_date is not None:
                dates.add(s_date)
        if latest_ts is not None:
            latest_date = _ensure_utc(latest_ts).astimezone(EASTERN).date()
            dates.add(latest_date)

        if dates:
            summaries = [
                SessionSummary(
                    source=self.name,
                    session_date=s_date.isoformat(),
                    underlying=und,
                    expirations=[s_date.isoformat()],
                    frame_count=None,
                    sides=["CALL", "PUT"],
                )
                for s_date in sorted(dates, reverse=True)
            ]
            self._sessions_cache[und] = (now_mono, summaries)
            return list(summaries)

        # Fallback (e.g. empty daily_bars in test DBs): tight 14-day scan only.
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=14)
        rows = await self._db_fetch(
            pool,
            """
            SELECT (snapshot_time AT TIME ZONE 'America/New_York')::date AS session_date,
                   expiration,
                   COUNT(DISTINCT snapshot_time) AS frame_count
            FROM option_chain_snapshots
            WHERE underlying = $1
              AND snapshot_time >= $2
            GROUP BY session_date, expiration
            ORDER BY session_date DESC, expiration ASC
            """,
            und,
            cutoff,
        )
        grouped: dict[dt.date, dict[str, Any]] = {}
        for row in rows:
            s_date = _coerce_date(row["session_date"])
            exp = _coerce_date(row["expiration"])
            if s_date is None or exp is None:
                continue
            bucket = grouped.setdefault(s_date, {"exps": [], "count": 0})
            exp_iso = exp.isoformat()
            if exp_iso not in bucket["exps"]:
                bucket["exps"].append(exp_iso)
            frame_cnt = _safe_int(row.get("frame_count"))
            if frame_cnt > bucket["count"]:
                bucket["count"] = frame_cnt

        summaries = [
            SessionSummary(
                source=self.name,
                session_date=s_date.isoformat(),
                underlying=und,
                expirations=sorted(info["exps"]),
                frame_count=info["count"] or None,
                sides=["CALL", "PUT"],
            )
            for s_date, info in sorted(grouped.items(), key=lambda item: item[0], reverse=True)
        ]
        self._sessions_cache[und] = (now_mono, summaries)
        return list(summaries)

    async def _fetch_expirations(
        self,
        pool: Any,
        underlying: str,
        session_date: dt.date,
        start_utc: dt.datetime,
        end_utc: dt.datetime,
    ) -> list[dict[str, Any]]:
        cache_key = (underlying, session_date)
        ttl = self._session_cache_ttl(session_date)
        now = self._clock()
        cached = self._exp_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < ttl:
            self._exp_cache.move_to_end(cache_key)
            return [dict(item) for item in cached[1]]

        lock = _lru_get_lock(self._exp_locks, cache_key, _MAX_EXP_CACHE)
        async with lock:
            now = self._clock()
            cached = self._exp_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < ttl:
                self._exp_cache.move_to_end(cache_key)
                return [dict(item) for item in cached[1]]

            rows = await self._db_fetch(
                pool,
                """
                SELECT expiration, COUNT(DISTINCT snapshot_time) AS frame_count
                FROM option_chain_snapshots
                WHERE underlying = $1
                  AND snapshot_time >= $2
                  AND snapshot_time < $3
                GROUP BY expiration
                ORDER BY expiration ASC
                """,
                underlying,
                start_utc,
                end_utc,
            )
            result: list[dict[str, Any]] = []
            for row in rows:
                exp = _coerce_date(row["expiration"])
                if exp is None:
                    continue
                result.append(
                    {
                        "expiration": exp.isoformat(),
                        "date": exp,
                        "dte": max(0, (exp - session_date).days),
                        "label": format_expiration_label(exp, session_date),
                        "frame_count": _safe_int(row.get("frame_count")),
                    }
                )
            _lru_put(self._exp_cache, cache_key, (self._clock(), result), _MAX_EXP_CACHE)
            return [dict(item) for item in result]

    async def _fetch_open_spot(
        self,
        pool: Any,
        underlying: str,
        session_date: dt.date,
    ) -> float | None:
        val = await self._db_fetchval(
            pool,
            "SELECT open FROM daily_bars WHERE underlying = $1 AND date = $2",
            underlying,
            session_date,
        )
        num = _finite_float(val)
        return num if num is not None and num > 0 else None

    async def _fetch_vix_series(
        self,
        pool: Any,
        start_utc: dt.datetime,
        end_utc: dt.datetime,
    ) -> tuple[list[dt.datetime], list[float]]:
        rows = await self._db_fetch(
            pool,
            """
            SELECT ts, price
            FROM spot_prices
            WHERE underlying = ANY($1::text[])
              AND ts >= $2
              AND ts < $3
            ORDER BY ts ASC
            """,
            list(_VIX_SYMBOLS),
            start_utc - dt.timedelta(hours=1),
            end_utc,
        )
        ts_list: list[dt.datetime] = []
        val_list: list[float] = []
        for row in rows:
            price = _finite_float(row.get("price"))
            raw_ts = row.get("ts")
            if raw_ts is None or price is None or price <= 0:
                continue
            ts_list.append(_ensure_utc(raw_ts))
            val_list.append(price)
        return ts_list, val_list

    async def _fetch_latest_vix_before(
        self,
        pool: Any,
        ts_utc: dt.datetime,
    ) -> tuple[float | None, dt.datetime | None]:
        min_ts = ts_utc - _VIX_MAX_AGE
        row = await self._db_fetchrow(
            pool,
            """
            SELECT price, ts
            FROM spot_prices
            WHERE underlying = ANY($1::text[])
              AND ts <= $2
              AND ts >= $3
            ORDER BY ts DESC
            LIMIT 1
            """,
            list(_VIX_SYMBOLS),
            ts_utc,
            min_ts,
        )
        if row is None:
            return None, None
        price = _finite_float(row.get("price"))
        raw_ts = row.get("ts")
        if price is None or price <= 0 or raw_ts is None:
            return None, None
        vix_ts = _ensure_utc(raw_ts)
        if vix_ts > ts_utc or (ts_utc - vix_ts) > _VIX_MAX_AGE:
            return None, None
        return price, vix_ts

    async def _fetch_timeline_rows(
        self,
        pool: Any,
        underlying: str,
        session_date: dt.date,
        expiration: dt.date,
        start_utc: dt.datetime,
        end_utc: dt.datetime,
    ) -> list[tuple[dt.datetime, float]]:
        cache_key = (underlying, session_date, expiration)
        ttl = self._session_cache_ttl(session_date)
        now = self._clock()
        cached = self._timeline_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < ttl:
            self._timeline_cache.move_to_end(cache_key)
            return list(cached[1])

        lock = _lru_get_lock(self._timeline_locks, cache_key, _MAX_TIMELINE_CACHE)
        async with lock:
            now = self._clock()
            cached = self._timeline_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < ttl:
                self._timeline_cache.move_to_end(cache_key)
                return list(cached[1])

            rows = await self._db_fetch(
                pool,
                """
                SELECT snapshot_time, MAX(spot_price) AS spot_price
                FROM option_chain_snapshots
                WHERE underlying = $1
                  AND expiration = $2
                  AND snapshot_time >= $3
                  AND snapshot_time < $4
                GROUP BY snapshot_time
                ORDER BY snapshot_time ASC
                """,
                underlying,
                expiration,
                start_utc,
                end_utc,
            )
            result: list[tuple[dt.datetime, float]] = []
            for row in rows:
                raw_ts = row.get("snapshot_time")
                if raw_ts is None:
                    continue
                spot = _safe_float(row.get("spot_price"), 0.0)
                result.append((_ensure_utc(raw_ts), spot))
            _lru_put(self._timeline_cache, cache_key, (self._clock(), result), _MAX_TIMELINE_CACHE)
            return list(result)

    def _choose_expiration(
        self,
        exp_items: Sequence[dict[str, Any]],
        session_date: dt.date,
        requested: dt.date | None,
    ) -> dt.date:
        if not exp_items:
            raise SessionNotFoundError(f"No TimescaleDB snapshots for {session_date.isoformat()}")
        available = [item["date"] for item in exp_items]
        if requested is not None:
            if requested not in available:
                raise SessionNotFoundError(
                    f"Expiration {requested.isoformat()} not found on {session_date.isoformat()}"
                )
            return requested
        non_expired = [d for d in available if d >= session_date]
        return non_expired[0] if non_expired else available[0]

    async def get_timeline(
        self,
        session_date: dt.date,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> SessionTimeline:
        pool = await self._require_pool()
        und = underlying.upper()
        start_utc, end_utc = _session_utc_bounds(session_date)

        exp_items = await self._fetch_expirations(pool, und, session_date, start_utc, end_utc)
        chosen_exp = self._choose_expiration(exp_items, session_date, expiration)

        ts_spots = await self._fetch_timeline_rows(
            pool,
            und,
            session_date,
            chosen_exp,
            start_utc,
            end_utc,
        )
        if not ts_spots:
            raise SessionNotFoundError(
                f"No TimescaleDB snapshots for {und} {chosen_exp.isoformat()} "
                f"on {session_date.isoformat()}"
            )

        open_override = await self._fetch_open_spot(pool, und, session_date)
        vix_ts, vix_vals = await self._fetch_vix_series(pool, start_utc, end_utc)

        frames = [
            TimelineFrame(
                idx=idx,
                ts=snap_ts.isoformat(),
                time_et=_format_time_et(snap_ts),
                minutes_from_open=_minutes_from_open(snap_ts, session_date),
                spot=spot,
                vix=_asof_lookup_pair(vix_ts, vix_vals, snap_ts)[0],
            )
            for idx, (snap_ts, spot) in enumerate(ts_spots)
        ]
        open_s, high_s, high_i, low_s, low_i, close_s = _compute_timeline_extremes(
            frames,
            open_spot_override=open_override,
        )
        public_exps = [
            {k: v for k, v in item.items() if k != "date"}
            for item in exp_items
        ]
        return SessionTimeline(
            source=self.name,
            underlying=und,
            session_date=session_date.isoformat(),
            expiration=chosen_exp.isoformat(),
            expirations=public_exps,
            open_spot=open_s,
            high_spot=high_s,
            high_idx=high_i,
            low_spot=low_s,
            low_idx=low_i,
            close_spot=close_s,
            frames=frames,
        )

    async def _build_snapshot_at(
        self,
        pool: Any,
        underlying: str,
        session_date: dt.date,
        expiration: dt.date,
        snap_ts: dt.datetime,
        *,
        is_live: bool = False,
    ) -> ChainSnapshot:
        snap_key = (underlying, session_date, expiration, snap_ts)
        if not is_live:
            cached = self._snapshot_cache.get(snap_key)
            if cached is not None:
                self._snapshot_cache.move_to_end(snap_key)
                return cached

        rows = await self._db_fetch(
            pool,
            """
            SELECT snapshot_time, strike, option_type, bid, ask, mark, last,
                   volume, open_interest, iv, delta, gamma, theta, vega,
                   symbol, spot_price, bid_size, ask_size, rho,
                   intrinsic_value, time_value, in_the_money,
                   days_to_expiration, multiplier, theoretical_value
            FROM option_chain_snapshots
            WHERE underlying = $1
              AND expiration = $2
              AND snapshot_time = $3
            ORDER BY strike ASC, option_type ASC
            """,
            underlying,
            expiration,
            snap_ts,
        )
        dict_rows = [dict(r) for r in rows]
        filtered = select_pm_settled_rows(dict_rows, expiration=expiration)

        spot: float | None = None
        quotes: list[OptionQuote] = []
        for row in filtered:
            if spot is None:
                sp = _finite_float(row.get("spot_price"))
                if sp is not None and sp > 0:
                    spot = sp
            quote = _row_to_option_quote(row, underlying, expiration, session_date)
            if quote is not None:
                quotes.append(quote)

        if spot is None:
            raw_spot = await self._db_fetchval(
                pool,
                """
                SELECT price FROM spot_prices
                WHERE underlying = $1 AND ts <= $2
                ORDER BY ts DESC LIMIT 1
                """,
                underlying,
                snap_ts,
            )
            spot = _safe_float(raw_spot, 0.0)

        vix, vix_ts = await self._fetch_latest_vix_before(pool, snap_ts)
        open_spot = await self._fetch_open_spot(pool, underlying, session_date)
        snapshot = ChainSnapshot(
            source=self.name,
            underlying=underlying,
            session_date=session_date,
            expiration=expiration,
            timestamp=snap_ts,
            spot=spot,
            vix=vix,
            open_spot=open_spot,
            quotes=quotes,
            dte=max(0, (expiration - session_date).days),
            vix_timestamp=vix_ts,
            iv_unit="percent",
            available_greeks=frozenset({"delta", "gamma", "theta", "vega"}),
            is_live=is_live,
        )
        if not is_live:
            _lru_put(self._snapshot_cache, snap_key, snapshot, _MAX_SNAPSHOT_CACHE)
        return snapshot

    async def get_snapshot(
        self,
        session_date: dt.date,
        idx: int,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        pool = await self._require_pool()
        und = underlying.upper()
        start_utc, end_utc = _session_utc_bounds(session_date)

        exp_items = await self._fetch_expirations(pool, und, session_date, start_utc, end_utc)
        chosen_exp = self._choose_expiration(exp_items, session_date, expiration)
        ts_spots = await self._fetch_timeline_rows(
            pool,
            und,
            session_date,
            chosen_exp,
            start_utc,
            end_utc,
        )
        if not ts_spots:
            raise SessionNotFoundError(
                f"No TimescaleDB snapshots for {und} {chosen_exp.isoformat()} "
                f"on {session_date.isoformat()}"
            )
        if idx < 0 or idx >= len(ts_spots):
            raise IndexError(
                f"Snapshot index {idx} out of range for session {session_date.isoformat()} "
                f"(0..{len(ts_spots) - 1})"
            )
        snap_ts = ts_spots[idx][0]
        return await self._build_snapshot_at(
            pool,
            und,
            session_date,
            chosen_exp,
            snap_ts,
            is_live=False,
        )

    async def get_live_snapshot(
        self,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        und = underlying.upper()
        cache_key = (und, expiration)
        now = self._clock()
        cached = self._live_cache.get(cache_key)
        if (
            self.live_cache_ttl > 0
            and cached is not None
            and (now - cached[0]) < self.live_cache_ttl
        ):
            self._live_cache.move_to_end(cache_key)
            return cached[1]

        lock = _lru_get_lock(self._live_locks, cache_key, _MAX_LIVE_CACHE)
        async with lock:
            now = self._clock()
            cached = self._live_cache.get(cache_key)
            if (
                self.live_cache_ttl > 0
                and cached is not None
                and (now - cached[0]) < self.live_cache_ttl
            ):
                self._live_cache.move_to_end(cache_key)
                return cached[1]

            pool = await self._require_pool()
            now_utc = dt.datetime.now(dt.timezone.utc)
            cutoff_7d = now_utc - dt.timedelta(days=7)
            cutoff_14d = now_utc - dt.timedelta(days=14)
            if expiration is not None:
                snap_ts_raw = await self._db_fetchval(
                    pool,
                    """
                    SELECT MAX(snapshot_time)
                    FROM option_chain_snapshots
                    WHERE underlying = $1
                      AND expiration = $2
                      AND snapshot_time >= $3
                    """,
                    und,
                    expiration,
                    cutoff_7d,
                )
                if snap_ts_raw is None:
                    snap_ts_raw = await self._db_fetchval(
                        pool,
                        """
                        SELECT MAX(snapshot_time)
                        FROM option_chain_snapshots
                        WHERE underlying = $1
                          AND expiration = $2
                          AND snapshot_time >= $3
                        """,
                        und,
                        expiration,
                        cutoff_14d,
                    )
                chosen_exp = expiration
            else:
                today_et = dt.datetime.now(EASTERN).date()
                row = await self._db_fetchrow(
                    pool,
                    """
                    SELECT snapshot_time, expiration
                    FROM option_chain_snapshots
                    WHERE underlying = $1
                      AND expiration >= $2
                      AND snapshot_time >= $3
                    ORDER BY snapshot_time DESC, expiration ASC
                    LIMIT 1
                    """,
                    und,
                    today_et,
                    cutoff_7d,
                )
                if row is None:
                    row = await self._db_fetchrow(
                        pool,
                        """
                        SELECT snapshot_time, expiration
                        FROM option_chain_snapshots
                        WHERE underlying = $1
                          AND expiration >= $2
                          AND snapshot_time >= $3
                        ORDER BY snapshot_time DESC, expiration ASC
                        LIMIT 1
                        """,
                        und,
                        today_et,
                        cutoff_14d,
                    )
                if row is None:
                    raise AdapterUnavailableError(f"No TimescaleDB snapshots available for {und}")
                snap_ts_raw = row["snapshot_time"]
                chosen_exp = _coerce_date(row["expiration"])

            if snap_ts_raw is None or chosen_exp is None:
                raise AdapterUnavailableError(f"No TimescaleDB snapshots available for {und}")

            snap_ts = _ensure_utc(snap_ts_raw)
            session_date = snap_ts.astimezone(EASTERN).date()
            snapshot = await self._build_snapshot_at(
                pool,
                und,
                session_date,
                chosen_exp,
                snap_ts,
                is_live=True,
            )
            if not snapshot.quotes:
                raise AdapterUnavailableError("No usable PM-settled quotes in latest snapshot")
            _lru_put(self._live_cache, cache_key, (self._clock(), snapshot), _MAX_LIVE_CACHE)
            return snapshot


# ---------------------------------------------------------------------------
# Live Schwab Gateway Adapter (opt-in read-only with TTL cache)
# ---------------------------------------------------------------------------


class LiveGatewayAdapter(HeatmapAdapter):
    """Read-only live adapter wrapping schwab_gateway_sdk with strict TTL caching."""

    name = "live_gateway"
    label = "Schwab Gateway (Live)"
    supports_live = True

    def __init__(
        self,
        gateway_url: str,
        api_key: str,
        *,
        client: Any | None = None,
        min_poll_seconds: float = 5.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.gateway_url = gateway_url
        self.api_key = api_key
        self._client = client
        self._owns_client = client is None
        self.min_poll_seconds = max(0.0, float(min_poll_seconds))
        self._clock = clock
        self._cache: OrderedDict[tuple[str, dt.date], tuple[float, ChainSnapshot]] = OrderedDict()
        self._locks: OrderedDict[tuple[str, dt.date], asyncio.Lock] = OrderedDict()

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from schwab_gateway_sdk.client import GatewayMarketDataClient
        except ImportError as exc:
            raise AdapterUnavailableError(
                "schwab_gateway_sdk is required for LiveGatewayAdapter"
            ) from exc
        self._client = GatewayMarketDataClient(self.gateway_url, self.api_key)
        self._owns_client = True
        return self._client

    def _lock_for(self, key: tuple[str, dt.date]) -> asyncio.Lock:
        return _lru_get_lock(self._locks, key, _MAX_LIVE_CACHE)

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.close()
        self._client = None
        self._owns_client = False

    def metadata(self) -> dict[str, Any]:
        return {
            **super().metadata(),
            "min_poll_seconds": self.min_poll_seconds,
        }

    async def list_sessions(self, underlying: str = "SPX") -> list[SessionSummary]:
        return []

    async def get_timeline(
        self,
        session_date: dt.date,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> SessionTimeline:
        raise AdapterUnavailableError("LiveGatewayAdapter does not serve historical timelines")

    async def get_snapshot(
        self,
        session_date: dt.date,
        idx: int,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        raise AdapterUnavailableError("LiveGatewayAdapter does not serve indexed snapshots")

    async def get_live_snapshot(
        self,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        und = underlying.upper()
        today_et = dt.datetime.now(EASTERN).date()
        exp = expiration or today_et
        key = (und, exp)

        cached = self._cache.get(key)
        if cached is not None and (self._now() - cached[0]) < self.min_poll_seconds:
            self._cache.move_to_end(key)
            return cached[1]

        async with self._lock_for(key):
            cached = self._cache.get(key)
            if cached is not None and (self._now() - cached[0]) < self.min_poll_seconds:
                self._cache.move_to_end(key)
                return cached[1]

            client = self._get_client()
            chain_symbol = _canonical_chain_symbol(und)
            resp = await client.get_option_chain(chain_symbol, exp)
            chain = resp.option_chain

            raw_ts = getattr(chain, "event_timestamp", None) or getattr(
                chain, "gateway_received_at", None
            )
            ts_utc = _ensure_utc(raw_ts) if isinstance(raw_ts, dt.datetime) else dt.datetime.now(
                dt.timezone.utc
            )
            session_date = ts_utc.astimezone(EASTERN).date()

            spot = _finite_float(getattr(chain, "underlying_price", None))
            if spot is None or spot <= 0:
                spot_resp = await client.get_spot(chain_symbol)
                spot = _safe_float(spot_resp.spot.price, 0.0)

            vix: float | None = None
            vix_ts: dt.datetime | None = None
            try:
                vix_resp = await client.get_spot("$VIX")
                vix_spot = vix_resp.spot
                vix_val = _finite_float(vix_spot.price)
                if vix_val is not None and vix_val > 0:
                    vix = vix_val
                    raw_vix_ts = getattr(vix_spot, "event_timestamp", None) or getattr(
                        vix_spot,
                        "gateway_received_at",
                        None,
                    )
                    vix_ts = (
                        _ensure_utc(raw_vix_ts)
                        if isinstance(raw_vix_ts, dt.datetime)
                        else ts_utc
                    )
            except Exception:
                vix = None
                vix_ts = None

            contract_rows: list[dict[str, Any]] = []
            for c in getattr(chain, "contracts", ()) or ():
                opt_type = _normalize_option_type(getattr(c, "option_type", None))
                strike = _finite_float(getattr(c, "strike", None))
                bid = _finite_float(getattr(c, "bid", None))
                ask = _finite_float(getattr(c, "ask", None))
                mark = _finite_float(getattr(c, "mark", None))
                if (
                    opt_type is None
                    or strike is None
                    or bid is None
                    or ask is None
                    or mark is None
                ):
                    continue
                if bid < 0 or ask < 0 or mark < 0 or bid > ask:
                    continue
                contract_rows.append(
                    {
                        "symbol": getattr(c, "symbol", None),
                        "strike": strike,
                        "option_type": opt_type,
                        "expiration": getattr(c, "expiration", exp),
                        "bid": bid,
                        "ask": ask,
                        "mark": mark,
                        "last": _safe_float(getattr(c, "last", None)),
                        "volume": _safe_int(getattr(c, "total_volume", None)),
                        "open_interest": _safe_int(getattr(c, "open_interest", None)),
                        "iv": _safe_float(getattr(c, "volatility", None)),
                        "delta": _safe_float(getattr(c, "delta", None)),
                        "gamma": _safe_float(getattr(c, "gamma", None)),
                        "theta": _safe_float(getattr(c, "theta", None)),
                        "vega": _safe_float(getattr(c, "vega", None)),
                        "bid_size": _safe_int(getattr(c, "bid_size", None)),
                        "ask_size": _safe_int(getattr(c, "ask_size", None)),
                        "rho": _safe_float(getattr(c, "rho", None)),
                        "intrinsic_value": _safe_float(getattr(c, "intrinsic_value", None)),
                        "time_value": _safe_float(getattr(c, "time_value", None)),
                        "in_the_money": bool(getattr(c, "in_the_money", False)),
                        "days_to_expiration": _safe_int(
                            getattr(c, "days_to_expiration", None),
                            default=max(0, (exp - session_date).days),
                        ),
                        "multiplier": _safe_float(getattr(c, "multiplier", None), default=100.0),
                        "theoretical_value": _safe_float(
                            getattr(c, "theoretical_option_value", None)
                        ),
                    }
                )

            selected = select_pm_settled_rows(
                contract_rows,
                key_fields=("strike", "option_type"),
                expiration=exp,
            )
            quotes = [
                q
                for row in selected
                if (q := _row_to_option_quote(row, und, exp, session_date)) is not None
            ]
            if not quotes:
                raise AdapterUnavailableError("No usable PM-settled quotes in latest snapshot")
            snapshot = ChainSnapshot(
                source=self.name,
                underlying=und,
                session_date=session_date,
                expiration=exp,
                timestamp=ts_utc,
                spot=spot,
                vix=vix,
                open_spot=None,
                quotes=quotes,
                dte=max(0, (exp - session_date).days),
                vix_timestamp=vix_ts,
                iv_unit="percent",
                available_greeks=frozenset({"delta", "gamma", "theta", "vega"}),
                is_live=True,
            )
            _lru_put(self._cache, key, (self._now(), snapshot), _MAX_LIVE_CACHE)
            return snapshot


# ---------------------------------------------------------------------------
# Adapter Registry & Default Discovery
# ---------------------------------------------------------------------------


class AdapterRegistry:
    """Registry managing pluggable HeatmapAdapter instances."""

    def __init__(self) -> None:
        self._adapters: OrderedDict[str, HeatmapAdapter] = OrderedDict()
        self._default_name: str | None = None

    @property
    def default_name(self) -> str | None:
        return self._default_name

    def register(self, adapter: HeatmapAdapter, *, default: bool = False) -> None:
        self._adapters[adapter.name] = adapter
        if default or self._default_name is None:
            self._default_name = adapter.name

    def set_default(self, name: str) -> None:
        """Select a registered adapter as the default source."""
        if name not in self._adapters:
            raise KeyError(f"Unknown heatmap adapter: {name!r}")
        self._default_name = name

    def get(self, name: str | None = None) -> HeatmapAdapter:
        if not self._adapters:
            raise AdapterUnavailableError("No heatmap adapters are registered")
        if name is None:
            assert self._default_name is not None
            return self._adapters[self._default_name]
        if name not in self._adapters:
            raise KeyError(f"Unknown heatmap adapter: {name!r}")
        return self._adapters[name]

    def list_sources(self) -> list[dict[str, Any]]:
        return [
            {**adapter.metadata(), "default": adapter.name == self._default_name}
            for adapter in self._adapters.values()
        ]

    def live_sources(self) -> list[dict[str, Any]]:
        return [src for src in self.list_sources() if src.get("supports_live")]

    async def close_all(self) -> None:
        for adapter in self._adapters.values():
            try:
                await adapter.close()
            except Exception:
                logger.exception("Error closing heatmap adapter %s", adapter.name)


def _discover_db_dsn(explicit_dsn: str | None) -> str | None:
    if explicit_dsn:
        return explicit_dsn
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        return env_url
    host = os.getenv("DATABASE__HOST")
    password = os.getenv("DATABASE__PASSWORD") or os.getenv("DATABASE_PASSWORD")
    if not host and not password:
        return None
    user = os.getenv("DATABASE__USER", "butterfly")
    port = os.getenv("DATABASE__PORT", "5432")
    name = os.getenv("DATABASE__NAME", "butterfly_guy")
    encoded_pw = quote(password or "", safe="")
    return f"postgresql://{user}:{encoded_pw}@{host or 'localhost'}:{port}/{name}"


async def build_default_registry(
    *,
    parquet_dir: Path | None = None,
    subminute_dir: Path | None = None,
    db_dsn: str | None = None,
    gateway_url: str | None = None,
    gateway_api_key: str | None = None,
    poll_interval: float = 5.0,
    prefer_source: str | None = None,
    require_db: bool = False,
    enable_subminute: bool = True,
) -> AdapterRegistry:
    """Auto-discover local caches and optional DB / live gateway adapters."""
    registry = AdapterRegistry()

    resolved_parquet: Path
    if parquet_dir is not None:
        resolved_parquet = Path(parquet_dir)
    elif os.getenv("BUTTERFLY_RESEARCH_CACHE"):
        resolved_parquet = Path(os.environ["BUTTERFLY_RESEARCH_CACHE"]) / "spx_0dte"
    else:
        resolved_parquet = _REPO_ROOT / "data" / "research_cache" / "spx_0dte"

    if importlib.util.find_spec("pyarrow") is not None and (
        (resolved_parquet / "sessions").is_dir()
        or (parquet_dir is not None and resolved_parquet.is_dir())
    ):
        registry.register(ParquetResearchAdapter(root_dir=resolved_parquet))

    resolved_subminute = (
        Path(subminute_dir)
        if subminute_dir is not None
        else (_REPO_ROOT / "data" / "spx-subminute")
    )
    if enable_subminute and resolved_subminute.is_dir():
        registry.register(SubminuteJournalAdapter(root_dir=resolved_subminute))

    resolved_dsn = _discover_db_dsn(db_dsn)
    if resolved_dsn:
        db_adapter = await TimescaleDBAdapter.create(resolved_dsn)
        if db_adapter is not None:
            registry.register(db_adapter)
        elif require_db:
            registry.register(TimescaleDBAdapter(dsn=resolved_dsn))

    if gateway_url and gateway_api_key:
        registry.register(
            LiveGatewayAdapter(
                gateway_url,
                gateway_api_key,
                min_poll_seconds=poll_interval,
            )
        )

    if prefer_source is not None:
        try:
            registry.set_default(prefer_source)
        except KeyError:
            pass

    return registry
