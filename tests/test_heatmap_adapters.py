"""Unit tests for pluggable read-only heatmap data adapters."""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import zstandard as zstd

from butterfly_guy.heatmap.adapters import (
    AdapterRegistry,
    AdapterUnavailableError,
    LiveGatewayAdapter,
    ParquetResearchAdapter,
    SessionNotFoundError,
    SubminuteJournalAdapter,
    TimescaleDBAdapter,
    build_default_registry,
)

# ---------------------------------------------------------------------------
# Helpers for synthetic Parquet & Sub-minute fixtures
# ---------------------------------------------------------------------------


def _utc_us(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> int:
    ts = dt.datetime(year, month, day, hour, minute, second, tzinfo=dt.timezone.utc)
    return int(ts.timestamp() * 1_000_000)


def _write_parquet_session(
    root: Path,
    session_date: dt.date,
    rows: list[dict[str, Any]],
    clock_rows: list[dict[str, Any]] | None = None,
) -> None:
    sdir = root / "sessions" / session_date.isoformat()
    sdir.mkdir(parents=True, exist_ok=True)
    chain_schema = pa.schema(
        [
            ("ts_us", pa.int64()),
            ("strike", pa.float64()),
            ("spot", pa.float64()),
            ("C_bid", pa.float32()),
            ("C_ask", pa.float32()),
            ("C_mark", pa.float32()),
            ("C_iv", pa.float32()),
            ("C_delta", pa.float32()),
            ("P_bid", pa.float32()),
            ("P_ask", pa.float32()),
            ("P_mark", pa.float32()),
            ("P_iv", pa.float32()),
            ("P_delta", pa.float32()),
        ]
    )
    pq.write_table(pa.Table.from_pylist(rows, schema=chain_schema), sdir / "chain.parquet")
    if clock_rows is not None:
        clock_schema = pa.schema(
            [
                ("ts_us", pa.int64()),
                ("spot", pa.float64()),
                ("spot_min", pa.float64()),
                ("spot_max", pa.float64()),
            ]
        )
        pq.write_table(
            pa.Table.from_pylist(clock_rows, schema=clock_schema),
            sdir / "clock.parquet",
        )


def _write_subminute_session(
    root: Path,
    session_key: str,
    records: list[dict[str, Any] | str],
    manifest: dict[str, Any],
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    journal_file = manifest.get("journal_file", f"{session_key}.jsonl.zst")
    journal_path = root / journal_file
    cctx = zstd.ZstdCompressor()
    with journal_path.open("wb") as fh, cctx.stream_writer(fh) as writer:
        for rec in records:
            line = rec if isinstance(rec, str) else json.dumps(rec)
            writer.write((line + "\n").encode("utf-8"))
    manifest_path = root / f"{session_key}.manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


# ---------------------------------------------------------------------------
# ParquetResearchAdapter tests
# ---------------------------------------------------------------------------


def test_parquet_adapter_sessions_timeline_and_snapshot(tmp_path: Path) -> None:
    s1 = dt.date(2026, 9, 25)
    s2 = dt.date(2026, 9, 28)
    ts0 = _utc_us(2026, 9, 28, 13, 35)  # 09:35 ET
    ts1 = _utc_us(2026, 9, 28, 14, 0)  # 10:00 ET
    ts2 = _utc_us(2026, 9, 28, 14, 30)  # 10:30 ET

    _write_parquet_session(
        tmp_path,
        s1,
        rows=[
            {
                "ts_us": _utc_us(2026, 9, 25, 13, 35),
                "strike": 6000.0,
                "spot": 6000.0,
                "C_bid": 10.0,
                "C_ask": 11.0,
                "C_mark": 10.5,
                "C_iv": 18.0,
                "C_delta": 0.5,
                "P_bid": 9.0,
                "P_ask": 10.0,
                "P_mark": 9.5,
                "P_iv": 19.0,
                "P_delta": -0.5,
            }
        ],
        clock_rows=[
            {
                "ts_us": _utc_us(2026, 9, 25, 13, 35),
                "spot": 6000.0,
                "spot_min": 6000.0,
                "spot_max": 6000.0,
            }
        ],
    )
    _write_parquet_session(
        tmp_path,
        s2,
        rows=[
            {
                "ts_us": ts0,
                "strike": 6010.0,
                "spot": 6010.0,
                "C_bid": 12.0,
                "C_ask": 13.0,
                "C_mark": 12.5,
                "C_iv": 22.5,
                "C_delta": 0.52,
                # NaN put leg should be skipped while valid call leg is kept.
                "P_bid": math.nan,
                "P_ask": 10.0,
                "P_mark": 9.5,
                "P_iv": math.nan,
                "P_delta": -0.48,
            },
            {
                "ts_us": ts0,
                "strike": 6020.0,
                "spot": 6010.0,
                # Crossed call leg (bid > ask) skipped; valid put leg kept.
                "C_bid": 9.0,
                "C_ask": 8.0,
                "C_mark": 8.5,
                "C_iv": 21.0,
                "C_delta": 0.4,
                "P_bid": 15.0,
                "P_ask": 16.0,
                "P_mark": 15.5,
                "P_iv": 23.0,
                "P_delta": -0.6,
            },
            {
                "ts_us": ts1,
                "strike": 6010.0,
                "spot": 6035.0,
                "C_bid": 28.0,
                "C_ask": 29.0,
                "C_mark": 28.5,
                "C_iv": 20.0,
                "C_delta": 0.7,
                "P_bid": 4.0,
                "P_ask": 4.5,
                "P_mark": 4.25,
                "P_iv": 20.5,
                "P_delta": -0.3,
            },
            {
                "ts_us": ts2,
                "strike": 6010.0,
                "spot": 5995.0,
                "C_bid": 3.0,
                "C_ask": 3.5,
                "C_mark": 3.25,
                "C_iv": 24.0,
                "C_delta": 0.25,
                "P_bid": 19.0,
                "P_ask": 20.0,
                "P_mark": 19.5,
                "P_iv": 25.0,
                "P_delta": -0.75,
            },
        ],
        clock_rows=[
            {"ts_us": ts0, "spot": 6010.0, "spot_min": 6008.0, "spot_max": 6012.0},
            {"ts_us": ts1, "spot": 6035.0, "spot_min": 6030.0, "spot_max": 6036.0},
            {"ts_us": ts2, "spot": 5995.0, "spot_min": 5990.0, "spot_max": 5998.0},
        ],
    )

    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "date": dt.datetime(2026, 9, 28, 0, 0),
                    "underlying": "SPX",
                    "open": 6005.0,
                    "high": 6040.0,
                    "low": 5990.0,
                    "close": 6000.0,
                }
            ]
        ),
        tmp_path / "daily_bars.parquet",
    )
    aux_dir = tmp_path / "aux"
    aux_dir.mkdir()
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "ts_us": ts0 - 60_000_000,
                    "index": "VIX",
                    "bar_seconds": 60,
                    "open": 17.0,
                    "high": 17.2,
                    "low": 16.9,
                    "close": 17.1,
                },
                {
                    "ts_us": ts1 - 60_000_000,
                    "index": "VIX",
                    "bar_seconds": 60,
                    "open": 16.5,
                    "high": 16.6,
                    "low": 16.4,
                    "close": 16.5,
                },
                {
                    "ts_us": ts1,
                    "index": "VIX1D",
                    "bar_seconds": 60,
                    "open": 99.0,
                    "high": 99.0,
                    "low": 99.0,
                    "close": 99.0,
                },
            ]
        ),
        aux_dir / "vol_index_intraday.parquet",
    )

    adapter = ParquetResearchAdapter(root_dir=tmp_path, cache_size=1)

    sessions = asyncio.run(adapter.list_sessions("SPX"))
    assert [s.session_date for s in sessions] == ["2026-09-28", "2026-09-25"]
    assert sessions[0].frame_count == 3
    assert sessions[0].expirations == ["2026-09-28"]
    assert asyncio.run(adapter.list_sessions("NDX")) == []

    timeline = asyncio.run(adapter.get_timeline(s2))
    assert timeline.open_spot == 6005.0
    assert timeline.high_spot == 6035.0 and timeline.high_idx == 1
    assert timeline.low_spot == 5995.0 and timeline.low_idx == 2
    assert timeline.close_spot == 5995.0
    assert [f.vix for f in timeline.frames] == [17.1, 16.5, 16.5]
    assert timeline.frames[0].time_et == "09:35:00"

    snap = asyncio.run(adapter.get_snapshot(s2, 0))
    assert snap.spot == 6010.0
    assert snap.vix == 17.1
    assert snap.open_spot == 6005.0
    assert snap.dte == 0
    assert [(q.strike, q.option_type, q.mark) for q in snap.quotes] == [
        (6010.0, "CALL", 12.5),
        (6020.0, "PUT", 15.5),
    ]
    assert snap.quotes[0].iv == pytest.approx(22.5)
    assert snap.quotes[0].symbol == "SPXW  260928C06010000"
    assert snap.iv_unit == "percent"
    assert snap.available_greeks == frozenset({"delta"})
    assert snap.is_live is False
    assert snap.vix_timestamp == dt.datetime.fromtimestamp(
        (ts0 - 60_000_000) / 1_000_000,
        tz=dt.timezone.utc,
    )

    with pytest.raises(IndexError):
        asyncio.run(adapter.get_snapshot(s2, -1))
    with pytest.raises(IndexError):
        asyncio.run(adapter.get_snapshot(s2, 3))
    with pytest.raises(SessionNotFoundError):
        asyncio.run(adapter.get_snapshot(s2, 0, expiration=dt.date(2026, 9, 29)))
    with pytest.raises(SessionNotFoundError):
        asyncio.run(adapter.get_timeline(dt.date(2026, 1, 1)))


