"""Real option chain cache — per-day snapshots from the live collector.

Format: data/chains/<UNDERLYING>/YYYY-MM-DD.jsonl, one snapshot per line:
  {"ts": "2026-03-10T14:30:00+00:00", "spot": 6803.88,
   "quotes": [{"strike": 6800, "type": "CALL", "bid": 5.2, "ask": 5.4, "mark": 5.3,
               "iv": 0.15, "delta": 0.85, "gamma": 0.02, "symbol": "SPXW..."}, ...]}

The collector appends one line per snapshot, so a write never rewrites earlier
snapshots, and a crash mid-append can only damage the last line, which the
loader skips.

Legacy days use data/chains/[<UNDERLYING>/]YYYY-MM-DD.json:
  {"date": "2026-03-10", "snapshots": {"<ts>": {"spot": ..., "quotes": [...]}}}
The loader reads both and merges them.

Finished days are compressed to YYYY-MM-DD.json[l].zst by tools/compress_chains.py;
the loader reads a day's plain and compressed files alike.

Simulation uses real quotes when available, falls back to synthetic otherwise.
"""

from __future__ import annotations

import bisect
import datetime as dt
import io
import json
from pathlib import Path
from typing import IO, Callable

import zstandard

from butterfly_guy.data.schemas import OptionQuote

CHAIN_CACHE_DIR = Path("data/chains")


class ChainDay(dict):
    """dict of {UTC datetime: OptionQuote list} with a pre-sorted key index for O(log n) lookups."""

    _sorted_keys: list

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sorted_keys = sorted(self.keys())


def chain_cache_path(
    date: dt.date,
    cache_dir: Path = CHAIN_CACHE_DIR,
    underlying: str | None = None,
) -> Path:
    if underlying:
        return cache_dir / underlying.upper() / f"{date.isoformat()}.json"
    return cache_dir / f"{date.isoformat()}.json"


def chain_journal_path(
    date: dt.date,
    cache_dir: Path = CHAIN_CACHE_DIR,
    underlying: str | None = None,
) -> Path:
    return chain_cache_path(date, cache_dir, underlying).with_suffix(".jsonl")


def entry_chain_journal_path(
    date: dt.date,
    cache_dir: Path = CHAIN_CACHE_DIR,
    underlying: str | None = None,
) -> Path:
    """Path for opt-in raw live entry-attempt chain snapshots.

    Stored under an ``entry/`` subdirectory so ``load_chain_day`` never mixes
    entry attempts with 1-minute collector snapshots while ``compress_chains``
    still discovers and compresses finished files after 7 days.
    """
    if underlying:
        return cache_dir / underlying.upper() / "entry" / f"{date.isoformat()}.jsonl"
    return cache_dir / "entry" / f"{date.isoformat()}.jsonl"


def _append_jsonl_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        # If a previous append was cut off, start on a fresh line so only the
        # damaged snapshot is lost.
        if f.tell() > 0:
            f.seek(-1, 2)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write(line.encode("utf-8") + b"\n")


def save_snapshot(
    date: dt.date,
    snapshot_time: dt.datetime,
    spot: float,
    rows: list[dict],
    cache_dir: Path = CHAIN_CACHE_DIR,
    underlying: str | None = None,
) -> None:
    """Append one chain snapshot to the day's JSONL cache file.

    Called by the collector after each successful chain fetch (off the event
    loop). rows is the list of parsed option rows (same format as
    bulk_insert_snapshot).
    """
    if underlying is None and rows:
        underlying = rows[0].get("underlying")
    path = chain_journal_path(date, cache_dir, underlying)

    quotes = [
        {
            "strike": r["strike"],
            "type": r["option_type"],
            "bid": r.get("bid") or 0.0,
            "ask": r.get("ask") or 0.0,
            "mark": r.get("mark") or 0.0,
            "iv": r.get("iv") or 0.0,
            "delta": r.get("delta") or 0.0,
            "gamma": r.get("gamma") or 0.0,
            "symbol": r.get("symbol") or "",
            "bid_size": r.get("bid_size") or 0,
            "ask_size": r.get("ask_size") or 0,
        }
        for r in rows
    ]
    line = json.dumps({"ts": snapshot_time.isoformat(), "spot": spot, "quotes": quotes})
    _append_jsonl_line(path, line)


def save_entry_chain_snapshot(
    date: dt.date,
    *,
    chain_fetched_at: dt.datetime,
    spot_fetched_at: dt.datetime,
    spot: float,
    vix: float | None,
    vix_timestamp: dt.datetime | None,
    direction: str,
    step: int,
    entry_pricing: str,
    chain_data: dict,
    underlying: str,
    cache_dir: Path = CHAIN_CACHE_DIR,
) -> Path:
    """Append one raw live entry-attempt chain snapshot to the entry JSONL journal."""
    exp_str = str(date)
    quotes: list[dict] = []
    for option_type, map_key in (("CALL", "callExpDateMap"), ("PUT", "putExpDateMap")):
        exp_map = chain_data.get(map_key) or {}
        for exp_key, strikes in exp_map.items():
            if exp_key.split(":", 1)[0] != exp_str:
                continue
            for strike_str, options in (strikes or {}).items():
                for opt in options or ():
                    quotes.append(
                        {
                            "strike": float(strike_str),
                            "type": option_type,
                            "symbol": opt.get("symbol") or "",
                            "bid": opt.get("bid"),
                            "ask": opt.get("ask"),
                            "mark": opt.get("mark"),
                            "last": opt.get("last"),
                            "bid_size": opt.get("bidSize"),
                            "ask_size": opt.get("askSize"),
                            "volume": opt.get("totalVolume"),
                            "open_interest": opt.get("openInterest"),
                            "iv": opt.get("volatility"),
                            "delta": opt.get("delta"),
                            "gamma": opt.get("gamma"),
                            "quote_time_ms": opt.get("quoteTimeInLong"),
                            "settlement_type": opt.get("settlementType"),
                        }
                    )

    payload = {
        "ts": chain_fetched_at.isoformat(),
        "spot_ts": spot_fetched_at.isoformat(),
        "spot": spot,
        "vix": vix,
        "vix_ts": vix_timestamp.isoformat() if vix_timestamp is not None else None,
        "direction": direction,
        "step": step,
        "entry_pricing": entry_pricing,
        "expiration": exp_str,
        "underlying": underlying,
        "quotes": quotes,
    }
    path = entry_chain_journal_path(date, cache_dir, underlying)
    _append_jsonl_line(path, json.dumps(payload))
    return path


