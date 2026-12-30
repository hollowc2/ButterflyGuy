"""Version 1 private journal for opt-in SPX paper entry.

Capture starts at the pre-loop VIX gate, after upstream eligibility and direction
checks. The date names the SPX session. Within each cycle, require the start
record, contiguous sequences, the expected number of attempts and a complete
end record before using it as evidence. A missing end or interrupted cycle
means unknown. The queue is best effort and shutdown can leave gaps.

Chain completion is the local receipt of the grouped leg data. Spot completion
makes the final fetch available to selection. Quote event labels and the VIX
observation timestamp are distinct from local receipt and cutoff. Exchange
availability is unknown. Use the raw groups and ordered selector quotes together
to investigate exclusions offline. No per-leg rejection classification is run
on the entry path.

The producer hands off fresh provider snapshots and read-only selector inputs.
The writer drops malformed records or records it cannot persist. The optional
PAPER_ENTRY_BUILD_ID accepts a Git SHA or image digest. Retention and broader
offline replay are outside this recorder.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import stat
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from butterfly_guy.core.config import AppConfig
from butterfly_guy.core.logging import get_logger
from butterfly_guy.data.schemas import ButterflyCandidate
from butterfly_guy.strategy.entry_selection import ENTRY_STRATEGY_VERSION

log = get_logger(__name__)
PAPER_JOURNAL = Path("data/chains/SPX/paper_entry")
_CONTRACT_FIELDS = frozenset(
    {
        "symbol",
        "putCall",
        "strikePrice",
        "expirationDate",
        "settlementType",
        "bid",
        "ask",
        "mark",
        "last",
        "bidSize",
        "askSize",
        "totalVolume",
        "openInterest",
        "volatility",
        "delta",
        "gamma",
        "theta",
        "vega",
        "quoteTimeInLong",
    }
)
_ENTRY_FIELDS = ("max_vix_age_seconds", "max_chain_snapshot_age_seconds", "live_require_leg_bids")
_EXECUTION_FIELDS = (
    "paper_max_entry_debit",
    "entry_pricing",
    "price_ladder_steps",
    "price_ladder_step",
    "entry_walk_interval_seconds",
    "entry_walk_timeout_seconds",
    "retry_interval_seconds",
    "paper_fill_buffer",
    "paper_slippage_per_spread",
    "paper_commission_per_contract",
    "paper_min_oi_per_leg",
)


def settings_snapshot(config: AppConfig) -> dict[str, Any]:
    """Copy only small, allowed settings while the cycle owns their values."""
    strategy = config.strategy
    buckets = strategy.vix_width_buckets
    return {
        "selector_version": ENTRY_STRATEGY_VERSION,
        "selection_method": config.entry.strike_selection_method,
        "center_tolerance": config.entry.center_tolerance,
        "strategy": {
            "underlying": strategy.underlying,
            "wing_widths": tuple(strategy.wing_widths),
            "vix_width_buckets": None
            if buckets is None
            else [
                {"vix_max": bucket.vix_max, "widths": tuple(bucket.widths)} for bucket in buckets
            ],
            "spot_range": strategy.spot_range,
            "min_debit": strategy.min_debit,
            "rr_min": strategy.rr_min,
            "rr_max": strategy.rr_max,
            "rr_target": strategy.rr_target,
            "max_cost_per_width": dict(strategy.max_cost_per_width),
        },
        "entry": {key: getattr(config.entry, key) for key in _ENTRY_FIELDS},
        "execution": {key: getattr(config.execution, key) for key in _EXECUTION_FIELDS},
    }


def fly_snapshot(fly: ButterflyCandidate | None) -> dict[str, Any] | None:
    if fly is None:
        return None
    return {
        "direction": fly.direction,
        "width": fly.wing_width,
        "strikes": (fly.lower_strike, fly.center_strike, fly.upper_strike),
        "symbols": (fly.lower_symbol, fly.center_symbol, fly.upper_symbol),
        "mark": fly.cost,
        "ask": fly.ask,
        "reward_risk": fly.reward_risk,
    }


def _grouped_chain(chain: dict) -> dict:
    # Insertion order is replay input. Omitted maps/fields and explicit nulls
    # retain their original shape, including empty groups and duplicate strikes.
    return {
        side: None
        if chain[side] is None
        else {
            expiry: {
                strike: None
                if contracts is None
                else [
                    {
                        k: v
                        for k, v in contract.items()
                        if k in _CONTRACT_FIELDS and type(v) in (str, int, float, bool, type(None))
                    }
                    for contract in contracts
                ]
                for strike, contracts in strikes.items()
            }
            for expiry, strikes in chain[side].items()
        }
        for side in ("callExpDateMap", "putExpDateMap")
        if side in chain
    }


def _json(value: Any, *, sort_keys: bool = False) -> str:
    def _default(stamp: Any) -> Any:
        if isinstance(stamp, dt.datetime):
            if stamp.tzinfo is not None:
                stamp = stamp.astimezone(dt.timezone.utc)
            return stamp.isoformat()
        if isinstance(stamp, dt.date):
            return stamp.isoformat()
        raise TypeError(f"Object of type {type(stamp).__name__} is not JSON serializable")

    return json.dumps(
        value,
        separators=(",", ":"),
        sort_keys=sort_keys,
        allow_nan=False,
        default=_default,
    )


def _check_private(info: os.stat_result) -> None:
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("paper journal must be private")


def _append(root: Path, date: dt.date, record: dict) -> None:
    import fcntl

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_private(os.fstat(directory))
        fd = os.open(
            f"{date}.jsonl",
            os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory,
        )
        try:
            info = os.fstat(fd)
            _check_private(info)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("paper journal must be a private regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)
            start = os.lseek(fd, 0, os.SEEK_END)
            try:
                # A separator lets readers recover after a process dies during a write.
                separator = "\n" if start and os.pread(fd, 1, start - 1) != b"\n" else ""
                data = (separator + _json(record) + "\n").encode()
                if os.write(fd, data) != len(data):
                    raise OSError("short paper journal write")
                os.fsync(fd)
            except Exception:
                os.ftruncate(fd, start)
                raise
        finally:
            os.close(fd)
    finally:
        os.close(directory)


class PaperEntryWriter:
    """One drain per service, with a bound including the in-flight write."""

    def __init__(self, root: Path = PAPER_JOURNAL, *, capacity: int = 8) -> None:
        self.root = root
        self.capacity = capacity
        build_id = os.environ.get("PAPER_ENTRY_BUILD_ID", "")
        self.build_id = (
            build_id if re.fullmatch(r"(?:[0-9a-f]{40}|sha256:[0-9a-f]{64})", build_id) else None
        )
        self.pending: deque[tuple[PaperEntryCycle, dict]] = deque()
        self.task: asyncio.Task | None = None
        self.dropped = 0
        self.failures = 0
        self.closed = False

    def offer(self, cycle: PaperEntryCycle, row: dict) -> None:
        try:
            if self.closed or len(self.pending) >= self.capacity:
                cycle.incomplete = True
                self.dropped += 1
                return
            if self.task is None:
                self.task = asyncio.create_task(self._drain())
            self.pending.append((cycle, row))
        except Exception:
            try:
                cycle.incomplete = True
            except Exception:
                pass
            self.failures += 1
            self.dropped += 1
            log.warning("paper_entry_capture_offer_failed", failures=self.failures)

    async def _drain(self) -> None:
        try:
            while self.pending:
                cycle, row = self.pending[0]
                try:
                    if row["type"] == "end":
                        row["complete"] = row["complete"] and not cycle.incomplete
                    await asyncio.to_thread(self._write, cycle, row)
                except asyncio.CancelledError:
                    self.closed = True
                    cycle.incomplete = True
                    self.dropped += 1
                    raise
                except Exception:
                    self.failures += 1
                    cycle.incomplete = True
                    log.warning("paper_entry_capture_write_failed", failures=self.failures)
                finally:
                    self.pending.popleft()
        finally:
            if self.pending:
                for cycle, _ in self.pending:
                    cycle.incomplete = True
                self.dropped += len(self.pending)
                self.pending.clear()
            self.task = None
            if self.dropped:
                log.warning("paper_entry_capture_dropped", dropped=self.dropped)

    def _write(self, cycle: PaperEntryCycle, row: dict) -> None:
        if row["type"] == "cycle":
            settings = row["settings"]
            row["config_sha256"] = hashlib.sha256(
                _json(settings, sort_keys=True).encode()
            ).hexdigest()
            context = {
                key: row[key]
                for key in (
                    "config_sha256",
                    "direction",
                    "vix",
                    "vix_timestamp",
                    "previous_close",
                    "session_open",
                )
            }
            cycle.context_sha256 = hashlib.sha256(_json(context).encode()).hexdigest()
        elif row["type"] == "attempt":
            row["context_sha256"] = cycle.context_sha256
            raw = row["raw_chain"]
            row["raw_chain"] = _grouped_chain(raw) if raw is not None else None
            quotes = row["selector_quotes"]
            row["selector_quotes"] = [asdict(q) for q in quotes] if quotes is not None else None
            inputs = {key: row[key] for key in ("raw_chain", "spot", "context_sha256")}
            row["raw_input_sha256"] = hashlib.sha256(_json(inputs).encode()).hexdigest()
        assert cycle.date is not None
        _append(self.root, cycle.date, row)

    async def wait(self) -> None:
        if self.task is not None:
            await asyncio.shield(self.task)

    def close(self) -> None:
        """Stop admitting work. Already accepted rows can finish without owning the service."""
        try:
            self.closed = True
        except Exception:
            self.failures += 1
            try:
                for cycle, _ in self.pending:
                    cycle.incomplete = True
            except Exception:
                pass
            log.warning("paper_entry_capture_close_failed", failures=self.failures)


class PaperEntryCycle:
    """Created per invocation. Records begin only at the VIX gate."""

    def __init__(self, writer: PaperEntryWriter) -> None:
        self.writer = writer
        self.date: dt.date | None = None
        self.cycle_id = uuid4().hex
        self.sequence = 0
        self.attempt_count = 0
        self.incomplete = False
        self.disabled = False
        self.attempt: dict | None = None
        self.outcome = "interrupted"
        self.context_sha256: str | None = None

    def _fail(self, operation: str) -> None:
        self.incomplete = True
        failures: int | None = None
        try:
            self.writer.failures += 1
            failures = self.writer.failures
        except Exception:
            pass
        log.warning("paper_entry_capture_cycle_failed", operation=operation, failures=failures)

    def _emit(self, kind: str, fields: dict) -> None:
        self.writer.offer(
            self,
            {
                "schema_version": 1,
                "type": kind,
                "session_id": f"SPX:{self.date}",
                "cycle_id": self.cycle_id,
                "sequence": self.sequence,
                **fields,
            },
        )
        self.sequence += 1

    def begin(self, date: dt.date, config: AppConfig, **context: Any) -> None:
        self.date = date
        try:
            settings = settings_snapshot(config)
            self._emit(
                "cycle",
                {"build_id": self.writer.build_id, "settings": settings, **context},
            )
        except Exception:
            self._fail("begin")

    def next_attempt(self, step: int) -> dict | None:
        try:
            self._flush_attempt()
            attempt = {
                "attempt_id": f"{self.cycle_id}:{step}",
                "step": step,
                "raw_chain": None,
                "selector_quotes": None,
                "selector_cutoff": None,
                "chain_fetch_started_at": None,
                "chain_fetched_at": None,
                "spot_fetch_started_at": None,
                "spot_fetched_at": None,
                "inputs_available_at": None,
                "spot": None,
                "reason": "interrupted",
            }
            self.attempt_count += 1
            self.attempt = attempt
            return attempt
        except Exception:
            self._fail("next_attempt")
            self.attempt = None
            return None

    def _flush_attempt(self) -> None:
        try:
            if self.attempt is not None:
                attempt = self.attempt
                self._emit("attempt", attempt)
                self.attempt = None
        except Exception:
            self._fail("flush_attempt")
            self.attempt = None

    def finish(self, *, interrupted: bool) -> None:
        try:
            if self.date is None:
                return
            self._flush_attempt()
            self._emit(
                "end",
                {
                    "outcome": "interrupted" if interrupted else self.outcome,
                    "attempt_count": self.attempt_count,
                    "complete": not interrupted
                    and self.outcome != "interrupted"
                    and not self.incomplete,
                },
            )
        except Exception:
            self._fail("finish")