# ---------------------------------------------------------------------------
# SubminuteJournalAdapter tests
# ---------------------------------------------------------------------------


def test_subminute_adapter_sessions_timeline_and_snapshot(tmp_path: Path) -> None:
    _write_subminute_session(
        tmp_path,
        "2026-12-28",
        records=[
            {
                "schema_version": "spx_subminute_v1",
                "session_key": "2026-12-28",
                "phase": "entry",
                "receipt_ts": "2026-12-28T14:59:07+00:00",
                "spot": 7392.0,
                "vix": 16.6,
                "band_direction": "PUT",
                "quotes": [
                    {
                        "symbol": "SPXW  261228P07100000",
                        "strike": 7100.0,
                        "option_type": "PUT",
                        "bid": 0.05,
                        "ask": 0.10,
                        "mark": 0.075,
                        "bid_size": 100,
                        "ask_size": 200,
                        "volume": 50,
                    },
                    {
                        "symbol": "SPXW  261228P07090000",
                        "strike": 7090.0,
                        "option_type": "PUT",
                        "bid": 0.50,
                        "ask": 0.10,  # crossed -> skipped
                        "mark": 0.30,
                    },
                ],
            },
            "{corrupt json line",
            {
                "schema_version": "spx_subminute_v1",
                "session_key": "2026-12-28",
                "phase": "manage",
                "receipt_ts": "2026-12-28T15:00:00+00:00",
                "spot": 7405.5,
                "vix": 16.1,
                "band_direction": "PUT",
                "quotes": [
                    {
                        "symbol": "SPXW  261228P07100000",
                        "strike": 7100.0,
                        "option_type": "PUT",
                        "bid": 0.10,
                        "ask": 0.15,
                        "mark": 0.125,
                    }
                ],
            },
        ],
        manifest={
            "session_key": "2026-12-28",
            "daily_open": 7395.0,
            "tick_count": 2,
            "band_direction": "PUT",
            "band_sides": "gap",
            "journal_file": "2026-12-28.jsonl.zst",
        },
    )
    _write_subminute_session(
        tmp_path,
        "2026-12-29",
        records=[],
        manifest={
            "session_key": "2026-12-29",
            "daily_open": 7400.0,
            "tick_count": 0,
            "band_direction": "CALL",
            "band_sides": "both",
            "journal_file": "2026-12-29.jsonl.zst",
        },
    )

    adapter = SubminuteJournalAdapter(root_dir=tmp_path, cache_size=2)
    sessions = asyncio.run(adapter.list_sessions("SPX"))
    assert [s.session_date for s in sessions] == ["2026-12-29", "2026-12-28"]
    assert sessions[0].sides == ["CALL", "PUT"]
    assert sessions[1].sides == ["PUT"]
    assert sessions[1].frame_count == 2

    timeline = asyncio.run(adapter.get_timeline(dt.date(2026, 12, 28)))
    assert timeline.open_spot == 7395.0
    assert timeline.low_spot == 7392.0 and timeline.low_idx == 0
    assert timeline.high_spot == 7405.5 and timeline.high_idx == 1
    assert timeline.close_spot == 7405.5
    assert len(timeline.frames) == 2

    snap = asyncio.run(adapter.get_snapshot(dt.date(2026, 12, 28), 0))
    assert snap.spot == 7392.0
    assert snap.vix == 16.6
    assert len(snap.quotes) == 1
    assert snap.quotes[0].symbol == "SPXW  261228P07100000"
    assert snap.quotes[0].bid_size == 100
    assert snap.quotes[0].volume == 50
    assert snap.iv_unit == "percent"
    assert snap.available_greeks == frozenset()
    assert snap.vix_timestamp == snap.timestamp
    assert snap.is_live is False

    with pytest.raises(IndexError):
        asyncio.run(adapter.get_snapshot(dt.date(2026, 12, 28), 2))
    with pytest.raises(SessionNotFoundError):
        asyncio.run(
            adapter.get_snapshot(dt.date(2026, 12, 28), 0, expiration=dt.date(2026, 12, 29))
        )


