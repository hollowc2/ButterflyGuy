import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

import butterfly_guy.scripts.run_backtest_db as run_backtest_db
from butterfly_guy.backtest.chain_cache import ChainDay
from butterfly_guy.backtest.data_loader import MinuteBar
from butterfly_guy.backtest.db_loader import fetch_prev_close


def test_resolve_db_dsn_uses_config_even_if_database_url_is_set(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://explicit@example/db")
    monkeypatch.setattr(
        run_backtest_db,
        "load_config",
        lambda: SimpleNamespace(database=SimpleNamespace(dsn="postgresql://cfg@example/db")),
    )

    assert run_backtest_db.resolve_db_dsn() == "postgresql://cfg@example/db"


def test_resolve_db_dsn_falls_back_to_config(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(
        run_backtest_db,
        "load_config",
        lambda: SimpleNamespace(database=SimpleNamespace(dsn="postgresql://cfg@example/db")),
    )

    assert run_backtest_db.resolve_db_dsn() == "postgresql://cfg@example/db"


def test_fitted_density_counts_returns_bucket_heights():
    fitted = run_backtest_db._fitted_density_counts(
        [-300.0, -250.0, 100.0, 150.0, 175.0, 900.0],
        start=-400.0,
        bucket_w=200,
        n_buckets=8,
    )

    assert len(fitted) == 8
    assert max(fitted) > 0
    assert all(height >= 0 for height in fitted)


def test_print_pnl_histogram_overlays_fitted_density(capsys):
    run_backtest_db._print_pnl_histogram(
        [-300.0, -250.0, 100.0, 150.0, 175.0, 900.0]
    )

    output = capsys.readouterr().out
    assert "fitted density" in output
    assert "╳╳╳╳" in output


@pytest.mark.asyncio
async def test_entry_window_skips_stale_vix_and_uses_first_fresh_snapshot(monkeypatch):
    eastern = ZoneInfo("America/New_York")
    date = dt.date(2026, 7, 20)
    bars = [
        MinuteBar(
            ts=dt.datetime(2026, 7, 20, 10, minute, tzinfo=eastern),
            open=100.0,
            high=100.0,
            low=100.0,
            close=100.0,
            volume=0,
        )
        for minute in (0, 1)
    ]
    candidate = SimpleNamespace(direction="CALL")

    async def fake_vix(_conn, at_time):
        age = 301 if at_time == bars[0].ts else 0
        return 20.0, at_time - dt.timedelta(seconds=age)

    monkeypatch.setattr(run_backtest_db, "get_vix_snapshot_at", fake_vix)
    monkeypatch.setattr(
        run_backtest_db,
        "select_entry_candidate",
        lambda **_kwargs: SimpleNamespace(candidate=candidate),
    )
    args = SimpleNamespace(
        entry_window_minutes=45,
        vix_max=None,
        gap_filter=0.0,
        strategy_f=False,
        bull_call_bias=False,
        min_gap_pct=None,
        direction_ma=None,
    )
    config = SimpleNamespace(
        entry=SimpleNamespace(
            strike_selection_method="VIX",
            max_vix_age_seconds=300,
        ),
        strategy=SimpleNamespace(vix_width_buckets=[object()]),
    )
    data = {
        "bars": bars,
        "chains": ChainDay({bar.ts: [object()] for bar in bars}),
        "open_spot": 101.0,
        "prev_close": 100.0,
        "vix_prev_close": 21.0,
        "day": SimpleNamespace(recent_closes=[]),
    }

    entry = await run_backtest_db.find_entry_in_window(
        object(),
        data=data,
        date=date,
        asset="SPX",
        direction_arg="auto",
        entry_pst=dt.time(7, 0),
        args=args,
        config=config,
        wing_widths=None,
    )

    assert entry == (bars[1], 20.0, "CALL", candidate)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("closes", "expected"),
    [([90.0, 110.0], "CALL"), ([100.0, 110.0], "PUT"), ([100.0], None)],
)
async def test_entry_window_direction_ma_uses_sma_of_prior_closes(
    monkeypatch, closes, expected
):
    eastern = ZoneInfo("America/New_York")
    bar = MinuteBar(
        ts=dt.datetime(2026, 7, 20, 10, 0, tzinfo=eastern),
        open=100.0,
        high=100.0,
        low=100.0,
        close=100.0,
        volume=0,
    )

    async def fake_vix(_conn, at_time):
        return 20.0, at_time

    async def fake_closes(_conn, _date, _underlying, n):
        return closes[-n:]

    monkeypatch.setattr(run_backtest_db, "get_vix_snapshot_at", fake_vix)
    monkeypatch.setattr(run_backtest_db, "get_recent_closes", fake_closes)
    monkeypatch.setattr(
        run_backtest_db,
        "select_entry_candidate",
        lambda **kwargs: SimpleNamespace(candidate=kwargs["direction"]),
    )
    args = SimpleNamespace(
        entry_window_minutes=45,
        vix_max=None,
        gap_filter=None,
        strategy_f=False,
        bull_call_bias=False,
        min_gap_pct=None,
        direction_ma=2,
    )
    config = SimpleNamespace(
        entry=SimpleNamespace(strike_selection_method="VIX", max_vix_age_seconds=300),
        strategy=SimpleNamespace(vix_width_buckets=[object()]),
    )
    data = {
        "bars": [bar],
        "chains": ChainDay({bar.ts: [object()]}),
        # Gap-up open: gap direction would say CALL regardless of the MA.
        "open_spot": 101.0,
        "prev_close": 100.0,
        "vix_prev_close": 21.0,
        "day": SimpleNamespace(recent_closes=[]),
    }

    entry = await run_backtest_db.find_entry_in_window(
        object(),
        data=data,
        date=bar.ts.date(),
        asset="SPX",
        direction_arg="auto",
        entry_pst=dt.time(7, 0),
        args=args,
        config=config,
        wing_widths=None,
    )

    assert (entry[2] if entry else None) == expected


@pytest.mark.asyncio
async def test_hypothetical_monitoring_load_uses_collector_only():
    class Connection:
        def __init__(self):
            self.fetch_calls = 0

        async def fetch(self, *_args):
            self.fetch_calls += 1
            return []

        async def fetchval(self, *_args):
            return True

    conn = Connection()
    await run_backtest_db.load_monitoring_chains(
        conn,
        dt.date(2026, 7, 20),
        "SPX",
        [7000.0, 7030.0, 7060.0],
        ["CALL"],
    )

    assert conn.fetch_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("monitor_symbol", "keep_monitor"),
    [
        ("SPXW  261218C07180000", True),
        ("SPXW  261221C07180000", False),
        ("SPXW  261218P07180000", False),
    ],
)
async def test_pinned_monitoring_validates_occ_separately_from_collector(
    monitor_symbol, keep_monitor
):
    ts = dt.datetime(2026, 12, 18, 15, tzinfo=dt.timezone.utc)
    collector = {
        "snapshot_time": ts, "strike": 7180.0, "option_type": "CALL",
        "symbol": "SPXW  261218C07180000", "bid": 1.0, "ask": 1.2, "mark": 1.1,
        "last": None, "volume": 0, "open_interest": 0, "iv": None, "delta": None,
        "gamma": None, "theta": None, "vega": None,
    }
    # A simultaneous collector quote must survive even when the poll is rejected.
    monitor = {**collector, "symbol": monitor_symbol, "mark": 1.15}
    conn = AsyncMock()
    conn.fetchval.return_value = True
    conn.fetch.side_effect = [[collector], [monitor]]

    chains = await run_backtest_db.load_monitoring_chains(
        conn, ts.date(), "SPX", [7180.0], ["CALL"], trade_id=1,
    )

    assert [quote.mark for quote in chains[ts]] == ([1.1, 1.15] if keep_monitor else [1.1])


