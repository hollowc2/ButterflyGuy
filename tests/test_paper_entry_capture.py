"""Synthetic-only tests of the paper journal and its entry-service boundary."""

import asyncio
import datetime as dt
import json
import stat
from dataclasses import asdict
from itertools import count
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from butterfly_guy.core.config import AppConfig, EntrySettings, ExecutionSettings, VixWidthBucket
from butterfly_guy.services import paper_entry_capture as capture
from butterfly_guy.services import trade_service
from butterfly_guy.strategy.entry_selection import select_entry_candidate

DATE = dt.date(2026, 12, 18)
NOW = dt.datetime(2026, 12, 18, 15, tzinfo=dt.timezone.utc)


@pytest.fixture
def setup(monkeypatch, tmp_path):
    ticks = count()

    def clock_utc():
        return NOW + dt.timedelta(milliseconds=next(ticks))

    def clock_eastern():
        return clock_utc().astimezone(trade_service.EASTERN)

    monkeypatch.setattr(trade_service, "now_eastern", clock_eastern)
    monkeypatch.setattr(trade_service, "now_utc", clock_utc)
    monkeypatch.setattr(trade_service, "get_0dte_expiration", lambda: DATE)
    monkeypatch.setattr(trade_service, "time_in_window", lambda *_: True)
    monkeypatch.setattr(trade_service, "session_date", lambda: DATE)
    monkeypatch.setenv("PAPER_ENTRY_BUILD_ID", "a" * 40)
    root = tmp_path / "journal"

    def make(*, enabled=True, capacity=8):
        config = AppConfig(
            execution=ExecutionSettings(
                record_paper_entry_inputs=enabled,
                price_ladder_steps=2,
            )
        )
        provider = AsyncMock()
        provider.get_spot_price.return_value = 5998
        provider.get_option_chain.side_effect = [chain(), chain()]
        order = AsyncMock()
        order.execute_single_attempt.side_effect = [
            None,
            {"fill_price": 1.0, "fill_price_before_fees": 0.95, "fill_time": NOW},
        ]
        service = trade_service.TradeService(
            config=config,
            schwab=provider,
            risk_engine=AsyncMock(
                can_trade=AsyncMock(
                    return_value=(True, "ok"),
                )
            ),
            order_manager=order,
            builder=MagicMock(),
            selector=MagicMock(),
            direction_filter=MagicMock(get_direction=MagicMock(return_value="CALL")),
            chain_queries=SimpleNamespace(
                db=SimpleNamespace(
                    pool=SimpleNamespace(
                        fetchrow=AsyncMock(return_value={"ts": NOW, "price": 18.0}),
                    )
                )
            ),
            trade_queries=SimpleNamespace(insert_trade=AsyncMock(return_value=42)),
            candidate_queries=SimpleNamespace(bulk_insert=AsyncMock()),
            decision_queries=SimpleNamespace(log_event=AsyncMock()),
        )
        service._previous_close = AsyncMock(return_value=5990)
        service._session_open_price = AsyncMock(return_value=6000)
        service._entry_selection_parity_report = AsyncMock(return_value={})
        service._schedule_post_entry_reporting = MagicMock()
        if enabled:
            service._paper_entry_writer = capture.PaperEntryWriter(root, capacity=capacity)
        return service

    return make, root


def chain():
    def option(strike, mark, **extra):
        return dict(
            symbol=f"SPXW  {DATE:%y%m%d}C{strike * 1000:08d}",
            mark=mark,
            bid=mark - 0.02,
            ask=mark + 0.02,
            settlementType="P",
            **extra,
        )

    return {
        "irrelevant": {"account": "NEVER_PERSIST"},
        "callExpDateMap": {
            f"{DATE}:0": {
                "6010.0": [option(6010, 0.9, quoteTimeInLong=None, bidSize=0)],
                "5990.0": [
                    {"symbol": f"SPX   {DATE:%y%m%d}C05990000", "settlementType": "A", "bid": 0},
                    option(5990, 4, quoteTimeInLong=int(NOW.timestamp() * 1000) + 2),
                ],
                "6000.0": [option(6000, 2, quoteTimeInLong=0)],
                "6020.0": [],
            },
        },
        "putExpDateMap": {},
    }