def test_subminute_cold_load_coalescing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_subminute_session(
        tmp_path,
        "2026-12-28",
        records=[
            {
                "receipt_ts": "2026-12-28T15:00:00+00:00",
                "spot": 7400.0,
                "vix": 16.0,
                "quotes": [
                    {
                        "symbol": "SPXW  261228C07400000",
                        "strike": 7400.0,
                        "option_type": "CALL",
                        "bid": 5.0,
                        "ask": 5.5,
                        "mark": 5.25,
                    }
                ],
            }
        ],
        manifest={"session_key": "2026-12-28", "tick_count": 1},
    )

    adapter = SubminuteJournalAdapter(root_dir=tmp_path, cache_size=2)
    orig_load = adapter._load_session_sync
    calls = 0
    call_lock = threading.Lock()

    def _counting_load(session_date: dt.date) -> Any:
        nonlocal calls
        with call_lock:
            calls += 1
        time.sleep(0.05)
        return orig_load(session_date)

    monkeypatch.setattr(adapter, "_load_session_sync", _counting_load)

    async def _run() -> tuple[Any, Any, Any]:
        d = dt.date(2026, 12, 28)
        return await asyncio.gather(
            adapter.get_timeline(d),
            adapter.get_snapshot(d, 0),
            adapter.get_snapshot(d, 0),
        )

    tl, s1, s2 = asyncio.run(_run())
    assert calls == 1
    assert len(tl.frames) == 1
    assert s1.iv_unit == "percent"
    assert s1.available_greeks == frozenset()
    assert s2.spot == 7400.0