class _DailyBarConnection:
    """Answers the daily_bars / spot_prices lookups used for gap direction."""

    def __init__(
        self, *, daily_close=None, daily_close_date=None, daily_open=None, spot_close=None
    ):
        self.daily_close = daily_close
        self.daily_close_date = daily_close_date
        self.daily_open = daily_open
        self.spot_close = spot_close

    async def fetchrow(self, query, *_args):
        assert "FROM daily_bars" in query and "SELECT date, close" in query, query
        if self.daily_close is None:
            return None
        return {"date": self.daily_close_date, "close": self.daily_close}

    async def fetchval(self, query, *_args):
        if "FROM daily_bars" in query and "SELECT close" in query:
            return self.daily_close
        if "FROM daily_bars" in query and "SELECT open" in query:
            return self.daily_open
        if "FROM spot_prices" in query:
            return self.spot_close
        raise AssertionError(query)


@pytest.mark.asyncio
async def test_prev_close_uses_previous_trading_day_daily_close():
    conn = _DailyBarConnection(
        daily_close=7440.43, daily_close_date=dt.date(2026, 6, 29), spot_close=7442.25
    )

    assert await fetch_prev_close(conn, "SPX", dt.date(2026, 6, 30)) == (7440.43, None)


@pytest.mark.asyncio
async def test_prev_close_without_daily_bar_is_unavailable_not_spot_fallback():
    conn = _DailyBarConnection(spot_close=7442.25)

    assert await fetch_prev_close(conn, "SPX", dt.date(2026, 6, 30)) == (
        None,
        "prev_close_unavailable",
    )


