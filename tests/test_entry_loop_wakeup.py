from __future__ import annotations

import asyncio
import datetime as dt
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from butterfly_guy.core.config import EntrySettings
from butterfly_guy.core.time_utils import EASTERN, is_market_open, time_in_window
from butterfly_guy.scripts.run_live import (
    ENTRY_LOOP_CLOSED_SLEEP_SECONDS,
    ENTRY_LOOP_IDLE_SLEEP_SECONDS,
    ENTRY_WAKEUP_BUFFER_SECONDS,
    _entry_loop_sleep_seconds,
    _market_closed_sleep_seconds,
    entry_loop,
)


def _spx_entry_settings() -> EntrySettings:
    return EntrySettings(
        start_time="07:00",
        end_time="07:45",
        timezone="America/Los_Angeles",
    )


def _open_entry_settings() -> EntrySettings:
    return EntrySettings(
        start_time="09:30",
        end_time="10:15",
        timezone="America/New_York",
    )


def test_more_than_default_before_start_returns_default() -> None:
    # 09:59:30 ET == 06:59:30 PT (30s before 07:00 PT)
    now = dt.datetime(2026, 12, 21, 9, 59, 30, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    assert _entry_loop_sleep_seconds(now, _spx_entry_settings()) == ENTRY_LOOP_IDLE_SLEEP_SECONDS

    # Exactly 15.0s before start_time still returns 15.0s
    exact = dt.datetime(2026, 12, 21, 9, 59, 45, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    assert _entry_loop_sleep_seconds(exact, _spx_entry_settings()) == ENTRY_LOOP_IDLE_SLEEP_SECONDS


def test_within_15s_before_start_clamps_just_past_start_time() -> None:
    settings = _spx_entry_settings()
    # 09:59:52.300 ET == 06:59:52.300 PT (7.7s before 07:00:00 PT)
    now = dt.datetime(2026, 12, 21, 9, 59, 52, 300_000, tzinfo=EASTERN).astimezone(dt.timezone.utc)

    sleep_s = _entry_loop_sleep_seconds(now, settings)

    assert sleep_s == pytest.approx(7.7 + ENTRY_WAKEUP_BUFFER_SECONDS)
    wakeup = now + dt.timedelta(seconds=sleep_s)
    assert time_in_window(settings.start_time, settings.end_time, settings.timezone, at=wakeup)


def test_real_time_in_window_boundary_from_09595998_to_100000() -> None:
    settings = _spx_entry_settings()
    just_before = dt.datetime(2026, 12, 21, 9, 59, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    at_start = dt.datetime(2026, 12, 21, 10, 0, 0, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)

    assert not time_in_window(
        settings.start_time, settings.end_time, settings.timezone, at=just_before
    )
    assert time_in_window(settings.start_time, settings.end_time, settings.timezone, at=at_start)

    sleep_s = _entry_loop_sleep_seconds(just_before, settings)
    assert sleep_s == pytest.approx(0.02 + ENTRY_WAKEUP_BUFFER_SECONDS)

    wakeup = just_before + dt.timedelta(seconds=sleep_s)
    assert wakeup == dt.datetime(2026, 12, 21, 10, 0, 0, 50_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    assert time_in_window(settings.start_time, settings.end_time, settings.timezone, at=wakeup)
    assert _entry_loop_sleep_seconds(at_start, settings) == ENTRY_LOOP_IDLE_SLEEP_SECONDS


def test_clamped_sleep_caps_at_default_near_boundary() -> None:
    settings = _spx_entry_settings()
    # 14.98s before start_time -> until_start + 0.05 would exceed 15.0, so cap at 15.0
    now = dt.datetime(2026, 12, 21, 9, 59, 45, 20_000, tzinfo=EASTERN).astimezone(dt.timezone.utc)

    sleep_s = _entry_loop_sleep_seconds(now, settings)

    assert sleep_s == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    wakeup = now + dt.timedelta(seconds=sleep_s)
    assert time_in_window(settings.start_time, settings.end_time, settings.timezone, at=wakeup)


def test_at_or_after_start_time_returns_default() -> None:
    settings = _spx_entry_settings()
    at_start = dt.datetime(2026, 12, 21, 10, 0, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    in_window = dt.datetime(2026, 12, 21, 10, 12, 30, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    after_end = dt.datetime(2026, 12, 21, 11, 0, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)

    assert _entry_loop_sleep_seconds(at_start, settings) == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    assert _entry_loop_sleep_seconds(in_window, settings) == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    assert _entry_loop_sleep_seconds(after_end, settings) == ENTRY_LOOP_IDLE_SLEEP_SECONDS


def test_clock_sampling_race_across_entry_start_retries_once_without_spinning() -> None:
    settings = _spx_entry_settings()
    started_before = dt.datetime(2026, 12, 21, 9, 59, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    finished_after = dt.datetime(2026, 12, 21, 10, 0, 0, 20_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )

    first_sleep = _entry_loop_sleep_seconds(
        finished_after, settings, attempt_started_at=started_before
    )
    assert first_sleep == pytest.approx(ENTRY_WAKEUP_BUFFER_SECONDS)
    wakeup = finished_after + dt.timedelta(seconds=first_sleep)
    assert time_in_window(settings.start_time, settings.end_time, settings.timezone, at=wakeup)

    # Next iteration started at or after 10:00:00 ET -> must return 15.0s (no spin).
    next_started = dt.datetime(2026, 12, 21, 10, 0, 0, 70_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    next_finished = dt.datetime(2026, 12, 21, 10, 0, 0, 100_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    assert (
        _entry_loop_sleep_seconds(next_finished, settings, attempt_started_at=next_started)
        == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    )

    # Open trade never short-sleeps even across the boundary.
    assert (
        _entry_loop_sleep_seconds(
            finished_after,
            settings,
            active_trade_open=True,
            attempt_started_at=started_before,
        )
        == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    )


def test_active_trade_open_returns_default_even_within_15s_of_start() -> None:
    now = dt.datetime(2026, 12, 21, 9, 59, 52, 300_000, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    assert (
        _entry_loop_sleep_seconds(now, _spx_entry_settings(), active_trade_open=True)
        == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    )


def test_dst_and_non_eastern_timezones() -> None:
    # Summer PDT (UTC-7): 06:59:55.5 PT == 09:59:55.5 EDT == 13:59:55.5 UTC
    pdt_settings = _spx_entry_settings()
    summer_now = dt.datetime(2026, 7, 15, 13, 59, 55, 500_000, tzinfo=dt.timezone.utc)
    summer_sleep = _entry_loop_sleep_seconds(summer_now, pdt_settings)
    assert summer_sleep == pytest.approx(4.5 + ENTRY_WAKEUP_BUFFER_SECONDS)
    assert time_in_window(
        pdt_settings.start_time,
        pdt_settings.end_time,
        pdt_settings.timezone,
        at=summer_now + dt.timedelta(seconds=summer_sleep),
    )

    # Central timezone config: 09:00 America/Chicago == 10:00 ET
    chicago_settings = EntrySettings(
        start_time="09:00",
        end_time="09:45",
        timezone="America/Chicago",
    )
    chicago_now = dt.datetime(
        2026, 12, 21, 8, 59, 50, tzinfo=ZoneInfo("America/Chicago")
    ).astimezone(dt.timezone.utc)
    chicago_sleep = _entry_loop_sleep_seconds(chicago_now, chicago_settings)
    assert chicago_sleep == pytest.approx(10.0 + ENTRY_WAKEUP_BUFFER_SECONDS)
    assert time_in_window(
        chicago_settings.start_time,
        chicago_settings.end_time,
        chicago_settings.timezone,
        at=chicago_now + dt.timedelta(seconds=chicago_sleep),
    )


def test_missing_mocked_or_invalid_entry_settings_fall_back_safely() -> None:
    now = dt.datetime(2026, 12, 21, 9, 59, 55, tzinfo=EASTERN).astimezone(dt.timezone.utc)

    assert _entry_loop_sleep_seconds(now, None) == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    assert _entry_loop_sleep_seconds(now, Mock()) == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    assert (
        _entry_loop_sleep_seconds(
            now, Mock(start_time="invalid-time", timezone="America/Los_Angeles")
        )
        == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    )
    assert (
        _entry_loop_sleep_seconds(now, Mock(start_time="07:00", timezone="Not/A_Timezone"))
        == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    )


def test_market_closed_sleep_clamps_open_boundary_and_respects_non_trading_days() -> None:
    just_before_open = dt.datetime(2026, 12, 21, 9, 29, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    assert not is_market_open(just_before_open)

    # Clamps both for 09:30 ET start_time and for 10:00 ET (07:00 PT) start_time.
    for settings in (_open_entry_settings(), _spx_entry_settings()):
        sleep_s = _market_closed_sleep_seconds(just_before_open, settings)
        assert sleep_s == pytest.approx(0.02 + ENTRY_WAKEUP_BUFFER_SECONDS)
        wakeup = just_before_open + dt.timedelta(seconds=sleep_s)
        assert is_market_open(wakeup)

    open_settings = _open_entry_settings()
    open_wakeup = just_before_open + dt.timedelta(
        seconds=_market_closed_sleep_seconds(just_before_open, open_settings)
    )
    assert time_in_window(
        open_settings.start_time, open_settings.end_time, open_settings.timezone, at=open_wakeup
    )

    # Near the 30s threshold, cap at 30.0s (still lands inside market open).
    near_cap = dt.datetime(2026, 12, 21, 9, 29, 30, 20_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    cap_sleep = _market_closed_sleep_seconds(near_cap, open_settings)
    assert cap_sleep == ENTRY_LOOP_CLOSED_SLEEP_SECONDS
    assert is_market_open(near_cap + dt.timedelta(seconds=cap_sleep))

    # More than 30s before open, at exact open, after close, weekend, and holiday -> 30.0s.
    well_before = dt.datetime(2026, 12, 21, 9, 29, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    at_open = dt.datetime(2026, 12, 21, 9, 30, 0, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    after_close = dt.datetime(2026, 12, 21, 16, 0, 5, tzinfo=EASTERN).astimezone(dt.timezone.utc)
    saturday = dt.datetime(2026, 12, 19, 9, 29, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    holiday = dt.datetime(2026, 12, 25, 9, 29, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )

    assert _market_closed_sleep_seconds(well_before, open_settings) == (
        ENTRY_LOOP_CLOSED_SLEEP_SECONDS
    )
    assert _market_closed_sleep_seconds(at_open, open_settings) == ENTRY_LOOP_CLOSED_SLEEP_SECONDS
    assert _market_closed_sleep_seconds(after_close, open_settings) == (
        ENTRY_LOOP_CLOSED_SLEEP_SECONDS
    )
    assert _market_closed_sleep_seconds(saturday, open_settings) == (
        ENTRY_LOOP_CLOSED_SLEEP_SECONDS
    )
    assert _market_closed_sleep_seconds(holiday, open_settings) == ENTRY_LOOP_CLOSED_SLEEP_SECONDS


def test_early_close_session_clamps_morning_and_uses_default_after_1300_et() -> None:
    # 2026-12-24 is a Thursday NYSE early-close session (closes 13:00 ET).
    settings = _spx_entry_settings()
    morning_pre_open = dt.datetime(2026, 12, 24, 9, 29, 55, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    morning_pre_entry = dt.datetime(2026, 12, 24, 9, 59, 55, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    after_early_close = dt.datetime(2026, 12, 24, 13, 0, 5, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )

    assert not is_market_open(morning_pre_open)
    assert is_market_open(morning_pre_entry)
    assert not is_market_open(after_early_close)

    open_sleep = _market_closed_sleep_seconds(morning_pre_open, settings)
    assert open_sleep == pytest.approx(5.0 + ENTRY_WAKEUP_BUFFER_SECONDS)
    assert is_market_open(morning_pre_open + dt.timedelta(seconds=open_sleep))

    entry_sleep = _entry_loop_sleep_seconds(morning_pre_entry, settings)
    assert entry_sleep == pytest.approx(5.0 + ENTRY_WAKEUP_BUFFER_SECONDS)
    entry_wakeup = morning_pre_entry + dt.timedelta(seconds=entry_sleep)
    assert is_market_open(entry_wakeup)
    assert time_in_window(
        settings.start_time, settings.end_time, settings.timezone, at=entry_wakeup
    )

    assert (
        _market_closed_sleep_seconds(after_early_close, settings)
        == ENTRY_LOOP_CLOSED_SLEEP_SECONDS
    )


@pytest.mark.parametrize(
    ("pre_open_utc", "pre_entry_utc", "expected_et_offset_hours", "expected_pt_offset_hours"),
    [
        pytest.param(
            # EDT starts Sunday 2026-03-08; first session Monday 2026-03-09.
            # 09:29:55 EDT == 13:29:55 UTC; 06:59:55 PDT / 09:59:55 EDT == 13:59:55 UTC.
            dt.datetime(2026, 3, 9, 13, 29, 55, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 3, 9, 13, 59, 55, tzinfo=dt.timezone.utc),
            -4,
            -7,
            id="spring_forward_edt_2026_03_09",
        ),
        pytest.param(
            # EST starts Sunday 2026-11-01; first session Monday 2026-11-02.
            # 09:29:55 EST == 14:29:55 UTC; 06:59:55 PST / 09:59:55 EST == 14:59:55 UTC.
            dt.datetime(2026, 11, 2, 14, 29, 55, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 11, 2, 14, 59, 55, tzinfo=dt.timezone.utc),
            -5,
            -8,
            id="fall_back_est_2026_11_02",
        ),
    ],
)
def test_first_session_alignment_after_us_dst_transitions(
    pre_open_utc: dt.datetime,
    pre_entry_utc: dt.datetime,
    expected_et_offset_hours: int,
    expected_pt_offset_hours: int,
) -> None:
    settings = _spx_entry_settings()
    pacific = ZoneInfo(settings.timezone)

    assert pre_open_utc.astimezone(EASTERN).utcoffset() == dt.timedelta(
        hours=expected_et_offset_hours
    )
    assert pre_entry_utc.astimezone(pacific).utcoffset() == dt.timedelta(
        hours=expected_pt_offset_hours
    )
    assert not is_market_open(pre_open_utc)
    assert is_market_open(pre_entry_utc)
    assert not time_in_window(
        settings.start_time, settings.end_time, settings.timezone, at=pre_entry_utc
    )

    open_sleep = _market_closed_sleep_seconds(pre_open_utc, settings)
    assert open_sleep == pytest.approx(5.0 + ENTRY_WAKEUP_BUFFER_SECONDS)
    open_wakeup = pre_open_utc + dt.timedelta(seconds=open_sleep)
    assert is_market_open(open_wakeup)

    entry_sleep = _entry_loop_sleep_seconds(pre_entry_utc, settings)
    assert entry_sleep == pytest.approx(5.0 + ENTRY_WAKEUP_BUFFER_SECONDS)
    entry_wakeup = pre_entry_utc + dt.timedelta(seconds=entry_sleep)
    assert is_market_open(entry_wakeup)
    assert time_in_window(
        settings.start_time, settings.end_time, settings.timezone, at=entry_wakeup
    )


@pytest.mark.asyncio
async def test_entry_loop_clamps_idle_sleep_right_before_entry_start(monkeypatch) -> None:
    settings = _spx_entry_settings()
    trade_service = Mock(
        config=Mock(entry=settings),
        attempt_entry=AsyncMock(return_value=None),
    )
    # Each open-market iteration calls now_utc() for the market-open check,
    # before attempt_entry(), and after attempt_entry():
    # Iteration 1: 09:59:52.285 -> 09:59:52.290 -> 09:59:52.300 ET -> clamp to 7.75s
    # Iteration 2: 10:00:00.045 -> 10:00:00.050 -> 10:00:00.060 ET (in window) -> 15.0s
    clock_values = iter(
        [
            dt.datetime(2026, 12, 21, 9, 59, 52, 285_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 9, 59, 52, 290_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 9, 59, 52, 300_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 10, 0, 0, 45_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 10, 0, 0, 50_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 10, 0, 0, 60_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
        ]
    )
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.now_utc", lambda: next(clock_values))

    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        if len(recorded_sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, Mock())

    assert len(recorded_sleeps) == 2
    assert recorded_sleeps[0] == pytest.approx(7.7 + ENTRY_WAKEUP_BUFFER_SECONDS)
    assert recorded_sleeps[1] == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    assert trade_service.attempt_entry.await_count == 2


@pytest.mark.asyncio
async def test_entry_loop_retries_immediately_when_attempt_entry_crosses_start_time(
    monkeypatch,
) -> None:
    settings = _spx_entry_settings()
    # Simulated clock:
    # Iter 1: starts at 09:59:59.98 ET (outside window), attempt_entry finishes at 10:00:00.02 ET.
    # Iter 2: starts at 10:00:00.07 ET (inside window), finishes at 10:00:00.10 ET -> 15.0s.
    current_time = dt.datetime(2026, 12, 21, 9, 59, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    window_observations: list[bool] = []

    async def fake_attempt_entry() -> None:
        nonlocal current_time
        window_observations.append(
            time_in_window(
                settings.start_time, settings.end_time, settings.timezone, at=current_time
            )
        )
        # First attempt crosses 10:00:00 ET while running; second completes 30ms later.
        delta_ms = 40 if len(window_observations) == 1 else 30
        current_time = current_time + dt.timedelta(milliseconds=delta_ms)
        return None

    trade_service = Mock(
        config=Mock(entry=settings),
        attempt_entry=AsyncMock(side_effect=fake_attempt_entry),
    )
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.is_market_open", lambda: is_market_open(current_time)
    )
    monkeypatch.setattr("butterfly_guy.scripts.run_live.now_utc", lambda: current_time)

    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        nonlocal current_time
        recorded_sleeps.append(seconds)
        current_time = current_time + dt.timedelta(seconds=seconds)
        if len(recorded_sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, Mock())

    assert window_observations == [False, True]
    assert len(recorded_sleeps) == 2
    assert recorded_sleeps[0] == pytest.approx(ENTRY_WAKEUP_BUFFER_SECONDS)
    assert recorded_sleeps[1] == ENTRY_LOOP_IDLE_SLEEP_SECONDS


@pytest.mark.asyncio
async def test_entry_loop_transitions_across_market_open_without_30s_overshoot(
    monkeypatch,
) -> None:
    settings = _open_entry_settings()
    current_time = dt.datetime(2026, 12, 21, 9, 29, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )
    attempt_timestamps: list[dt.datetime] = []

    async def fake_attempt_entry() -> None:
        attempt_timestamps.append(current_time)
        return None

    trade_service = Mock(
        config=Mock(entry=settings),
        attempt_entry=AsyncMock(side_effect=fake_attempt_entry),
    )
    monkeypatch.setattr(
        "butterfly_guy.scripts.run_live.is_market_open", lambda: is_market_open(current_time)
    )
    monkeypatch.setattr("butterfly_guy.scripts.run_live.now_utc", lambda: current_time)

    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        nonlocal current_time
        recorded_sleeps.append(seconds)
        current_time = current_time + dt.timedelta(seconds=seconds)
        if len(recorded_sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, Mock())

    assert len(recorded_sleeps) == 2
    assert recorded_sleeps[0] == pytest.approx(0.02 + ENTRY_WAKEUP_BUFFER_SECONDS)
    assert recorded_sleeps[1] == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    assert len(attempt_timestamps) == 1
    assert is_market_open(attempt_timestamps[0])
    assert time_in_window(
        settings.start_time, settings.end_time, settings.timezone, at=attempt_timestamps[0]
    )


@pytest.mark.asyncio
async def test_entry_loop_error_across_start_time_sleeps_default_without_spinning(
    monkeypatch,
) -> None:
    settings = _spx_entry_settings()
    current_time = dt.datetime(2026, 12, 21, 9, 59, 59, 980_000, tzinfo=EASTERN).astimezone(
        dt.timezone.utc
    )

    async def failing_attempt() -> None:
        nonlocal current_time
        current_time = dt.datetime(2026, 12, 21, 10, 0, 0, 20_000, tzinfo=EASTERN).astimezone(
            dt.timezone.utc
        )
        raise RuntimeError("transient broker read failure")

    decision_queries = Mock(log_event=AsyncMock())
    trade_service = Mock(
        config=Mock(entry=settings, strategy=Mock(underlying="SPX")),
        attempt_entry=AsyncMock(side_effect=failing_attempt),
        decision_queries=decision_queries,
    )
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.now_utc", lambda: current_time)

    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, Mock())

    assert recorded_sleeps == [ENTRY_LOOP_IDLE_SLEEP_SECONDS]
    assert trade_service.attempt_entry.await_count == 1
    decision_queries.log_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_entry_loop_0930_clock_straddle_uses_single_timestamp_with_real_is_market_open(
    monkeypatch,
) -> None:
    settings = _open_entry_settings()
    trade_service = Mock(
        config=Mock(entry=settings),
        attempt_entry=AsyncMock(return_value=None),
    )
    # Iter 1 samples 09:29:59.980 ET once for both real is_market_open(at) and
    # _market_closed_sleep_seconds(at, ...), sleeping ~0.07s (never 30s).
    # Iter 2 samples 09:30:00.050 ET, sees market open, and executes attempt_entry().
    clock_values = iter(
        [
            dt.datetime(2026, 12, 21, 9, 29, 59, 980_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 9, 30, 0, 50_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 9, 30, 0, 50_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 9, 30, 0, 60_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
        ]
    )
    now_utc_calls = 0

    def fake_now_utc() -> dt.datetime:
        nonlocal now_utc_calls
        now_utc_calls += 1
        return next(clock_values)

    monkeypatch.setattr("butterfly_guy.scripts.run_live.now_utc", fake_now_utc)

    recorded_sleeps: list[float] = []
    calls_at_first_sleep: int | None = None

    async def fake_sleep(seconds: float) -> None:
        nonlocal calls_at_first_sleep
        recorded_sleeps.append(seconds)
        if len(recorded_sleeps) == 1:
            calls_at_first_sleep = now_utc_calls
        if len(recorded_sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, Mock())

    assert calls_at_first_sleep == 1
    assert len(recorded_sleeps) == 2
    assert recorded_sleeps[0] == pytest.approx(0.02 + ENTRY_WAKEUP_BUFFER_SECONDS)
    assert recorded_sleeps[1] == ENTRY_LOOP_IDLE_SLEEP_SECONDS
    assert trade_service.attempt_entry.await_count == 1


@pytest.mark.asyncio
async def test_entry_loop_0930_clock_straddle_zero_arg_mock_samples_now_utc_once(
    monkeypatch,
) -> None:
    settings = _open_entry_settings()
    trade_service = Mock(
        config=Mock(entry=settings),
        attempt_entry=AsyncMock(return_value=None),
    )
    # First tick is 09:29:59.980 ET; a second tick in the same closed-market branch
    # would have crossed 09:30:00.001 ET and caused a 30s sleep.
    clock_values = iter(
        [
            dt.datetime(2026, 12, 21, 9, 29, 59, 980_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
            dt.datetime(2026, 12, 21, 9, 30, 0, 1_000, tzinfo=EASTERN).astimezone(
                dt.timezone.utc
            ),
        ]
    )
    now_utc_calls = 0

    def fake_now_utc() -> dt.datetime:
        nonlocal now_utc_calls
        now_utc_calls += 1
        return next(clock_values)

    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: False)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.now_utc", fake_now_utc)

    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await entry_loop(trade_service, Mock())

    assert now_utc_calls == 1
    assert recorded_sleeps == [pytest.approx(0.02 + ENTRY_WAKEUP_BUFFER_SECONDS)]
    assert trade_service.attempt_entry.await_count == 0