def test_parquet_daily_vix_fallback_has_no_vix_timestamp(tmp_path: Path) -> None:
    session = dt.date(2026, 9, 28)
    ts0 = _utc_us(2026, 9, 28, 13, 35)
    _write_parquet_session(
        tmp_path,
        session,
        rows=[
            {
                "ts_us": ts0,
                "strike": 6000.0,
                "spot": 6000.0,
                "C_bid": 10.0,
                "C_ask": 11.0,
                "C_mark": 10.5,
                "C_iv": 18.0,
                "C_delta": 0.5,
                "P_bid": 9.0,
                "P_ask": 10.0,
                "P_mark": 9.5,
                "P_iv": 19.0,
                "P_delta": -0.5,
            }
        ],
    )
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "date": dt.datetime(2026, 9, 28, 0, 0),
                    "underlying": "$VIX",
                    "open": 18.0,
                    "high": 18.5,
                    "low": 17.5,
                    "close": 18.2,
                }
            ]
        ),
        tmp_path / "daily_bars.parquet",
    )
    adapter = ParquetResearchAdapter(root_dir=tmp_path)
    snap = asyncio.run(adapter.get_snapshot(session, 0))
    assert snap.vix == pytest.approx(18.2)
    assert snap.vix_timestamp is None
    assert snap.iv_unit == "percent"
    assert snap.available_greeks == frozenset({"delta"})


# ---------------------------------------------------------------------------
# TimescaleDBAdapter tests (mock asyncpg pool)
# ---------------------------------------------------------------------------


