"""Run live entry admission and the real outer loop with synthetic quotes and storage."""

import asyncio
import dataclasses
import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.db.queries import DecisionQueries, OrderIntentQueries
from butterfly_guy.execution.order_manager import AmbiguousOrderError, LiveSpread
from butterfly_guy.scripts.run_live import LiveTradingHaltedError, entry_loop
from tests.test_order_manager import make_chain_data, make_order_manager
from tests.test_trade_service import WALK_QUOTES, _fly, _walk_service

START = dt.datetime(2026, 12, 7, 15, 0, tzinfo=dt.timezone.utc)
def fly(center, width):
    value = _fly(center, width, WALK_QUOTES)
    return dataclasses.replace(
        value, lower_symbol=value.lower_quote.symbol, center_symbol=value.center_quote.symbol,
        upper_symbol=value.upper_quote.symbol,
    )


FIRST = fly(7300, 40)
OTHER = fly(7315, 30)


class Store:
    """Simulate autocommit plus the session's lock. Restart reuses the same rows."""

    def __init__(self):
        self.rows = []
        self.holders = set()
        self.fail_read = False
        self.fail_locked_read = False
        self.fail_admit = False
        self.fail_exhaustion = False

    async def acquire(self):
        return Connection(self)

    async def release(self, conn):
        assert conn.key is None

    async def fetchval(self, sql, *args):
        assert "SELECT EXISTS" in sql
        if self.fail_read:
            raise ConnectionError("admission read unavailable")
        underlying, day = args
        return any(
            event == "entry_walk_admitted" and asset == underlying and data["trade_date"] == day
            for event, data, asset in self.rows
        )

    async def execute(self, sql, *args):
        assert "INSERT INTO decision_log" in sql
        event, data, asset = args
        if event == "entry_exhausted" and self.fail_exhaustion:
            raise ConnectionError("exhaustion telemetry unavailable")
        self.rows.append((event, json.loads(data), asset))
        if event == "entry_walk_admitted" and self.fail_admit:
            raise ConnectionError("admission committed but reply was lost")
        return "INSERT 0 1"


class Connection:
    def __init__(self, store):
        self.store = store
        self.key = None

    def is_closed(self):
        return False

    async def fetchval(self, sql, *args):
        if "pg_try_advisory_lock" not in sql:
            assert self.key
            if self.store.fail_locked_read:
                raise ConnectionError("admission read unavailable on lock connection")
            return await self.store.fetchval(sql, *args)
        key, = args
        if key in self.store.holders:
            return False
        self.key = key
        self.store.holders.add(key)
        return True

    async def execute(self, sql, *args):
        if "pg_advisory_unlock" not in sql:
            assert self.key
            return await self.store.execute(sql, *args)
        assert self.key == args[0]
        self.store.holders.remove(self.key)
        self.key = None


def live_walk(monkeypatch, store, clock, *, quotes=None, selections=None, asset="SPX"):
    service, om, _, results = _walk_service(
        iter(quotes or [WALK_QUOTES] * 30), iter(selections or [FIRST] * 30), timeout=60,
    )
    service.config.execution.paper_trading = False
    service.config.strategy.underlying = asset
    service.schwab.get_account_balances.return_value = {"buying_power": 10_000}
    service._live_chain_snapshot_fresh = AsyncMock(return_value=True)
    db = SimpleNamespace(pool=store)
    service.trade_queries.db = db
    service.decision_queries = DecisionQueries(db)
    monkeypatch.setattr("butterfly_guy.services.trade_service.now_eastern", lambda: clock.now)
    monkeypatch.setattr("butterfly_guy.services.trade_service.get_0dte_expiration",
                        lambda: clock.now.date())
    monkeypatch.setattr("butterfly_guy.services.trade_service.time_in_window",
                        lambda *a: clock.now < clock.end)
    monkeypatch.setattr("butterfly_guy.services.trade_service.monotonic",
                        lambda: (clock.now - START).total_seconds())
    choose = MagicMock(side_effect=results)
    monkeypatch.setattr("butterfly_guy.services.trade_service.select_entry_candidate", choose)
    return service, om, choose