def read(root):
    path = root / f"{DATE}.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines() if line]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert "NEVER_PERSIST" not in path.read_text()
    return records


def journal_timestamps(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from journal_timestamps(item)
    elif isinstance(value, list):
        for item in value:
            yield from journal_timestamps(item)
    elif isinstance(value, str) and len(value) >= 19 and value[4] == "-" and "T" in value:
        try:
            yield dt.datetime.fromisoformat(value)
        except ValueError:
            return


class FaultyEvidence(dict):
    def __init__(self, source, *, fail_update=None, fail_set=None):
        super().__init__(source)
        self._fail_update = fail_update
        self._fail_set = fail_set

    def update(self, *args, **kwargs):
        if self._fail_update is not None and self._fail_update(kwargs):
            raise RuntimeError("private")
        return super().update(*args, **kwargs)

    def __setitem__(self, key, value):
        if self._fail_set is not None and key == self._fail_set:
            raise RuntimeError("private")
        return super().__setitem__(key, value)


@pytest.mark.parametrize(("asset", "paper"), [("NDX", True), ("XSP", True), ("SPX", False)])
def test_capture_config_is_conditional(asset, paper):
    assert not AppConfig(
        strategy={"underlying": asset}, execution={"paper_trading": paper}
    ).execution.record_paper_entry_inputs
    with pytest.raises(ValidationError, match="restricted to SPX paper"):
        AppConfig(
            strategy={"underlying": asset},
            execution={"paper_trading": paper, "record_paper_entry_inputs": True},
        )


@pytest.mark.parametrize(
    ("asset", "paper", "enabled"),
    [
        ("SPX", True, False),
        ("SPX", False, False),
        ("SPX", False, True),
        ("NDX", True, True),
    ],
)
async def test_runtime_refuses_capture_when_disabled_or_out_of_scope(setup, asset, paper, enabled):
    make, root = setup
    service = make(enabled=False)
    service.config.strategy.underlying = asset
    service.config.execution.paper_trading = paper
    service.config.execution.record_paper_entry_inputs = enabled
    if not paper:
        # Existing live entry is covered by the service suite. Confirm the paper
        # wrapper delegates with no recorder, even after validation is bypassed.
        service._attempt_entry = AsyncMock(return_value=None)
        assert await service.attempt_entry() is None
        service._attempt_entry.assert_awaited_once_with(None)
    elif asset == "SPX":
        assert (await service.attempt_entry())[0].trade_id == 42
    else:
        service._attempt_entry = AsyncMock(return_value=None)
        await service.attempt_entry()
        service._attempt_entry.assert_awaited_once_with(None)
    assert service._paper_entry_writer is None and not root.exists()


async def test_round_trip_and_retry_matches_disabled_entry(setup):
    make, root = setup
    baseline = make(enabled=False)
    expected, expected_fly = await baseline.attempt_entry()
    service = make()
    booked, fly = await service.attempt_entry()
    assert (booked, fly) == (expected, expected_fly)
    assert service.order_manager.execute_single_attempt.await_args_list == (
        baseline.order_manager.execute_single_attempt.await_args_list
    )
    await service._paper_entry_writer.wait()
    cycle, first, second, end = read(root)
    assert [r["type"] for r in (cycle, first, second, end)] == [
        "cycle",
        "attempt",
        "attempt",
        "end",
    ]
    assert [r["sequence"] for r in (cycle, first, second, end)] == [0, 1, 2, 3]
    assert len({r["cycle_id"] for r in (cycle, first, second, end)}) == 1
    assert first["attempt_id"] != second["attempt_id"]
    assert cycle["build_id"] == "a" * 40
    assert first["reason"] == "unfilled" and first["fill"] is None
    assert second["reason"] == "filled" and second["trade_id"] == booked.trade_id
    assert end["complete"] and end["attempt_count"] == 2 and end["outcome"] == "filled"
    assert first["raw_input_sha256"] == second["raw_input_sha256"]
    for record in (cycle, first, second, end):
        for stamp in journal_timestamps(record):
            assert stamp.utcoffset() == dt.timedelta(0)
    assert first["chain_fetched_at"].endswith("+00:00")
    assert cycle["vix_available_at"].endswith("+00:00")
    raw = first["raw_chain"]["callExpDateMap"][f"{DATE}:0"]
    assert list(raw) == ["6010.0", "5990.0", "6000.0", "6020.0"]
    assert len(raw["5990.0"]) == 2 and raw["6020.0"] == []
    assert "quoteTimeInLong" not in raw["5990.0"][0]
    assert raw["6010.0"][0]["quoteTimeInLong"] is None
    assert raw["6010.0"][0]["bidSize"] == 0 and raw["6000.0"][0]["quoteTimeInLong"] == 0

    # A quote label is independent of the client fetch clock.
    times = [
        dt.datetime.fromisoformat(first[key])
        for key in (
            "chain_fetch_started_at",
            "chain_fetched_at",
            "spot_fetch_started_at",
            "spot_fetched_at",
            "selector_cutoff",
        )
    ]
    assert times == sorted(set(times))
    assert first["inputs_available_at"] == first["spot_fetched_at"]
    quote_time = dt.datetime.fromtimestamp(
        raw["5990.0"][1]["quoteTimeInLong"] / 1000, dt.timezone.utc
    )
    assert NOW < quote_time < times[-1]

    settings = cycle["settings"]
    synthetic = AppConfig(
        strategy=settings["strategy"],
        entry=EntrySettings(
            strike_selection_method=settings["selection_method"],
            center_tolerance=settings["center_tolerance"],
        ),
    )
    service.config = synthetic
    quotes = service._parse_chain_to_quotes(first["raw_chain"], DATE)
    assert (
        json.loads(json.dumps([asdict(q) for q in quotes], default=str)) == first["selector_quotes"]
    )
    selected = select_entry_candidate(
        quotes=quotes,
        spot=first["spot"],
        direction=cycle["direction"],
        vix=cycle["vix"],
        asset="SPX",
        config=synthetic,
    )
    assert json.loads(json.dumps(capture.fly_snapshot(selected.candidate))) == first["selected"]
    assert first["submitted"] == first["selected"]


@pytest.mark.parametrize(
    "scenario",
    ["no_vix_timestamp", "empty", "chain_error", "spot_error", "exhaustion", "no_candidates"],
)
async def test_skipped_failed_and_exhausted_cycles(setup, scenario):
    make, root = setup
    service = make()
    if scenario == "no_vix_timestamp":
        service.config.entry.strike_selection_method = "VIX"
        service.config.strategy.vix_width_buckets = [VixWidthBucket(vix_max=99, widths=[10])]
        service.chain_queries.db.pool.fetchrow.return_value = {"ts": None, "price": 18.0}
    elif scenario == "empty":
        service.market_data.get_option_chain.side_effect = None
        service.market_data.get_option_chain.return_value = {}
    elif scenario == "chain_error":
        service.market_data.get_option_chain.side_effect = RuntimeError("private")
    elif scenario == "spot_error":
        service.market_data.get_spot_price.side_effect = [6000, RuntimeError("private")]
    elif scenario == "no_candidates":
        service.config.strategy.spot_range = 1
    else:
        service.order_manager.execute_single_attempt.side_effect = [None, None]
    assert await service.attempt_entry() is None
    await service._paper_entry_writer.wait()
    cycle, *attempts, end = read(root)
    assert end["complete"] and end["attempt_count"] == len(attempts)
    if scenario == "no_vix_timestamp":
        assert end["outcome"] == "vix_unavailable" and not attempts
        assert cycle["vix_timestamp"] is None and cycle["vix_gate_checked_at"]
        service.market_data.get_option_chain.assert_not_called()
    else:
        assert end["outcome"] == "exhausted"
        expected = {
            "empty": "empty_chain",
            "chain_error": "chain_fetch_failed",
            "spot_error": "spot_fetch_failed",
            "exhaustion": "unfilled",
            "no_candidates": "no_candidates",
        }[scenario]
        assert {a["reason"] for a in attempts} == {expected}
        if scenario in {"empty", "chain_error", "spot_error"}:
            assert attempts[0]["selector_cutoff"] is None
        if scenario == "empty":
            assert attempts[0]["raw_chain"] == {}
        if scenario == "chain_error":
            assert attempts[0]["raw_chain"] is None
        if scenario == "spot_error":
            assert attempts[0]["raw_chain"] and attempts[0]["spot_fetched_at"] is None


async def test_write_failure_does_not_change_fill_or_claim_completeness(setup, monkeypatch):
    make, root = setup
    append = capture._append

    def fail_one(root, date, row):
        if row["type"] == "attempt" and row["step"] == 0:
            raise OSError("private filename")
        append(root, date, row)

    monkeypatch.setattr(capture, "_append", fail_one)
    service = make()
    assert (await service.attempt_entry())[0].trade_id == 42
    await service._paper_entry_writer.wait()
    cycle, second, end = read(root)
    assert [r["sequence"] for r in (cycle, second, end)] == [0, 2, 3]
    assert not end["complete"] and end["outcome"] == "filled"
    assert service._paper_entry_writer.failures == 1


async def test_slow_disk_and_overlapping_calls_drop_without_waiting(setup, monkeypatch):
    make, root = setup
    entered = Event()
    release = Event()
    append = capture._append

    def slow(root, date, row):
        entered.set()
        assert release.wait(5)
        append(root, date, row)

    monkeypatch.setattr(capture, "_append", slow)
    service = make(capacity=4)
    peer = make()
    peer._paper_entry_writer = service._paper_entry_writer
    try:
        first, second = await asyncio.wait_for(
            asyncio.gather(service.attempt_entry(), peer.attempt_entry()),
            timeout=2,
        )
        assert first[0].trade_id == second[0].trade_id == 42
        assert await asyncio.to_thread(entered.wait, 2)
        assert service._paper_entry_writer.dropped == 4
        assert len(service._paper_entry_writer.pending) == 4
    finally:
        release.set()
        await service._paper_entry_writer.wait()
    rows = read(root)
    for cycle_id in {r["cycle_id"] for r in rows}:
        linked = [r for r in rows if r["cycle_id"] == cycle_id]
        if linked[-1]["type"] == "end" and linked[-1]["complete"]:
            assert [r["sequence"] for r in linked] == [0, 1, 2, 3]
        else:
            assert len(linked) < 4 or not linked[-1]["complete"]


async def test_cancelled_entry_cannot_claim_complete(setup):
    make, root = setup
    service = make()
    entered = asyncio.Event()

    async def cancelled_order(*_):
        entered.set()
        await asyncio.Future()

    service.order_manager.execute_single_attempt.side_effect = cancelled_order
    entry = asyncio.create_task(service.attempt_entry())
    await asyncio.wait_for(entered.wait(), 2)
    entry.cancel()
    with pytest.raises(asyncio.CancelledError):
        await entry
    await service._paper_entry_writer.wait()
    cycle, attempt, end = read(root)
    assert cycle["cycle_id"] == attempt["cycle_id"] == end["cycle_id"]
    assert attempt["reason"] == end["outcome"] == "interrupted"
    assert not end["complete"]
    service.trade_queries.insert_trade.assert_not_called()


async def test_end_after_backlog_has_gap_and_is_incomplete(setup):
    _, root = setup
    writer = capture.PaperEntryWriter(root, capacity=1)
    cycle = capture.PaperEntryCycle(writer)
    cycle.begin(
        DATE,
        AppConfig(),
        direction="CALL",
        vix=None,
        vix_timestamp=None,
        previous_close=5990,
        session_open=6000,
    )
    cycle.next_attempt(0)["reason"] = "empty_chain"
    cycle.next_attempt(1)["reason"] = "empty_chain"
    await writer.wait()
    cycle._flush_attempt()
    await writer.wait()
    cycle.outcome = "exhausted"
    cycle.finish(interrupted=False)
    await writer.wait()
    start, attempt, end = read(root)
    assert [r["sequence"] for r in (start, attempt, end)] == [0, 2, 3]
    assert writer.dropped == 1 and not end["complete"]


def test_existing_public_directory_is_rejected(tmp_path):
    root = tmp_path / "public"
    root.mkdir(mode=0o755)
    with pytest.raises(PermissionError, match="must be private"):
        capture._append(root, DATE, {"type": "cycle"})
    assert not list(root.iterdir())


def test_json_serializes_dates_and_normalizes_aware_datetimes_to_utc():
    eastern = dt.datetime(2026, 12, 18, 10, tzinfo=trade_service.EASTERN)
    payload = json.loads(capture._json({"at": eastern, "day": DATE}))
    assert payload == {"at": "2026-12-18T15:00:00+00:00", "day": "2026-12-18"}


async def test_cycle_begin_failure_keeps_attempt_count_and_never_raises(tmp_path, monkeypatch):
    writer = capture.PaperEntryWriter(tmp_path / "journal")
    cycle = capture.PaperEntryCycle(writer)
    monkeypatch.setattr(
        capture, "settings_snapshot", MagicMock(side_effect=RuntimeError("private"))
    )
    cycle.begin(DATE, AppConfig(), direction="CALL")
    assert cycle.incomplete and writer.failures == 1
    first = cycle.next_attempt(0)
    assert first is not None
    first["reason"] = "unfilled"
    second = cycle.next_attempt(1)
    assert second is not None
    second["reason"] = "filled"
    cycle.outcome = "filled"
    cycle.finish(interrupted=False)
    await writer.wait()
    rows = read(tmp_path / "journal")
    assert [r["type"] for r in rows] == ["attempt", "attempt", "end"]
    assert rows[-1]["attempt_count"] == 2 and not rows[-1]["complete"]


async def test_cycle_and_writer_guards_swallow_unexpected_errors():
    writer = MagicMock()
    writer.failures = 0
    writer.build_id = None
    writer.offer.side_effect = RuntimeError("private")
    cycle = capture.PaperEntryCycle(writer)
    cycle.begin(DATE, AppConfig())
    assert cycle.incomplete and writer.failures == 1
    assert cycle.next_attempt(0) is not None
    cycle.finish(interrupted=False)
    assert writer.failures >= 2


@pytest.mark.parametrize("fault", ["begin", "next_attempt", "fly_snapshot"])
async def test_recorder_fault_before_submission_preserves_entry(setup, monkeypatch, fault):
    make, root = setup
    baseline = make(enabled=False)
    expected = await baseline.attempt_entry()
    assert expected is not None
    if fault == "begin":
        monkeypatch.setattr(
            capture.PaperEntryCycle, "begin", MagicMock(side_effect=RuntimeError("private"))
        )
    elif fault == "next_attempt":
        monkeypatch.setattr(
            capture.PaperEntryCycle,
            "next_attempt",
            MagicMock(side_effect=RuntimeError("private")),
        )
    else:
        monkeypatch.setattr(
            trade_service, "fly_snapshot", MagicMock(side_effect=RuntimeError("private"))
        )
    service = make()
    result = await service.attempt_entry()
    assert result == expected
    assert service.trade_queries.insert_trade.await_count == 1
    assert service.order_manager.execute_single_attempt.await_count == 2
    await service._paper_entry_writer.wait()


async def test_recorder_fault_after_fill_before_persistence_preserves_trade(setup, monkeypatch):
    make, root = setup
    baseline = make(enabled=False)
    expected = await baseline.attempt_entry()
    assert expected is not None
    original = capture.PaperEntryCycle.next_attempt

    def faulty_attempt(cycle, step):
        evidence = original(cycle, step)
        if evidence is None:
            return None
        return FaultyEvidence(evidence, fail_update=lambda fields: fields.get("fill") is not None)

    monkeypatch.setattr(capture.PaperEntryCycle, "next_attempt", faulty_attempt)
    service = make()
    result = await service.attempt_entry()
    assert result == expected
    assert service.trade_queries.insert_trade.await_count == 1
    await service._paper_entry_writer.wait()


@pytest.mark.parametrize("fault", ["trade_id", "outcome", "finish"])
async def test_recorder_fault_after_insert_trade_preserves_return(setup, monkeypatch, fault):
    make, root = setup
    baseline = make(enabled=False)
    expected = await baseline.attempt_entry()
    assert expected is not None
    if fault == "trade_id":
        original = capture.PaperEntryCycle.next_attempt

        def faulty_attempt(cycle, step):
            evidence = original(cycle, step)
            if evidence is None:
                return None
            return FaultyEvidence(evidence, fail_set="trade_id")

        monkeypatch.setattr(capture.PaperEntryCycle, "next_attempt", faulty_attempt)
    elif fault == "outcome":

        class OutcomeFaultCycle(capture.PaperEntryCycle):
            @property
            def outcome(self):
                return self._outcome

            @outcome.setter
            def outcome(self, value):
                if value == "filled":
                    raise RuntimeError("private")
                self._outcome = value

        monkeypatch.setattr(trade_service, "PaperEntryCycle", OutcomeFaultCycle)
    else:
        monkeypatch.setattr(
            capture.PaperEntryCycle,
            "finish",
            MagicMock(side_effect=RuntimeError("private")),
        )
    service = make()
    result = await service.attempt_entry()
    assert result == expected
    assert service.trade_queries.insert_trade.await_count == 1
    await service._paper_entry_writer.wait()


async def test_stop_background_tasks_survives_writer_close_failure(setup, monkeypatch):
    make, root = setup
    service = make()
    started = asyncio.Event()

    async def pending():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(pending())
    service._post_entry_tasks.add(task)
    task.add_done_callback(service._post_entry_tasks.discard)
    await started.wait()
    monkeypatch.setattr(
        service._paper_entry_writer, "close", MagicMock(side_effect=RuntimeError("private"))
    )
    await asyncio.wait_for(service.stop_background_tasks(), timeout=2)
    assert task.cancelled()
    assert not service._post_entry_tasks


async def test_stop_background_tasks_cancels_pending_writer_task(setup, monkeypatch):
    make, root = setup
    service = make()
    writer = service._paper_entry_writer
    entered = Event()
    release = Event()
    finished = Event()
    append = capture._append

    def slow(root, date, row):
        entered.set()
        assert release.wait(5)
        append(root, date, row)
        finished.set()

    monkeypatch.setattr(capture, "_append", slow)
    cycle = capture.PaperEntryCycle(writer)
    cycle.begin(
        DATE,
        service.config,
        direction="CALL",
        vix=None,
        vix_timestamp=None,
        previous_close=5990,
        session_open=6000,
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert writer.task is not None and not writer.task.done()
        await asyncio.wait_for(service.stop_background_tasks(), timeout=1)
        assert writer.task is None or writer.task.done()
        assert not writer.pending and cycle.incomplete
    finally:
        release.set()
        await asyncio.to_thread(finished.wait, 2)