class _FakePool:
    def __init__(
        self,
        *,
        empty_recent_live: bool = False,
        stale_vix: bool = False,
        empty_pm_quotes: bool = False,
        fail_ping: bool = False,
        bar_dates: list[dt.date] | None = None,
        latest_ts: dt.datetime | None = None,
    ) -> None:
        self.closed = False
        self.empty_recent_live = empty_recent_live
        self.stale_vix = stale_vix
        self.empty_pm_quotes = empty_pm_quotes
        self.fail_ping = fail_ping
        self.bar_dates = bar_dates or []
        self.latest_ts = latest_ts
        self.sessions_queries = 0
        self.daily_bars_queries = 0
        self.exp_queries = 0
        self.timeline_queries = 0
        self.live_row_queries: list[str] = []
        self.live_val_queries: list[tuple[str, tuple[Any, ...]]] = []
        self.vix_row_queries: list[str] = []
        self.t0 = dt.datetime(2026, 12, 18, 14, 30, tzinfo=dt.timezone.utc)
        self.t1 = dt.datetime(2026, 12, 18, 14, 45, tzinfo=dt.timezone.utc)
        self.exp0 = dt.date(2026, 12, 18)
        self.exp2 = dt.date(2026, 12, 20)

    async def close(self) -> None:
        self.closed = True

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if "SELECT date" in query and "FROM daily_bars" in query:
            self.daily_bars_queries += 1
            return [{"date": d} for d in self.bar_dates]
        if "GROUP BY session_date, expiration" in query:
            self.sessions_queries += 1
            assert len(args) == 2 and isinstance(args[1], dt.datetime)
            return [
                {"session_date": dt.date(2026, 12, 18), "expiration": self.exp0, "frame_count": 2},
                {"session_date": dt.date(2026, 12, 18), "expiration": self.exp2, "frame_count": 2},
            ]
        if "GROUP BY expiration" in query:
            self.exp_queries += 1
            return [
                {"expiration": self.exp0, "frame_count": 2},
                {"expiration": self.exp2, "frame_count": 2},
            ]
        if "GROUP BY snapshot_time" in query:
            self.timeline_queries += 1
            return [
                {"snapshot_time": self.t0, "spot_price": 6050.0},
                {"snapshot_time": self.t1, "spot_price": 6065.0},
            ]
        if "FROM spot_prices" in query:
            return [
                {"ts": self.t0 - dt.timedelta(minutes=5), "price": 15.2},
                {"ts": self.t1 - dt.timedelta(minutes=1), "price": 14.8},
            ]
        if "FROM option_chain_snapshots" in query and "snapshot_time = $3" in query:
            snap_ts = args[2]
            exp = args[1]
            if self.empty_pm_quotes:
                return [
                    {
                        "snapshot_time": snap_ts,
                        "expiration": exp,
                        "strike": 6050.0,
                        "option_type": "CALL",
                        "bid": 10.0,
                        "ask": 5.0,  # crossed -> filtered out, yielding 0 usable quotes
                        "mark": 7.5,
                        "iv": 15.0,
                        "delta": 0.5,
                        "symbol": f"SPXW  {exp:%y%m%d}C06050000",
                        "spot_price": 6050.0,
                    }
                ]
            return [
                {
                    "snapshot_time": snap_ts,
                    "expiration": exp,
                    "strike": 6050.0,
                    "option_type": "CALL",
                    "bid": 9.0,
                    "ask": 9.5,
                    "mark": 9.25,
                    "iv": 15.0,
                    "delta": 0.5,
                    "symbol": f"SPX   {exp:%y%m%d}C06050000",  # AM-settled duplicate
                    "spot_price": 6050.0,
                },
                {
                    "snapshot_time": snap_ts,
                    "expiration": exp,
                    "strike": 6050.0,
                    "option_type": "CALL",
                    "bid": 10.0,
                    "ask": 10.5,
                    "mark": 10.25,
                    "iv": 15.5,
                    "delta": 0.51,
                    "symbol": f"SPXW  {exp:%y%m%d}C06050000",  # PM-settled winner
                    "spot_price": 6050.0,
                },
            ]
        raise AssertionError(f"Unexpected fetch query: {query}")

    async def fetchval(self, query: str, *args: Any) -> Any:
        if query.strip() == "SELECT 1":
            if self.fail_ping:
                raise RuntimeError("db down")
            return 1
        if "FROM daily_bars" in query:
            return 6042.0
        if "SELECT snapshot_time" in query and "ORDER BY snapshot_time DESC" in query:
            return self.latest_ts
        if "MAX(snapshot_time)" in query:
            self.live_val_queries.append((query, args))
            return self.t1
        raise AssertionError(f"Unexpected fetchval query: {query}")

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        if "FROM spot_prices" in query:
            self.vix_row_queries.append(query)
            if self.stale_vix:
                return {"price": 19.9, "ts": args[1] - dt.timedelta(minutes=45)}
            return {"price": 14.8, "ts": args[1] - dt.timedelta(minutes=2)}
        if "FROM option_chain_snapshots" in query:
            self.live_row_queries.append(query)
            if self.empty_recent_live and len(self.live_row_queries) == 1:
                return None
            return {"snapshot_time": self.t1, "expiration": self.exp0}
        raise AssertionError(f"Unexpected fetchrow query: {query}")


