import datetime as dt
import json
from pathlib import Path

import pytest
import zstandard

from butterfly_guy.backtest import chain_cache
from butterfly_guy.backtest.chain_cache import (
    chain_cache_path,
    entry_chain_journal_path,
    load_chain_day,
    save_entry_chain_snapshot,
    save_snapshot,
)


def test_chain_cache_path_is_partitioned_by_underlying(tmp_path):
    date = dt.date(2026, 5, 6)

    assert chain_cache_path(date, tmp_path, "SPX") == tmp_path / "SPX" / "2026-05-06.json"
    assert chain_cache_path(date, tmp_path, "NDX") == tmp_path / "NDX" / "2026-05-06.json"
    assert chain_cache_path(date, tmp_path) == tmp_path / "2026-05-06.json"


def test_save_snapshot_writes_to_underlying_cache(tmp_path):
    date = dt.date(2026, 5, 6)
    snapshot_time = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    rows = [
        {
            "underlying": "NDX",
            "strike": 28500.0,
            "option_type": "CALL",
            "bid": 1.0,
            "ask": 1.2,
            "mark": 1.1,
            "iv": 0.2,
            "delta": 0.5,
            "gamma": 0.01,
            "symbol": "NDXP  260506C28500000",
            "bid_size": 10,
            "ask_size": 10,
        }
    ]

    save_snapshot(date, snapshot_time, 28500.0, rows, cache_dir=tmp_path)

    path = tmp_path / "NDX" / "2026-05-06.jsonl"
    assert path.exists()
    assert not (tmp_path / "2026-05-06.jsonl").exists()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["ts"] == snapshot_time.isoformat()
    assert data["spot"] == 28500.0


def test_load_chain_day_falls_back_to_partitioned_spx_cache(tmp_path):
    date = dt.date(2026, 5, 6)
    snapshot_time = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    rows = [
        {
            "underlying": "SPX",
            "strike": 7350.0,
            "option_type": "CALL",
            "bid": 1.0,
            "ask": 1.2,
            "mark": 1.1,
        }
    ]

    save_snapshot(date, snapshot_time, 7350.0, rows, cache_dir=tmp_path)

    chains = load_chain_day(date, cache_dir=tmp_path)
    assert chains is not None
    assert list(chains.keys()) == [snapshot_time]


def test_load_chain_day_preserves_explicit_underlying(tmp_path):
    date = dt.date(2026, 5, 6)
    snapshot_time = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    save_snapshot(
        date,
        snapshot_time,
        28500.0,
        [
            {
                "underlying": "NDX",
                "strike": 28500.0,
                "option_type": "CALL",
                "bid": 1.0,
                "ask": 1.2,
                "mark": 1.1,
            }
        ],
        cache_dir=tmp_path,
    )

    chains = load_chain_day(date, cache_dir=tmp_path, underlying="NDX")

    assert chains is not None
    assert chains[snapshot_time][0].underlying == "NDX"


def test_load_chain_day_skips_corrupt_legacy_cache(tmp_path):
    date = dt.date(2026, 5, 6)
    snapshot_time = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    legacy_path = tmp_path / "2026-05-06.json"
    legacy_path.write_text('{"snapshots": {}} trailing', encoding="utf-8")
    rows = [
        {
            "underlying": "SPX",
            "strike": 7350.0,
            "option_type": "CALL",
            "bid": 1.0,
            "ask": 1.2,
            "mark": 1.1,
        }
    ]
    save_snapshot(date, snapshot_time, 7350.0, rows, cache_dir=tmp_path)

    chains = load_chain_day(date, cache_dir=tmp_path)
    assert chains is not None
    assert list(chains.keys()) == [snapshot_time]


_SPX_ROWS = [
    {
        "underlying": "SPX",
        "strike": 7350.0,
        "option_type": "CALL",
        "bid": 1.0,
        "ask": 1.2,
        "mark": 1.1,
    }
]


def test_save_snapshot_appends_one_line_per_snapshot(tmp_path):
    date = dt.date(2026, 5, 6)
    first = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    second = first + dt.timedelta(minutes=1)

    save_snapshot(date, first, 7350.0, _SPX_ROWS, cache_dir=tmp_path)
    path = tmp_path / "SPX" / "2026-05-06.jsonl"
    first_bytes = path.read_bytes()
    save_snapshot(date, second, 7351.0, _SPX_ROWS, cache_dir=tmp_path)

    assert path.read_bytes().startswith(first_bytes)
    chains = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")
    assert chains is not None
    assert sorted(chains.keys()) == [first, second]


def test_load_chain_day_skips_truncated_line_and_keeps_later_snapshots(tmp_path):
    date = dt.date(2026, 5, 6)
    first = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    third = first + dt.timedelta(minutes=2)
    save_snapshot(date, first, 7350.0, _SPX_ROWS, cache_dir=tmp_path)
    path = tmp_path / "SPX" / "2026-05-06.jsonl"
    with path.open("ab") as f:
        f.write(b'{"ts": "2026-05-06T14:31:00+00:00", "spot": 73')  # interrupted append

    save_snapshot(date, third, 7352.0, _SPX_ROWS, cache_dir=tmp_path)

    chains = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")
    assert chains is not None
    assert sorted(chains.keys()) == [first, third]