def _existing_files(path: Path) -> list[Path]:
    """path's zstd-compressed copy and path itself, whichever exist.

    path is checked first: compress_chains publishes the .zst before deleting path,
    so a day compressed between the two checks still shows up.
    """
    plain_exists = path.exists()
    zst = path.with_name(path.name + ".zst")
    return [p for p, exists in ((zst, zst.exists()), (path, plain_exists)) if exists]


def _open_text(path: Path) -> IO[str]:
    if path.suffix == ".zst":
        # decompressobj, unlike stream_reader, reports whether the frame (and its
        # checksum) was complete, so a truncated file raises instead of losing snapshots.
        decompressor = zstandard.ZstdDecompressor().decompressobj()
        data = decompressor.decompress(path.read_bytes())
        if not decompressor.eof:
            raise zstandard.ZstdError(f"{path}: truncated zstd frame")
        return io.StringIO(data.decode("utf-8"))
    return path.open(encoding="utf-8")


def _read_legacy(path: Path) -> dict[str, dict] | None:
    try:
        with _open_text(path) as f:
            return dict(json.load(f)["snapshots"])
    except json.JSONDecodeError:
        return None


def _read_journal(path: Path) -> dict[str, dict]:
    snapshots: dict[str, dict] = {}
    with _open_text(path) as f:
        for raw in f:
            try:
                snap = json.loads(raw)
            except json.JSONDecodeError:
                continue  # truncated line from an interrupted append
            snapshots[snap["ts"]] = snap
    return snapshots


def _read_each(path: Path, read: Callable[[Path], dict[str, dict] | None]) -> list:
    """read() each of path and its .zst copy that exist."""
    try:
        return [read(p) for p in _existing_files(path)]
    except FileNotFoundError:
        # tools/compress_chains.py replaced path with its .zst mid-read; the .zst is
        # in place before path is deleted and is never moved, so rediscovery sees it.
        return [read(p) for p in _existing_files(path)]


def _read_snapshots(json_path: Path) -> dict[str, dict] | None:
    """Read legacy JSON and JSONL snapshots for one day; None if neither is readable."""
    snapshots: dict[str, dict] | None = None
    for day in _read_each(json_path, _read_legacy) + _read_each(
        json_path.with_suffix(".jsonl"), _read_journal
    ):
        if day is not None:
            snapshots = (snapshots or {}) | day
    return snapshots


def load_chain_day(
    date: dt.date,
    cache_dir: Path = CHAIN_CACHE_DIR,
    underlying: str | None = None,
) -> dict[dt.datetime, list[OptionQuote]] | None:
    """Load all chain snapshots for a day.

    Returns dict of UTC datetime -> list[OptionQuote], or None if no cache file.
    The simulation engine calls this once per day and uses nearest-prior snapshot
    at each bar instead of generating a synthetic chain.
    """
    paths = [chain_cache_path(date, cache_dir, underlying)]
    if underlying is None:
        paths.append(chain_cache_path(date, cache_dir, "SPX"))

    snapshots = None
    for path in paths:
        snapshots = _read_snapshots(path)
        if snapshots is not None:
            break
    if snapshots is None:
        return None
    result: dict[dt.datetime, list[OptionQuote]] = {}

    for ts_str, snap in snapshots.items():
        ts = dt.datetime.fromisoformat(ts_str)
        quotes = [
            OptionQuote(
                symbol=q.get("symbol") or f"REAL_{q['type'][0]}{int(q['strike'])}",
                underlying=underlying or "SPX",
                expiration=date,
                strike=q["strike"],
                option_type=q["type"],
                bid=float(q["bid"]),
                ask=float(q["ask"]),
                mark=float(q["mark"]),
                iv=float(q.get("iv") or 0.0),
                delta=float(q.get("delta") or 0.0),
                gamma=float(q.get("gamma") or 0.0),
                bid_size=int(q.get("bid_size") or 0),
                ask_size=int(q.get("ask_size") or 0),
            )
            for q in snap["quotes"]
            if q.get("mark") is not None
        ]
        result[ts] = quotes

    return ChainDay(result) if result else None


def nearest_snapshot(
    chains: dict[dt.datetime, list[OptionQuote]],
    bar_ts: dt.datetime,
) -> list[OptionQuote] | None:
    """Return quotes from the most recent snapshot at or before bar_ts."""
    if isinstance(chains, ChainDay):
        keys = chains._sorted_keys
        i = bisect.bisect_right(keys, bar_ts) - 1
        return chains[keys[i]] if i >= 0 else None
    candidates = [ts for ts in chains if ts <= bar_ts]
    return chains[max(candidates)] if candidates else None