def test_timescaledb_adapter_multidte_vix_pm_filter_and_live() -> None:
    pool = _FakePool()
    adapter = TimescaleDBAdapter(pool=pool)

    sessions = asyncio.run(adapter.list_sessions("SPX"))
    assert len(sessions) == 1
    assert sessions[0].expirations == ["2026-12-18", "2026-12-20"]
    assert sessions[0].frame_count == 2
    # Cached within TTL -> second call does not re-query DB.
    sessions_cached = asyncio.run(adapter.list_sessions("SPX"))
    assert len(sessions_cached) == 1
    assert pool.sessions_queries == 1

    timeline = asyncio.run(adapter.get_timeline(dt.date(2026, 12, 18)))
    assert timeline.expiration == "2026-12-18"
    assert [e["label"] for e in timeline.expirations] == ["(0) Dec 18", "(2) Dec 20"]
    assert timeline.open_spot == 6042.0
    assert timeline.high_spot == 6065.0 and timeline.high_idx == 1
    assert [f.vix for f in timeline.frames] == [15.2, 14.8]

    snap = asyncio.run(adapter.get_snapshot(dt.date(2026, 12, 18), 0))
    assert len(snap.quotes) == 1
    assert snap.quotes[0].symbol == "SPXW  261218C06050000"
    assert snap.quotes[0].mark == 10.25
    assert snap.vix == 14.8
    assert snap.vix_timestamp == pool.t0 - dt.timedelta(minutes=2)
    assert snap.iv_unit == "percent"
    assert snap.available_greeks == frozenset({"delta", "gamma", "theta", "vega"})
    assert snap.is_live is False

    live = asyncio.run(adapter.get_live_snapshot("SPX"))
    assert live.timestamp == pool.t1
    assert live.expiration == pool.exp0
    assert live.is_live is True
    assert live.iv_unit == "percent"
    assert live.available_greeks == frozenset({"delta", "gamma", "theta", "vega"})
    assert len(live.quotes) == 1
    assert live.quotes[0].symbol == "SPXW  261218C06050000"
    assert len(pool.live_row_queries) == 1
    assert "snapshot_time >= $3" in pool.live_row_queries[0]

    # When recent 7-day chunk has no rows, falls back to bounded 14-day window.
    fallback_pool = _FakePool(empty_recent_live=True)
    fallback_adapter = TimescaleDBAdapter(pool=fallback_pool)
    live_fb = asyncio.run(fallback_adapter.get_live_snapshot("SPX"))
    assert live_fb.timestamp == fallback_pool.t1
    assert len(fallback_pool.live_row_queries) == 2
    assert all("snapshot_time >= $3" in q for q in fallback_pool.live_row_queries)

    with pytest.raises(IndexError):
        asyncio.run(adapter.get_snapshot(dt.date(2026, 12, 18), 5))

    # Injected pool must not be closed by adapter.close().
    asyncio.run(adapter.close())
    assert pool.closed is False


def test_timescaledb_list_sessions_uses_fast_daily_bars_and_latest_chunk() -> None:
    pool = _FakePool(
        bar_dates=[dt.date(2026, 12, 29), dt.date(2026, 12, 28)],
        latest_ts=dt.datetime(2026, 12, 30, 20, 59, tzinfo=dt.timezone.utc),
    )
    adapter = TimescaleDBAdapter(pool=pool)

    sessions = asyncio.run(adapter.list_sessions("SPX"))
    assert [s.session_date for s in sessions] == ["2026-12-30", "2026-12-29", "2026-12-28"]
    assert pool.daily_bars_queries == 1
    assert pool.sessions_queries == 0  # skipped expensive hypertable GROUP BY

    # Cached within TTL.
    sessions_cached = asyncio.run(adapter.list_sessions("SPX"))
    assert len(sessions_cached) == 3
    assert pool.daily_bars_queries == 1


def test_timescaledb_scrub_reuses_cached_exp_and_timeline() -> None:
    pool = _FakePool()
    adapter = TimescaleDBAdapter(pool=pool)
    s_date = dt.date(2026, 12, 18)

    s0 = asyncio.run(adapter.get_snapshot(s_date, 0))
    s1 = asyncio.run(adapter.get_snapshot(s_date, 1))
    assert s0.timestamp == pool.t0
    assert s1.timestamp == pool.t1
    assert pool.exp_queries == 1
    assert pool.timeline_queries == 1


def test_timescaledb_explicit_expiration_live_lookup_is_bounded() -> None:
    pool = _FakePool()
    adapter = TimescaleDBAdapter(pool=pool)
    exp = dt.date(2026, 12, 18)

    snap = asyncio.run(adapter.get_live_snapshot("SPX", expiration=exp))
    assert snap.is_live is True
    assert len(pool.live_val_queries) == 1
    query, args = pool.live_val_queries[0]
    assert "snapshot_time >= $3" in query
    assert len(args) == 3 and isinstance(args[2], dt.datetime)


def test_timescaledb_stale_vix_returns_none_and_empty_pm_raises() -> None:
    stale_pool = _FakePool(stale_vix=True)
    stale_adapter = TimescaleDBAdapter(pool=stale_pool)
    vix, vix_ts = asyncio.run(stale_adapter._fetch_latest_vix_before(stale_pool, stale_pool.t1))
    assert (vix, vix_ts) == (None, None)
    assert "ts >= $3" in stale_pool.vix_row_queries[0]

    empty_pool = _FakePool(empty_pm_quotes=True)
    empty_adapter = TimescaleDBAdapter(pool=empty_pool)
    with pytest.raises(AdapterUnavailableError, match="PM-settled"):
        asyncio.run(empty_adapter.get_live_snapshot("SPX"))
    assert len(empty_adapter._live_cache) == 0