def test_load_chain_day_merges_legacy_json_with_jsonl(tmp_path):
    date = dt.date(2026, 5, 6)
    legacy_ts = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    new_ts = legacy_ts + dt.timedelta(minutes=1)
    legacy_path = chain_cache_path(date, tmp_path, "SPX")
    legacy_path.parent.mkdir(parents=True)
    legacy_quote = {"strike": 7350.0, "type": "CALL", "bid": 1.0, "ask": 1.2, "mark": 1.1}
    legacy_path.write_text(
        json.dumps(
            {
                "date": date.isoformat(),
                "snapshots": {
                    legacy_ts.isoformat(): {"spot": 7350.0, "quotes": [legacy_quote]}
                },
            }
        ),
        encoding="utf-8",
    )
    save_snapshot(date, new_ts, 7351.0, _SPX_ROWS, cache_dir=tmp_path)

    chains = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")

    assert chains is not None
    assert sorted(chains.keys()) == [legacy_ts, new_ts]


def _compress(path):
    zst = path.with_name(path.name + ".zst")
    zst.write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
    path.unlink()
    return zst


def test_load_chain_day_reads_compressed_journal_and_legacy_json(tmp_path):
    date = dt.date(2026, 5, 6)
    legacy_ts = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    new_ts = legacy_ts + dt.timedelta(minutes=1)
    legacy_path = chain_cache_path(date, tmp_path, "SPX")
    legacy_path.parent.mkdir(parents=True)
    legacy_quote = {"strike": 7350.0, "type": "CALL", "bid": 1.0, "ask": 1.2, "mark": 1.1}
    legacy_path.write_text(
        json.dumps(
            {"snapshots": {legacy_ts.isoformat(): {"spot": 7350.0, "quotes": [legacy_quote]}}}
        ),
        encoding="utf-8",
    )
    save_snapshot(date, new_ts, 7351.0, _SPX_ROWS, cache_dir=tmp_path)
    plain = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")

    _compress(legacy_path)
    _compress(legacy_path.with_suffix(".jsonl"))

    assert load_chain_day(date, cache_dir=tmp_path, underlying="SPX") == plain


def test_load_chain_day_merges_compressed_and_plain_journal(tmp_path):
    date = dt.date(2026, 5, 6)
    first = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    second = first + dt.timedelta(minutes=1)
    save_snapshot(date, first, 7350.0, _SPX_ROWS, cache_dir=tmp_path)
    _compress(tmp_path / "SPX" / "2026-05-06.jsonl")
    save_snapshot(date, second, 7351.0, _SPX_ROWS, cache_dir=tmp_path)

    chains = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")

    assert chains is not None
    assert sorted(chains.keys()) == [first, second]


def test_load_chain_day_rejects_truncated_compressed_journal(tmp_path):
    date = dt.date(2026, 5, 6)
    first = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    for i in range(200):
        save_snapshot(date, first + dt.timedelta(minutes=i), 7350.0, _SPX_ROWS, cache_dir=tmp_path)
    path = tmp_path / "SPX" / "2026-05-06.jsonl"
    zst = path.with_name(path.name + ".zst")
    data = path.read_bytes()
    zst.write_bytes(zstandard.ZstdCompressor(write_checksum=True).compress(data)[:-1])
    path.unlink()

    with pytest.raises(zstandard.ZstdError, match="truncated"):
        load_chain_day(date, cache_dir=tmp_path, underlying="SPX")


def test_load_chain_day_retries_when_plain_file_is_compressed_mid_read(tmp_path, monkeypatch):
    date = dt.date(2026, 5, 6)
    first = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    save_snapshot(date, first, 7350.0, _SPX_ROWS, cache_dir=tmp_path)
    path = tmp_path / "SPX" / "2026-05-06.jsonl"
    real_open = chain_cache._open_text

    def compress_then_open(p):
        if p == path and p.exists():
            _compress(p)  # nightly job replaces the file after it was discovered
        return real_open(p)

    monkeypatch.setattr(chain_cache, "_open_text", compress_then_open)

    chains = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")

    assert chains is not None
    assert list(chains.keys()) == [first]


def test_load_chain_day_rediscovers_each_format_compressed_mid_read(tmp_path, monkeypatch):
    date = dt.date(2026, 5, 6)
    legacy_ts = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    new_ts = legacy_ts + dt.timedelta(minutes=1)
    legacy_path = chain_cache_path(date, tmp_path, "SPX")
    legacy_path.parent.mkdir(parents=True)
    legacy_quote = {"strike": 7350.0, "type": "CALL", "bid": 1.0, "ask": 1.2, "mark": 1.1}
    legacy_path.write_text(
        json.dumps(
            {"snapshots": {legacy_ts.isoformat(): {"spot": 7350.0, "quotes": [legacy_quote]}}}
        ),
        encoding="utf-8",
    )
    save_snapshot(date, new_ts, 7351.0, _SPX_ROWS, cache_dir=tmp_path)
    journal = legacy_path.with_suffix(".jsonl")
    real_open = chain_cache._open_text
    pending = {legacy_path, journal}

    def compress_then_open(p):
        if p in pending:  # each format is compressed just as it is about to be read
            pending.discard(p)
            _compress(p)
        return real_open(p)

    monkeypatch.setattr(chain_cache, "_open_text", compress_then_open)

    chains = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")

    assert not pending
    assert chains is not None
    assert sorted(chains.keys()) == [legacy_ts, new_ts]