async def run_entry_loop(monkeypatch, service, iterations):
    remaining = iterations

    async def sleep(_seconds):
        nonlocal remaining
        remaining -= 1
        if remaining == 0:
            raise asyncio.CancelledError

    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    monkeypatch.setattr("butterfly_guy.scripts.run_live.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await entry_loop(service, SimpleNamespace(config=service.config))


def clock_at(now=START):
    return SimpleNamespace(now=now, end=START + dt.timedelta(minutes=30))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_leg", [True, False])
async def test_outer_loop_never_selects_a_second_fly_after_admission(monkeypatch, missing_leg):
    quotes = [WALK_QUOTES, WALK_QUOTES[3:]] + [WALK_QUOTES] * 15 if missing_leg else None
    selections = [FIRST] + [OTHER] * 20
    service, om, choose = live_walk(monkeypatch, Store(), clock_at(),
                                    quotes=quotes, selections=selections)
    await run_entry_loop(monkeypatch, service, 3)

    calls = om.execute_single_attempt.await_args_list
    assert [call.args[0].center_strike for call in calls] == [7300] * (1 if missing_leg else 4)
    assert choose.call_count <= (2 if missing_leg else 4)


@pytest.mark.asyncio
async def test_restart_keeps_admission_consumed_and_isolates_asset_and_session(monkeypatch):
    store, clock = Store(), clock_at()
    first, om, _ = live_walk(monkeypatch, store, clock)
    await run_entry_loop(monkeypatch, first, 1)
    assert om.execute_single_attempt.await_count == 4

    restarted, om, _ = live_walk(monkeypatch, store, clock)
    await run_entry_loop(monkeypatch, restarted, 2)
    om.execute_single_attempt.assert_not_awaited()
    restarted.config.execution.entry_pricing = "ask"
    await run_entry_loop(monkeypatch, restarted, 2)
    om.execute_single_attempt.assert_not_awaited()

    other, om, _ = live_walk(monkeypatch, store, clock, asset="NDX")
    await run_entry_loop(monkeypatch, other, 1)
    assert om.execute_single_attempt.await_count == 4

    clock.now += dt.timedelta(days=1)
    clock.end += dt.timedelta(days=1)
    next_day, om, _ = live_walk(monkeypatch, store, clock)
    await run_entry_loop(monkeypatch, next_day, 1)
    assert om.execute_single_attempt.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("pre_admission", ["missing_candidate", "data_failure"])
async def test_outer_loop_retries_pre_admission(monkeypatch, pre_admission):
    candidates = [None, *([FIRST] * 8)] if pre_admission == "missing_candidate" else None
    store = Store()
    service, om, choose = live_walk(monkeypatch, store, clock_at(), selections=candidates)
    if pre_admission == "missing_candidate":
        no_candidate = choose.side_effect.__next__()
        choose.side_effect = [
            dataclasses.replace(no_candidate, candidates=(), per_width_bests=()),
            *choose.side_effect,
        ]
    else:
        service.schwab.get_option_chain.side_effect = [ConnectionError(), *([{}] * 8)]
    await run_entry_loop(monkeypatch, service, 2)
    assert om.execute_single_attempt.await_count == 4
    assert len([ev for ev in store.rows if ev[0] == "entry_walk_admitted"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["fail_read", "fail_locked_read", "fail_admit"])
async def test_no_order_on_unconfirmed_admission(monkeypatch, fault):
    store = Store()
    setattr(store, fault, True)
    service, om, _ = live_walk(monkeypatch, store, clock_at())
    await run_entry_loop(monkeypatch, service, 2)
    om.execute_single_attempt.assert_not_awaited()
    assert not store.holders


@pytest.mark.asyncio
@pytest.mark.parametrize("pricing", ["mid_walk", "ask"])
@pytest.mark.parametrize(("clock_at_start", "advance", "has_intent", "fail_terminalize"), [
    (START, 60, False, False),
    (START + dt.timedelta(minutes=29, seconds=59), 1, False, False),
    (START + dt.timedelta(minutes=29, seconds=59), 1, True, False),
    (START + dt.timedelta(minutes=29, seconds=59), 1, True, True),
])
async def test_awaited_preparation_cannot_submit_after_deadline(
    monkeypatch, clock_at_start, advance, has_intent, fail_terminalize, pricing,
):
    if pricing == "ask" and clock_at_start == START:
        # Ask mode has the session cutoff, independent of the mid-walk budget.
        clock_at_start = START + dt.timedelta(minutes=29)
    clock = clock_at(clock_at_start)
    store = Store()
    service, _, _ = live_walk(monkeypatch, store, clock)
    service.config.execution.entry_pricing = pricing
    om, broker = make_order_manager(service.config.execution)
    service.order_manager = om

    async def read_quote(_candidate, *, match_symbols=False):
        if not has_intent:
            clock.now += dt.timedelta(seconds=advance)
        return LiveSpread(3.40, 3.65, 3.90)

    rows = {}
    if has_intent:
        def create(*_):
            rows[1] = "SUBMITTING"
            clock.now += dt.timedelta(seconds=advance)
            return 1

        async def terminalize(sql, intent_id, *args):
            assert "broker_order_id IS NULL" in sql and "status = 'SUBMITTING'" in sql
            assert args == ("ENTRY",) or "side = 'ENTRY'" in sql
            assert rows[intent_id] == "SUBMITTING"
            if fail_terminalize:
                raise ConnectionError("intent terminalization unavailable")
            rows[intent_id] = "CANCELED"
            return "UPDATE 1"

        om.intent_queries = OrderIntentQueries(SimpleNamespace(pool=SimpleNamespace(
            fetchval=AsyncMock(side_effect=create), fetch=AsyncMock(return_value=[]),
            execute=terminalize,
        )))
    om._fetch_live_spread = read_quote
    om._wait_for_fill = AsyncMock(side_effect=AssertionError("broker submit passed cutoff"))

    if fail_terminalize:
        monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
        with pytest.raises(LiveTradingHaltedError, match="reconcile unsent intent"):
            await entry_loop(service, SimpleNamespace(config=service.config))
    else:
        await run_entry_loop(monkeypatch, service, 1)

    broker.place_order.assert_not_awaited()
    assert rows == ({1: "SUBMITTING" if fail_terminalize else "CANCELED"} if has_intent else {})
    assert not store.holders


@pytest.mark.asyncio
async def test_terminal_audit_failure_cannot_rearm_the_walk(monkeypatch):
    store = Store()
    store.fail_exhaustion = True
    service, om, _ = live_walk(monkeypatch, store, clock_at())
    await run_entry_loop(monkeypatch, service, 3)
    assert om.execute_single_attempt.await_count == 4
    assert not store.holders


@pytest.mark.asyncio
async def test_ambiguous_broker_order_halts_outer_loop_and_consumes_admission(monkeypatch):
    store, clock = Store(), clock_at()
    service, om, _ = live_walk(monkeypatch, store, clock)
    om.execute_single_attempt.side_effect = AmbiguousOrderError("lost broker acknowledgement")
    monkeypatch.setattr("butterfly_guy.scripts.run_live.is_market_open", lambda: True)
    with pytest.raises(LiveTradingHaltedError, match="lost broker acknowledgement"):
        await entry_loop(service, SimpleNamespace(config=service.config))
    om.execute_single_attempt.assert_awaited_once()
    assert not store.holders

    restarted, om, _ = live_walk(monkeypatch, store, clock)
    await run_entry_loop(monkeypatch, restarted, 2)
    om.execute_single_attempt.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_after_task_cancellation_cannot_readmit(monkeypatch):
    store, clock = Store(), clock_at()
    service, om, _ = live_walk(monkeypatch, store, clock)
    om.execute_single_attempt.side_effect = asyncio.CancelledError
    await run_entry_loop(monkeypatch, service, 2)
    assert not store.holders

    restarted, om, _ = live_walk(monkeypatch, store, clock)
    await run_entry_loop(monkeypatch, restarted, 2)
    om.execute_single_attempt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["mid_walk", "ask"])
async def test_fresh_broker_quote_cannot_substitute_a_same_strike_contract(monkeypatch, rule):
    store, clock = Store(), clock_at()
    service, _, _ = live_walk(monkeypatch, store, clock)
    service.config.execution.entry_pricing = rule
    service.config.execution.price_ladder_steps = 1
    om, broker = make_order_manager(service.config.execution)
    service.order_manager = om
    chain = make_chain_data(START.date(), 7260, 7300, 7340, 1, 4, 10)
    strikes = chain["putExpDateMap"][f"{START.date()}:0"]
    strikes["7260"][0]["symbol"] = FIRST.lower_symbol
    strikes["7300"][0]["symbol"] = "OTHER ROOT AT THE SAME STRIKE"
    strikes["7340"][0]["symbol"] = FIRST.upper_symbol
    broker.get_option_chain.side_effect = None
    broker.get_option_chain.return_value = chain
    om._wait_for_fill = AsyncMock(return_value=None)
    om._cancel_then_settle = AsyncMock()
    om._check_post_cancel_fill = AsyncMock(return_value=None)

    await run_entry_loop(monkeypatch, service, 2 if rule == "mid_walk" else 1)

    broker.place_order.assert_not_awaited()
    assert broker.get_option_chain.await_count == 1


@pytest.mark.asyncio
async def test_later_steps_use_the_original_deadline_inside_the_entry_window(monkeypatch):
    store, clock = Store(), clock_at()
    service, om, _ = live_walk(monkeypatch, store, clock)

    async def unfilled(_candidate, _limit, **kwargs):
        assert kwargs["entry_can_submit"]()
        clock.now += dt.timedelta(seconds=35)

    om.execute_single_attempt.side_effect = unfilled
    await run_entry_loop(monkeypatch, service, 3)
    assert om.execute_single_attempt.await_count == 2
    admitted = [data for event, data, _ in store.rows if event == "entry_walk_admitted"]
    assert len(admitted) == 1
    assert dt.datetime.fromisoformat(admitted[0]["deadline"]) == START + dt.timedelta(seconds=60)


@pytest.mark.asyncio
async def test_admission_is_rechecked_under_the_lock_after_a_concurrent_scan(monkeypatch):
    store, clock = Store(), clock_at()
    stale, stale_om, _ = live_walk(monkeypatch, store, clock)
    winner, winner_om, _ = live_walk(monkeypatch, store, clock)
    scanned = asyncio.Event()
    resume = asyncio.Event()

    async def slow_selection_report(*_args, **_kwargs):
        scanned.set()
        await resume.wait()
        return {}

    stale._entry_selection_parity_report = slow_selection_report
    task = asyncio.create_task(stale.attempt_entry())
    try:
        await asyncio.wait_for(scanned.wait(), timeout=2)
        await winner.attempt_entry()
    finally:
        resume.set()
        await task

    stale_om.execute_single_attempt.assert_not_awaited()
    assert winner_om.execute_single_attempt.await_count == 4
    assert len([event for event, _, _ in store.rows if event == "entry_walk_admitted"]) == 1
    assert not store.holders


@pytest.mark.asyncio
async def test_ask_mode_retains_ordinary_retries_inside_the_window(monkeypatch):
    store, clock = Store(), clock_at()
    service, _, _ = live_walk(monkeypatch, store, clock, selections=[FIRST, OTHER] * 10)
    service.config.execution.entry_pricing = "ask"
    om, broker = make_order_manager(service.config.execution)
    service.order_manager = om
    first_chain, lower = _authoritative_chain(clock)
    lower.pop("mark")
    second_chain = make_chain_data(START.date(), 7285, 7315, 7345, 1, 4, 10)
    strikes = second_chain["putExpDateMap"][f"{START.date()}:0"]
    for strike, symbol in zip(("7285", "7315", "7345"),
                              (OTHER.lower_symbol, OTHER.center_symbol, OTHER.upper_symbol)):
        strikes[strike][0]["symbol"] = symbol
    broker.get_option_chain.side_effect = [first_chain, second_chain]
    service.config.execution.price_ladder_steps = 2
    om._wait_for_fill = AsyncMock(return_value=None)
    om._cancel_then_settle = AsyncMock()
    om._check_post_cancel_fill = AsyncMock(return_value=None)

    await run_entry_loop(monkeypatch, service, 1)

    broker.place_order.assert_awaited_once()
    assert om.builder.build_butterfly_open.call_args.args[0] == OTHER
    assert not [event for event, _, _ in store.rows if event == "entry_walk_admitted"]
    assert not store.holders


def _authoritative_chain(clock):
    chain = make_chain_data(START.date(), 7260, 7300, 7340, 1, 4, 10)
    strikes = chain["putExpDateMap"][f"{START.date()}:0"]
    for strike, symbol in zip(("7260", "7300", "7340"),
                              (FIRST.lower_symbol, FIRST.center_symbol, FIRST.upper_symbol)):
        strikes[strike][0].update(symbol=symbol, quoteTimeInLong=clock.now.timestamp() * 1000)
    return chain, strikes["7260"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [("bid", "ask", "mark"), ("mark",), ("bid",), ("ask",)])
@pytest.mark.parametrize("rule", ["mid_walk", "ask"])
async def test_authoritative_quote_requires_explicit_prices_for_every_selected_leg(
    monkeypatch, missing, rule,
):
    store, clock = Store(), clock_at()
    service, _, _ = live_walk(monkeypatch, store, clock)
    service.config.execution.entry_pricing = rule
    service.config.execution.live_test_date = START.date()
    monkeypatch.setattr("butterfly_guy.services.trade_service.session_date", lambda: START.date())
    monkeypatch.setattr("butterfly_guy.core.time_utils.session_date", lambda: START.date())
    monkeypatch.setattr("butterfly_guy.execution.order_manager.now_utc", lambda: clock.now)
    om, broker = make_order_manager(service.config.execution)
    service.order_manager = om
    chain, lower = _authoritative_chain(clock)
    for field in missing:
        lower.pop(field)
    broker.get_option_chain.side_effect = None
    broker.get_option_chain.return_value = chain
    om._wait_for_fill = AsyncMock(return_value=None)
    om._cancel_then_settle = AsyncMock()
    om._check_post_cancel_fill = AsyncMock(return_value=None)

    await run_entry_loop(monkeypatch, service, 2)

    broker.place_order.assert_not_awaited()


@pytest.mark.parametrize("missing", [("bid", "ask", "mark"), ("mark",), ("bid",), ("ask",)])
def test_locked_selection_reprice_rejects_missing_raw_prices(monkeypatch, missing):
    from butterfly_guy.services.trade_service import _reprice_locked_fly

    service, _, _ = live_walk(monkeypatch, Store(), clock_at())
    del service._parse_chain_to_quotes  # use the production chain conversion
    chain, lower = _authoritative_chain(clock_at())
    for field in missing:
        lower.pop(field)
    quotes = service._parse_chain_to_quotes(chain, START.date())

    assert _reprice_locked_fly(FIRST, quotes, 7373, match_symbols=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["mid_walk", "ask"])
async def test_explicit_zero_bid_can_still_price_and_submit_a_selected_fly(monkeypatch, rule):
    clock = clock_at()
    service, _, _ = live_walk(monkeypatch, Store(), clock)
    service.config.execution.entry_pricing = rule
    om, broker = make_order_manager(service.config.execution)
    service.order_manager = om
    chain, lower = _authoritative_chain(clock)
    lower.update(bid=0.0, ask=1.1, mark=0.55)
    broker.get_option_chain.side_effect = None
    broker.get_option_chain.return_value = chain
    om._wait_for_fill = AsyncMock(return_value=None)
    om._cancel_then_settle = AsyncMock()
    om._check_post_cancel_fill = AsyncMock(return_value=None)
    del service._parse_chain_to_quotes
    from butterfly_guy.services.trade_service import _reprice_locked_fly

    quotes = service._parse_chain_to_quotes(chain, START.date())
    assert _reprice_locked_fly(FIRST, service._live_selectable_quotes(quotes),
                               7373, match_symbols=True) is not None
    service.schwab.get_option_chain.return_value = chain
    await run_entry_loop(monkeypatch, service, 1)
    assert broker.place_order.await_count > 0