def test_timescaledb_ping_and_live_cache_eviction() -> None:
    ok_adapter = TimescaleDBAdapter(pool=_FakePool())
    assert asyncio.run(ok_adapter.ping()) is True

    bad_adapter = TimescaleDBAdapter(pool=_FakePool(fail_ping=True))
    assert asyncio.run(bad_adapter.ping()) is False

    evict_pool = _FakePool()
    evict_adapter = TimescaleDBAdapter(pool=evict_pool, live_cache_ttl=60.0)
    base_exp = dt.date(2026, 12, 1)
    for offset in range(20):
        asyncio.run(
            evict_adapter.get_live_snapshot("SPX", expiration=base_exp + dt.timedelta(days=offset))
        )
    assert len(evict_adapter._live_cache) == 16
    assert len(evict_adapter._live_locks) == 16
    assert ("SPX", base_exp) not in evict_adapter._live_cache
    assert ("SPX", base_exp + dt.timedelta(days=19)) in evict_adapter._live_cache


def test_timescaledb_admission_cap_raises_when_saturated() -> None:
    pool = _FakePool()
    adapter = TimescaleDBAdapter(pool=pool)

    async def _run() -> None:
        for _ in range(4):
            await adapter._admission_sem.acquire()
        try:
            with pytest.raises(AdapterUnavailableError, match="Database busy"):
                await adapter.list_sessions("SPX")
        finally:
            for _ in range(4):
                adapter._admission_sem.release()

    asyncio.run(_run())


def test_timescaledb_live_snapshot_ttl_cache_and_concurrency() -> None:
    now = 100.0
    pool = _FakePool()
    adapter = TimescaleDBAdapter(pool=pool, live_cache_ttl=4.0, clock=lambda: now)

    async def _run_concurrent() -> tuple[Any, Any]:
        return await asyncio.gather(
            adapter.get_live_snapshot("SPX"),
            adapter.get_live_snapshot("SPX"),
        )

    s1, s2 = asyncio.run(_run_concurrent())
    assert s1.timestamp == pool.t1 and s2.timestamp == pool.t1
    assert len(pool.live_row_queries) == 1

    # Within TTL -> served from cache without hitting DB.
    now = 103.5
    s3 = asyncio.run(adapter.get_live_snapshot("SPX"))
    assert s3.timestamp == pool.t1
    assert len(pool.live_row_queries) == 1

    # Past TTL -> refreshes DB.
    now = 104.0
    s4 = asyncio.run(adapter.get_live_snapshot("SPX"))
    assert s4.timestamp == pool.t1
    assert len(pool.live_row_queries) == 2


# ---------------------------------------------------------------------------
# LiveGatewayAdapter tests (TTL cache & PM filter)
# ---------------------------------------------------------------------------


class _FakeGatewayClient:
    def __init__(self, *, fail_vix: bool = False) -> None:
        self.chain_calls = 0
        self.spot_calls: list[str] = []
        self.fail_vix = fail_vix
        self.closed = False

    async def get_option_chain(self, symbol: str, expiration: dt.date) -> Any:
        self.chain_calls += 1
        await asyncio.sleep(0.01)
        price_bump = float(self.chain_calls - 1)
        contracts = [
            SimpleNamespace(
                symbol=f"SPX   {expiration:%y%m%d}C06000000",
                option_type="CALL",
                expiration=expiration,
                strike=6000.0,
                bid=1.0,
                ask=1.5,
                mark=1.25,
                volatility=15.0,
                delta=0.5,
            ),
            SimpleNamespace(
                symbol=f"SPXW  {expiration:%y%m%d}C06000000",
                option_type="CALL",
                expiration=expiration,
                strike=6000.0,
                bid=10.0 + price_bump,
                ask=10.5 + price_bump,
                mark=10.25 + price_bump,
                volatility=16.0,
                delta=0.51,
            ),
        ]
        chain = SimpleNamespace(
            symbol=symbol,
            expiration=expiration,
            underlying_price=6000.0 + price_bump,
            contracts=contracts,
            event_timestamp=dt.datetime(2026, 12, 30, 15, 0, tzinfo=dt.timezone.utc),
            gateway_received_at=None,
        )
        return SimpleNamespace(option_chain=chain)

    async def get_spot(self, symbol: str) -> Any:
        self.spot_calls.append(symbol)
        if self.fail_vix and symbol == "$VIX":
            raise RuntimeError("vix unavailable")
        return SimpleNamespace(spot=SimpleNamespace(price=17.4))

    async def close(self) -> None:
        self.closed = True