@pytest.mark.asyncio
async def test_prev_close_from_an_older_session_is_stale():
    conn = _DailyBarConnection(daily_close=7440.43, daily_close_date=dt.date(2026, 6, 26))

    assert await fetch_prev_close(conn, "SPX", dt.date(2026, 6, 30)) == (
        None,
        "prev_close_stale",
    )


@pytest.mark.asyncio
async def test_prev_close_across_a_holiday_weekend_is_fresh():
    # Tuesday after Labor Day: the previous trading day is Friday 2026-09-04.
    conn = _DailyBarConnection(daily_close=6500.0, daily_close_date=dt.date(2026, 9, 4))

    assert await fetch_prev_close(conn, "SPX", dt.date(2026, 9, 8)) == (6500.0, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_friday", [True, False])
async def test_prev_close_ignores_sunday_bar_only_with_actual_friday_close(has_friday):
    class Connection:
        async def fetchrow(self, query, underlying, date):
            assert underlying == "SPX"
            if "date <" in query:
                assert date == dt.date(2026, 12, 7)
                return {"date": dt.date(2026, 12, 6), "close": 7297.07}
            assert date == dt.date(2026, 12, 4)
            return {"date": date, "close": 7297.07} if has_friday else None

    result = await fetch_prev_close(Connection(), "SPX", dt.date(2026, 12, 7))
    assert result == ((7297.07, None) if has_friday else (None, "prev_close_stale"))


@pytest.mark.asyncio
async def test_load_date_data_skips_day_without_fresh_prev_close(monkeypatch):
    async def fake_chains(*_args):
        return {"snapshot": []}

    async def fake_bars(*_args):
        return [object()]

    monkeypatch.setattr(run_backtest_db, "load_entry_chains", fake_chains)
    monkeypatch.setattr(run_backtest_db, "load_bars_from_db", fake_bars)
    conn = _DailyBarConnection(daily_close=7440.43, daily_close_date=dt.date(2026, 6, 26))

    assert await run_backtest_db.load_date_data(conn, dt.date(2026, 6, 30), "SPX") is None


@pytest.mark.asyncio
async def test_official_open_reads_same_day_daily_bar():
    conn = _DailyBarConnection(daily_open=7500.44)

    assert await run_backtest_db.get_official_open(conn, dt.date(2026, 6, 22), "SPX") == 7500.44
    assert await run_backtest_db.get_official_open(
        _DailyBarConnection(), dt.date(2026, 6, 22), "SPX"
    ) is None