def test_load_chain_day_finds_day_compressed_between_existence_checks(tmp_path, monkeypatch):
    date = dt.date(2026, 5, 6)
    first = dt.datetime(2026, 5, 6, 14, 30, tzinfo=dt.timezone.utc)
    save_snapshot(date, first, 7350.0, _SPX_ROWS, cache_dir=tmp_path)
    journal = tmp_path / "SPX" / "2026-05-06.jsonl"
    day_files = {journal, journal.with_name(journal.name + ".zst")}
    real_exists = Path.exists
    pending = [True]

    def exists_then_compress(self, *args, **kwargs):
        result = real_exists(self, *args, **kwargs)
        if self in day_files and pending:  # compression finishes after the first check
            pending.clear()
            _compress(journal)
        return result

    monkeypatch.setattr(Path, "exists", exists_then_compress)

    chains = load_chain_day(date, cache_dir=tmp_path, underlying="SPX")

    assert not pending
    assert chains is not None
    assert list(chains.keys()) == [first]


def test_save_entry_chain_snapshot_isolated_from_collector_cache(tmp_path):
    date = dt.date(2026, 12, 18)
    other_date = dt.date(2026, 12, 21)
    fetched = dt.datetime(2026, 12, 18, 15, 0, 5, tzinfo=dt.timezone.utc)
    spot_ts = fetched + dt.timedelta(milliseconds=250)
    vix_ts = fetched - dt.timedelta(seconds=2)
    path = entry_chain_journal_path(date, tmp_path, "SPX")
    assert path == tmp_path / "SPX" / "entry" / "2026-12-18.jsonl"
    path.parent.mkdir(parents=True)
    # Simulate a truncated prior write with no trailing newline.
    path.write_text('{"truncated": true', encoding="utf-8")

    chain_data = {
        "callExpDateMap": {
            f"{date}:0": {
                "7300.0": [
                    {
                        "symbol": "SPXW  261218C07300000",
                        "bid": 5.0,
                        "ask": 5.2,
                        "mark": 5.1,
                        "last": 5.05,
                        "bidSize": 10,
                        "askSize": 12,
                        "totalVolume": 100,
                        "openInterest": 250,
                        "volatility": 18.5,
                        "delta": 0.45,
                        "gamma": 0.02,
                        "quoteTimeInLong": 1797606004800,
                        "settlementType": "P",
                    }
                ]
            },
            f"{other_date}:3": {
                "7300.0": [{"symbol": "SPXW  261221C07300000", "bid": 9.0, "ask": 9.5}]
            },
        },
        "putExpDateMap": {
            f"{date}:0": {
                "7200.0": [
                    {
                        "symbol": "SPXW  261218P07200000",
                        "bid": 2.0,
                        "ask": 2.1,
                        "mark": 2.05,
                        "quoteTimeInLong": 1797606004900,
                    }
                ]
            }
        },
    }

    written = save_entry_chain_snapshot(
        date,
        chain_fetched_at=fetched,
        spot_fetched_at=spot_ts,
        spot=7250.25,
        vix=19.4,
        vix_timestamp=vix_ts,
        direction="CALL",
        step=0,
        entry_pricing="mid_walk",
        chain_data=chain_data,
        underlying="SPX",
        cache_dir=tmp_path,
    )

    assert written == path
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    snap = json.loads(lines[1])
    assert snap["ts"] == fetched.isoformat()
    assert snap["spot_ts"] == spot_ts.isoformat()
    assert snap["spot"] == 7250.25
    assert snap["vix"] == 19.4
    assert snap["vix_ts"] == vix_ts.isoformat()
    assert (snap["direction"], snap["step"], snap["entry_pricing"]) == ("CALL", 0, "mid_walk")
    assert snap["underlying"] == "SPX"
    assert snap["expiration"] == "2026-12-18"
    assert [q["symbol"] for q in snap["quotes"]] == [
        "SPXW  261218C07300000",
        "SPXW  261218P07200000",
    ]
    assert snap["quotes"][0]["quote_time_ms"] == 1797606004800
    assert snap["quotes"][0]["bid"] == 5.0
    assert snap["quotes"][0]["ask"] == 5.2
    assert snap["quotes"][0]["settlement_type"] == "P"
    # Collector loader must never pick up entry/ files.
    assert load_chain_day(date, cache_dir=tmp_path, underlying="SPX") is None