def test_live_gateway_adapter_ttl_cache_and_concurrency() -> None:
    now = 100.0
    client = _FakeGatewayClient()
    adapter = LiveGatewayAdapter(
        "http://gateway.local",
        "key-123",
        client=client,
        min_poll_seconds=5.0,
        clock=lambda: now,
    )
    exp = dt.date(2026, 12, 30)

    async def _run_concurrent() -> tuple[Any, Any]:
        return await asyncio.gather(
            adapter.get_live_snapshot("SPX", expiration=exp),
            adapter.get_live_snapshot("SPX", expiration=exp),
        )

    s1, s2 = asyncio.run(_run_concurrent())
    assert client.chain_calls == 1
    assert s1.spot == 6000.0
    assert s2.spot == 6000.0
    assert s1.vix == 17.4
    assert s1.is_live is True
    assert s1.iv_unit == "percent"
    assert s1.available_greeks == frozenset({"delta", "gamma", "theta", "vega"})
    assert s1.vix_timestamp == s1.timestamp
    assert len(s1.quotes) == 1
    assert s1.quotes[0].symbol == "SPXW  261230C06000000"

    # Within TTL window -> cached.
    now = 104.9
    s3 = asyncio.run(adapter.get_live_snapshot("SPX", expiration=exp))
    assert client.chain_calls == 1
    assert s3.spot == 6000.0

    # Past TTL window -> refreshes.
    now = 105.0
    s4 = asyncio.run(adapter.get_live_snapshot("SPX", expiration=exp))
    assert client.chain_calls == 2
    assert s4.spot == 6001.0
    assert s4.quotes[0].mark == 11.25

    assert asyncio.run(adapter.list_sessions("SPX")) == []
    with pytest.raises(AdapterUnavailableError):
        asyncio.run(adapter.get_timeline(exp))
    with pytest.raises(AdapterUnavailableError):
        asyncio.run(adapter.get_snapshot(exp, 0))


def test_live_gateway_vix_failure_is_best_effort() -> None:
    client = _FakeGatewayClient(fail_vix=True)
    adapter = LiveGatewayAdapter(
        "http://gateway.local",
        "key-123",
        client=client,
        min_poll_seconds=5.0,
    )
    snap = asyncio.run(adapter.get_live_snapshot("SPX", expiration=dt.date(2026, 12, 30)))
    assert snap.vix is None
    assert snap.spot == 6000.0


# ---------------------------------------------------------------------------
# AdapterRegistry tests
# ---------------------------------------------------------------------------


def test_adapter_registry_selection_and_sources(tmp_path: Path) -> None:
    empty = AdapterRegistry()
    with pytest.raises(AdapterUnavailableError):
        empty.get()

    pq_dir = tmp_path / "pq"
    (pq_dir / "sessions").mkdir(parents=True)
    sm_dir = tmp_path / "sm"
    sm_dir.mkdir(parents=True)

    registry = asyncio.run(
        build_default_registry(
            parquet_dir=pq_dir,
            subminute_dir=sm_dir,
            gateway_url="http://gw.local",
            gateway_api_key="test-key",
            poll_interval=7.5,
        )
    )
    assert registry.default_name == "parquet"
    assert registry.get().name == "parquet"
    assert registry.get("subminute").name == "subminute"
    assert registry.get("live_gateway").metadata()["min_poll_seconds"] == 7.5

    sources = registry.list_sources()
    assert [s["name"] for s in sources] == ["parquet", "subminute", "live_gateway"]
    assert sources[0]["default"] is True
    assert sources[1]["default"] is False

    live = registry.live_sources()
    assert [s["name"] for s in live] == ["live_gateway"]

    with pytest.raises(KeyError):
        registry.get("nonexistent")

    registry.set_default("subminute")
    assert registry.default_name == "subminute"
    with pytest.raises(KeyError):
        registry.set_default("missing")

    asyncio.run(registry.close_all())

    preferred = asyncio.run(
        build_default_registry(
            parquet_dir=pq_dir,
            subminute_dir=sm_dir,
            prefer_source="subminute",
        )
    )
    assert preferred.default_name == "subminute"
    asyncio.run(preferred.close_all())


def test_build_default_registry_gates_and_require_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pq_dir = tmp_path / "pq"
    (pq_dir / "sessions").mkdir(parents=True)
    sm_dir = tmp_path / "sm"
    sm_dir.mkdir(parents=True)

    # Gate Parquet on pyarrow availability and Subminute on enable_subminute.
    orig_find_spec = importlib.util.find_spec

    def _no_pyarrow(name: str, package: str | None = None) -> Any:
        if name == "pyarrow":
            return None
        return orig_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _no_pyarrow)

    async def _fake_create_fail(dsn: str, **kwargs: Any) -> TimescaleDBAdapter | None:
        return None

    monkeypatch.setattr(TimescaleDBAdapter, "create", _fake_create_fail)

    reg = asyncio.run(
        build_default_registry(
            parquet_dir=pq_dir,
            subminute_dir=sm_dir,
            db_dsn="postgresql://user:pass@localhost:5432/db",
            enable_subminute=False,
            require_db=True,
        )
    )
    names = [s["name"] for s in reg.list_sources()]
    assert names == ["timescaledb"]
    db = reg.get("timescaledb")
    assert isinstance(db, TimescaleDBAdapter)
    assert db._pool is None
    assert asyncio.run(db.ping()) is False
    asyncio.run(reg.close_all())
