"""Tests for OrderManager live mark repricing."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import statistics
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asyncpg.exceptions import CheckViolationError, UniqueViolationError
from pydantic import ValidationError

from butterfly_guy.core.config import ExecutionSettings
from butterfly_guy.core.exit_pricing import (
    EXIT_PRICING_RULES,
    exit_limit,
    static_quote_estimate,
)
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote
from butterfly_guy.data.schwab_client import OrderRejectedError
from butterfly_guy.execution.order_manager import (
    ENTRY_PERSIST_TIMEOUT_SECONDS,
    ActiveEntry,
    AmbiguousOrderError,
    BrokerFillError,
    EntryAttemptSnapshot,
    EntryOrderReplacedError,
    EntryOutcome,
    IntentPersistenceError,
    LiveSpread,
    OperatorExitTakeoverError,
    OrderManager,
    PartialFillError,
    TerminalOrderError,
    parse_broker_fill,
)

# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------

def make_settings(**overrides) -> ExecutionSettings:
    defaults = dict(
        price_ladder_step=0.05,
        price_ladder_steps=4,
        retry_interval_seconds=0,
        order_timeout_seconds=300,
        paper_trading=False,
        paper_fill_buffer=0.0,
        paper_slippage_per_spread=0.0,
        paper_commission_per_contract=0.0,
        paper_min_oi_per_leg=0,
    )
    defaults.update(overrides)
    return ExecutionSettings(**defaults)


def make_quote(strike: float, expiration: dt.date) -> OptionQuote:
    return OptionQuote(
        symbol=f"SPXW_{strike}",
        underlying="SPX",
        expiration=expiration,
        strike=strike,
        option_type="PUT",
        bid=1.0,
        ask=1.2,
        mark=1.1,
    )


def make_candidate(
    lower: float,
    center: float,
    upper: float,
    cost: float,
    direction: str = "PUT",
) -> ButterflyCandidate:
    exp = dt.date(2026, 3, 21)
    return ButterflyCandidate(
        direction=direction,
        wing_width=50,
        center_strike=float(center),
        lower_strike=float(lower),
        upper_strike=float(upper),
        cost=cost,
        max_profit=10.0,
        reward_risk=5.0,
        lower_be=float(lower) + 5,
        upper_be=float(upper) - 5,
        distance_from_spot=0.5,
        spot_price=float(center),
        lower_quote=make_quote(float(lower), exp),
        center_quote=make_quote(float(center), exp),
        upper_quote=make_quote(float(upper), exp),
    )


def make_entry_candidate(lower: float, center: float, upper: float, cost: float):
    candidate = make_candidate(lower, center, upper, cost)
    candidate.lower_symbol = candidate.lower_quote.symbol
    candidate.center_symbol = candidate.center_quote.symbol
    candidate.upper_symbol = candidate.upper_quote.symbol
    return candidate


def make_order_manager(settings: ExecutionSettings, underlying: str = "SPX"):
    schwab = MagicMock()
    schwab.get_option_chain = AsyncMock(
        side_effect=lambda _symbol, expiration: make_chain_data(
            expiration,
            5900,
            5950,
            6000,
            1.1,
            1.5,
            2.4,
        )
    )
    # A resting order works until the bot cancels it, then reads CANCELED like Schwab's.
    cancelled: set[str] = set()
    schwab.place_order = AsyncMock(side_effect=lambda _spec: (cancelled.clear(), "ORD1")[1])
    schwab.cancel_order = AsyncMock(side_effect=cancelled.add)
    schwab.get_order_status = AsyncMock(
        side_effect=lambda order_id: {
            "status": "CANCELED" if order_id in cancelled else "WORKING"
        }
    )
    schwab.get_todays_orders = AsyncMock(return_value=[])
    schwab.get_account_snapshot = AsyncMock(
        return_value={"securitiesAccount": {"positions": []}}
    )

    builder = MagicMock()
    builder.build_butterfly_open = MagicMock(return_value={})
    builder.build_butterfly_close = MagicMock(return_value={})

    om = OrderManager(settings, schwab, builder, underlying)
    return om, schwab


def filled_order() -> dict:
    return json.loads(
        (Path(__file__).parent / "fixtures/trade_177_entry_fill_redacted.json").read_text()
    )


def filled_entry_order(candidate: ButterflyCandidate | None = None, **overrides) -> dict:
    """Redacted entry fill fixture stamped with candidate leg symbols and expiration date."""
    cand = candidate or make_entry_candidate(5900, 5950, 6000, 2.5)
    payload = filled_order()
    symbols = (cand.lower_symbol, cand.center_symbol, cand.upper_symbol)
    for leg, symbol in zip(payload["orderLegCollection"], symbols, strict=True):
        leg["instrument"] = {"assetType": "OPTION", "symbol": symbol}
    fill_date = (
        cand.lower_quote.expiration
        if cand.lower_quote is not None
        else dt.date(2026, 3, 21)
    )
    fill_ts = f"{fill_date.isoformat()}T14:00:16+0000"
    for exec_leg in payload["orderActivityCollection"][0]["executionLegs"]:
        exec_leg["time"] = fill_ts
    payload.update(overrides)
    return payload


def broker_fill():
    return parse_broker_fill(filled_order(), 1, "ORD1")


def test_captured_trade_177_fill_uses_execution_net_not_limit() -> None:
    fill = parse_broker_fill(filled_order(), 1, "REDACTED")

    assert fill.net_fill_price == pytest.approx(0.41)
    assert fill.execution_time == dt.datetime(
        2026, 7, 13, 14, 0, 16, tzinfo=dt.timezone.utc
    )
    assert fill.remaining_quantity == 0


def test_fill_parser_combines_multiple_activities_and_nested_executions() -> None:
    payload = filled_order()
    payload["quantity"] = payload["filledQuantity"] = 2
    payload["orderLegCollection"][0]["quantity"] = 2
    payload["orderLegCollection"][1]["quantity"] = 4
    payload["orderLegCollection"][2]["quantity"] = 2
    activity = payload.pop("orderActivityCollection")[0]
    payload["childOrderStrategies"] = [
        {
            "orderLegCollection": payload["orderLegCollection"],
            "orderActivityCollection": [activity],
        },
        {
            "orderLegCollection": payload["orderLegCollection"],
            "orderActivityCollection": [activity],
        },
    ]

    assert parse_broker_fill(payload, 2).net_fill_price == pytest.approx(0.41)


@pytest.mark.parametrize(
    "mutation, message",
    [
        (
            lambda payload: payload["orderActivityCollection"][0]["executionLegs"][0].pop(
                "time"
            ),
            "time",
        ),
        (
            lambda payload: payload["orderActivityCollection"][0]["executionLegs"][0].pop(
                "price"
            ),
            "execution evidence",
        ),
        (lambda payload: payload.pop("orderActivityCollection"), "executions"),
        (lambda payload: payload.update(filledQuantity=0), "quantity"),
        (lambda payload: payload.update(remainingQuantity=1), "quantity"),
        (lambda payload: payload["orderLegCollection"][1].update(quantity=1), "ratio"),
    ],
)
def test_fill_parser_fails_closed_on_incomplete_or_inconsistent_evidence(
    mutation, message: str
) -> None:
    payload = filled_order()
    mutation(payload)

    with pytest.raises(BrokerFillError, match=message):
        parse_broker_fill(payload, 1)


def make_chain_data(
    expiration: dt.date,
    lower: float,
    center: float,
    upper: float,
    lower_mark: float,
    center_mark: float,
    upper_mark: float,
    direction: str = "PUT",
) -> dict:
    map_key = "callExpDateMap" if direction == "CALL" else "putExpDateMap"
    exp_key = f"{expiration}:0"
    return {
        map_key: {
            exp_key: {
                str(lower): [
                    {
                        "symbol": f"SPXW_{float(lower)}",
                        "mark": lower_mark, "bid": lower_mark - 0.1, "ask": lower_mark + 0.1,
                    }
                ],
                str(center): [
                    {
                        "symbol": f"SPXW_{float(center)}",
                        "mark": center_mark,
                        "bid": center_mark - 0.1,
                        "ask": center_mark + 0.1,
                    }
                ],
                str(upper): [
                    {
                        "symbol": f"SPXW_{float(upper)}",
                        "mark": upper_mark, "bid": upper_mark - 0.1, "ask": upper_mark + 0.1,
                    }
                ],
            }
        }
    }


def make_chain_data_with_spread(
    expiration: dt.date,
    lower: float,
    center: float,
    upper: float,
    lower_bid: float,
    lower_mark: float,
    lower_ask: float,
    center_bid: float,
    center_mark: float,
    center_ask: float,
    upper_bid: float,
    upper_mark: float,
    upper_ask: float,
    direction: str = "PUT",
) -> dict:
    map_key = "callExpDateMap" if direction == "CALL" else "putExpDateMap"
    exp_key = f"{expiration}:0"
    return {
        map_key: {
            exp_key: {
                str(lower): [
                    {
                        "symbol": f"SPXW_{float(lower)}",
                        "bid": lower_bid, "mark": lower_mark, "ask": lower_ask,
                    }
                ],
                str(center): [
                    {
                        "symbol": f"SPXW_{float(center)}",
                        "bid": center_bid, "mark": center_mark, "ask": center_ask,
                    }
                ],
                str(upper): [
                    {
                        "symbol": f"SPXW_{float(upper)}",
                        "bid": upper_bid, "mark": upper_mark, "ask": upper_ask,
                    }
                ],
            }
        }
    }


# ---------------------------------------------------------------------------
# _fetch_live_spread
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_live_spread_returns_correct_bid_mark_ask():
    settings = make_settings()
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)

    # lower_bid=1.0, lower_mark=1.1, lower_ask=1.2
    # center_bid=1.4, center_mark=1.5, center_ask=1.6
    # upper_bid=2.3, upper_mark=2.4, upper_ask=2.5
    # spread_bid = 1.0 + 2.3 - 2*1.6 = -0.9
    # spread_mark = 1.1 + 2.4 - 2*1.5 = 0.5
    # spread_ask = 1.2 + 2.5 - 2*1.4 = 0.9
    schwab.get_option_chain = AsyncMock(
        return_value=make_chain_data_with_spread(
            exp, 5900, 5950, 6000,
            1.0, 1.1, 1.2,
            1.4, 1.5, 1.6,
            2.3, 2.4, 2.5,
        )
    )

    result = await om._fetch_live_spread(candidate)

    assert result is not None
    assert result.mark == pytest.approx(0.5)
    assert result.bid == pytest.approx(1.0 + 2.3 - 2 * 1.6)
    assert result.ask == pytest.approx(1.2 + 2.5 - 2 * 1.4)


@pytest.mark.asyncio
async def test_fetch_live_spread_uses_separate_market_data_provider():
    settings = make_settings()
    om, schwab = make_order_manager(settings)
    market_data = AsyncMock()
    om.market_data = market_data
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    expiration = candidate.lower_quote.expiration
    market_data.get_option_chain.return_value = make_chain_data(
        expiration,
        5900,
        5950,
        6000,
        1.1,
        1.5,
        2.4,
    )

    assert await om._fetch_live_spread(candidate) is not None
    market_data.get_option_chain.assert_awaited_once()
    schwab.get_option_chain.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_quote_capture_does_not_wait_or_replace_the_ladder_quote():
    om, schwab = make_order_manager(make_settings(record_live_execution=True))
    om.intent_queries = AsyncMock()
    candidate = make_candidate(5900, 5950, 6000, 1.25)
    submit_quote = {"spread": {"bid": 1.5}}
    cancel_quote = {"legs": [{"bid_size": 8, "ask_size": 12}]}
    om._spread_observation = submit_quote
    allow_sample = asyncio.Event()

    async def sample(_candidate):
        await allow_sample.wait()
        return None, cancel_quote

    with patch.object(om, "_load_spread_observation", side_effect=sample):
        await asyncio.wait_for(om._cancel_then_settle("test-order", candidate, 42), timeout=1)
        schwab.cancel_order.assert_awaited_once_with("test-order")
        om.intent_queries.append_execution_observation.assert_not_awaited()
        allow_sample.set()
        await om.stop_background_tasks()

    intent_id, observation = om.intent_queries.append_execution_observation.await_args.args
    assert intent_id == 42
    assert observation["phase"] == "cancel_requested"
    assert observation["quote"] == cancel_quote
    assert observation["event_at"] <= observation["observed_at"]
    assert om._spread_observation is submit_quote


@pytest.mark.asyncio
async def test_fetch_live_spread_returns_none_on_exception():
    settings = make_settings()
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)

    schwab.get_option_chain = AsyncMock(side_effect=RuntimeError("network error"))

    result = await om._fetch_live_spread(candidate)

    assert result is None


@pytest.mark.asyncio
async def test_live_entry_blocks_when_open_orders_check_fails():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    schwab.get_todays_orders = AsyncMock(side_effect=RuntimeError("orders unavailable"))

    result = await om.execute_single_attempt(candidate, limit_price=2.50)

    assert result is None
    schwab.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_single_attempt_blocks_when_working_order_exists():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    schwab.get_todays_orders = AsyncMock(
        return_value=[{"status": "WORKING", "orderId": "OPEN1"}]
    )

    result = await om.execute_single_attempt(candidate, limit_price=2.50)

    assert result is None
    schwab.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_single_attempt_blocks_when_child_order_is_working():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    schwab.get_todays_orders = AsyncMock(
        return_value=[
            {
                "status": "CANCELED",
                "childOrderStrategies": [{"status": "WORKING", "orderId": "OPEN1"}],
            }
        ]
    )

    result = await om.execute_single_attempt(candidate, limit_price=2.50)

    assert result is None
    schwab.place_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe_status", ["PARTIALLY_FILLED", "CANCEL_PENDING"])
async def test_single_attempt_raises_on_partial_or_cancel_pending_status(unsafe_status):
    settings = make_settings(paper_trading=False, retry_interval_seconds=2)
    om, schwab = make_order_manager(settings)
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    schwab.get_order_status = AsyncMock(return_value={"status": unsafe_status})

    with pytest.raises(PartialFillError):
        await om.execute_single_attempt(candidate, limit_price=2.50)

    schwab.cancel_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe_status", ["PARTIALLY_FILLED", "CANCEL_PENDING"])
async def test_single_attempt_raises_on_partial_or_cancel_pending_child_status(
    unsafe_status,
):
    settings = make_settings(paper_trading=False, retry_interval_seconds=2)
    om, schwab = make_order_manager(settings)
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    schwab.get_order_status = AsyncMock(
        return_value={
            "status": "WORKING",
            "childOrderStrategies": [{"status": unsafe_status}],
        }
    )

    with pytest.raises(PartialFillError):
        await om.execute_single_attempt(candidate, limit_price=2.50)

    schwab.cancel_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["REJECTED", "EXPIRED"])
async def test_single_attempt_aborts_terminal_failure_without_cancel(
    terminal_status: str,
):
    settings = make_settings(paper_trading=False, retry_interval_seconds=2)
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    payload = {"status": terminal_status, "orderId": "ORD1"}
    schwab.get_order_status = AsyncMock(return_value=payload)

    with patch("butterfly_guy.execution.order_manager.asyncio.sleep", new=AsyncMock()), \
         pytest.raises(RuntimeError, match=terminal_status):
        await om.execute_single_attempt(candidate, limit_price=2.50)

    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_not_called()
    om.intent_queries.update_broker_status.assert_awaited_once_with(
        42, terminal_status, payload
    )
    om.intent_queries.mark_unknown.assert_not_called()


@pytest.mark.asyncio
async def test_single_attempt_aborts_rejected_child_even_if_parent_is_filled():
    settings = make_settings(paper_trading=False, retry_interval_seconds=2)
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    payload = {
        "status": "FILLED",
        "orderId": "ORD1",
        "childOrderStrategies": [{"status": "REJECTED"}],
    }
    schwab.get_order_status = AsyncMock(return_value=payload)

    with pytest.raises(RuntimeError, match="REJECTED"):
        await om.execute_single_attempt(candidate, limit_price=2.50)

    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_not_called()
    om.intent_queries.update_broker_status.assert_awaited_once_with(
        42, "REJECTED", payload
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["REJECTED", "EXPIRED"])
async def test_exit_ladder_aborts_terminal_failure_without_cancel_or_resubmit(
    terminal_status: str,
):
    settings = make_settings(
        paper_trading=False,
        retry_interval_seconds=2,
        price_ladder_steps=2,
    )
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    payload = {"status": terminal_status, "orderId": "ORD1"}
    schwab.get_order_status = AsyncMock(return_value=payload)

    base = dt.datetime(2026, 7, 13, 14, 0, tzinfo=dt.timezone.utc)
    def fake_now() -> dt.datetime:
        # Let the first submit happen, then bound a broken ladder that tries to retry.
        return base + dt.timedelta(seconds=301) if schwab.place_order.await_count else base

    with patch(
        "butterfly_guy.execution.order_manager.now_utc", side_effect=fake_now
    ), patch(
        "butterfly_guy.execution.order_manager.asyncio.sleep", new=AsyncMock()
    ), patch.object(
        om, "_fetch_live_spread", new=AsyncMock(return_value=None)
    ), pytest.raises(RuntimeError, match=terminal_status):
        await om.execute_exit(candidate, current_value=3.00, quantity=1, trade_id=7)

    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_not_called()
    om.intent_queries.update_broker_status.assert_awaited_once_with(
        42, terminal_status, payload
    )
    om.intent_queries.mark_unknown.assert_not_called()


@pytest.mark.asyncio
async def test_exit_ladder_stops_after_ambiguous_submit():
    om, schwab = make_order_manager(
        make_settings(paper_trading=False, price_ladder_steps=2)
    )
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.place_order.side_effect = RuntimeError("missing Location")

    with patch.object(
        om, "_fetch_live_spread", new=AsyncMock(return_value=None)
    ), pytest.raises(AmbiguousOrderError, match="outcome is unknown"):
        await om.execute_exit(
            make_candidate(5900, 5950, 6000, 2.50),
            current_value=3.00,
            trade_id=7,
        )

    schwab.place_order.assert_awaited_once()
    om.intent_queries.mark_unknown.assert_awaited_once_with(42, "missing Location")


@pytest.mark.asyncio
async def test_active_entry_waits_only_for_its_live_order_and_wakes_on_clear():
    entry = ActiveEntry()
    entry.begin(42)
    assert not await entry.wait_for_persistence(42, "ORD1")
    entry.bind_order("ORD1")
    assert not await entry.wait_for_persistence(43, "ORD1")
    assert not await entry.wait_for_persistence(42, "ORD2")

    waiter = asyncio.create_task(entry.wait_for_persistence(42, "ORD1"))
    await asyncio.sleep(0)
    assert not waiter.done()
    entry.clear()
    assert await asyncio.wait_for(waiter, timeout=1)
    assert not await entry.wait_for_persistence(42, "ORD1")


@pytest.mark.asyncio
async def test_active_entry_rejects_done_and_cancelling_owners():
    entry = ActiveEntry()

    async def owner():
        entry.begin(42)
        entry.bind_order("ORD1")
        await asyncio.Event().wait()

    task = asyncio.create_task(owner())
    await asyncio.sleep(0)
    task.cancel()
    assert not await entry.wait_for_persistence(42, "ORD1")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not await entry.wait_for_persistence(42, "ORD1")


@pytest.mark.asyncio
async def test_reconciler_first_fill_starts_one_deadline_and_cannot_cancel_owner():
    entry = ActiveEntry()
    entry.begin(42)
    entry.bind_order("ORD1")
    with patch("butterfly_guy.execution.order_manager.monotonic", return_value=0) as clock:
        waiter = asyncio.create_task(entry.wait_for_persistence(42, "ORD1"))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        clock.return_value = ENTRY_PERSIST_TIMEOUT_SECONDS
        entry.observe_fill(42)
        with pytest.raises(TimeoutError):
            await entry.wait_for_persistence(42, "ORD1")


@pytest.mark.asyncio
@pytest.mark.parametrize("post_cancel", [False, True])
async def test_entry_owns_fill_before_status_write_through_return(post_cancel):
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=0 if post_cancel else 2))
    om.active_entry = MagicMock(wraps=ActiveEntry())
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.get_order_status = AsyncMock(return_value=filled_entry_order())

    async def place_order(_spec):
        om.active_entry.begin.assert_called_once_with(42)
        return "ORD1"

    async def mark_order_id(intent_id, order_id):
        om.active_entry.bind_order.assert_called_once_with(order_id, attempt_id=1)

    schwab.place_order.side_effect = place_order
    om.intent_queries.mark_broker_order_id.side_effect = mark_order_id
    with patch("butterfly_guy.execution.order_manager.monotonic", return_value=0) as clock:
        async def update_status(intent_id, status, payload=None):
            if status == "FILLED":
                clock.return_value = ENTRY_PERSIST_TIMEOUT_SECONDS

        om.intent_queries.update_broker_status.side_effect = update_status
        result = await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.5), 2.5)
        assert result["intent_id"] == 42
        assert schwab.cancel_order.await_count == int(post_cancel)
        with pytest.raises(TimeoutError):
            await om.active_entry.wait_for_persistence(42, "ORD1")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["unfilled", "error", "cancelled"])
async def test_entry_releases_ownership_without_a_fill(outcome):
    om, schwab = make_order_manager(make_settings())
    om.active_entry = ActiveEntry()
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    if outcome == "unfilled":
        assert await om.execute_single_attempt(candidate, 2.5) is None
    else:
        error = RuntimeError if outcome == "error" else asyncio.CancelledError
        om.intent_queries.mark_broker_order_id.side_effect = error()
        with pytest.raises(AmbiguousOrderError if outcome == "error" else asyncio.CancelledError):
            await om.execute_single_attempt(candidate, 2.5)
    schwab.place_order.assert_awaited_once()
    assert not await om.active_entry.wait_for_persistence(42, "ORD1")


@pytest.mark.asyncio
async def test_active_entry_on_time_release_with_delayed_waiter_scheduling():
    entry = ActiveEntry()
    now = 100.0
    real_wait = asyncio.wait

    async def delayed_wait(fs, *, timeout=None, return_when=asyncio.FIRST_COMPLETED):
        nonlocal now
        done, pending = await real_wait(fs, timeout=timeout, return_when=return_when)
        # Simulate event-loop stall: waiter resumes well after the deadline even
        # though the owner actually completed before the deadline expired.
        now = 115.0
        return done, pending

    with patch("butterfly_guy.execution.order_manager.monotonic", side_effect=lambda: now):
        attempt_id = entry.begin(42)
        entry.bind_order("ORD1")
        deadline = entry.observe_fill(42)
        assert deadline == pytest.approx(110.0)

        with patch("butterfly_guy.execution.order_manager.asyncio.wait", side_effect=delayed_wait):
            waiter = asyncio.create_task(
                entry.wait_for_persistence(42, "ORD1", attempt_id=attempt_id)
            )
            await asyncio.sleep(0)
            now = 109.5
            completed = entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=attempt_id)
            assert await asyncio.wait_for(waiter, timeout=1) is True

    assert isinstance(completed, EntryAttemptSnapshot)
    assert completed.attempt_id == attempt_id
    assert completed.outcome is EntryOutcome.SUCCEEDED
    assert completed.first_fill_observed_at == pytest.approx(100.0)
    assert completed.deadline == pytest.approx(110.0)
    assert completed.completed_at == pytest.approx(109.5)
    assert completed.completed_on_time is True
    assert completed.deadline_expired is False
    assert completed.is_expired(now=115.0) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_time", [110.0, 110.25])
async def test_active_entry_late_release_racing_timeout_is_rejected(completion_time):
    entry = ActiveEntry()
    now = 100.0
    real_wait = asyncio.wait

    async def racing_wait(fs, *, timeout=None, return_when=asyncio.FIRST_COMPLETED):
        nonlocal now
        done, pending = await real_wait(fs, timeout=timeout, return_when=return_when)
        # Release became runnable on the same turn as the timeout firing.
        assert done
        return done, pending

    with patch("butterfly_guy.execution.order_manager.monotonic", side_effect=lambda: now):
        attempt_id = entry.begin(42)
        entry.bind_order("ORD1")
        entry.observe_fill(42)

        with patch("butterfly_guy.execution.order_manager.asyncio.wait", side_effect=racing_wait):
            waiter = asyncio.create_task(
                entry.wait_for_persistence(42, "ORD1", attempt_id=attempt_id)
            )
            await asyncio.sleep(0)
            now = completion_time
            entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=attempt_id)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(waiter, timeout=1)

    retained = entry.get_attempt(attempt_id)
    assert retained is not None
    assert retained.outcome is EntryOutcome.TIMED_OUT
    assert retained.completed_at == pytest.approx(completion_time)
    assert retained.deadline == pytest.approx(110.0)
    assert retained.completed_on_time is False
    assert retained.deadline_expired is True
    assert retained.is_expired(now=completion_time) is True


@pytest.mark.asyncio
async def test_active_entry_deadline_expired_before_observation_preserves_owner():
    entry = ActiveEntry()
    now = 10.0
    owner_cancelled = False
    release_owner = asyncio.Event()

    async def owner_task():
        nonlocal owner_cancelled
        try:
            await release_owner.wait()
        except asyncio.CancelledError:
            owner_cancelled = True
            raise

    with patch("butterfly_guy.execution.order_manager.monotonic", side_effect=lambda: now):
        task = asyncio.create_task(owner_task())
        try:
            await asyncio.sleep(0)
            with patch(
                "butterfly_guy.execution.order_manager.asyncio.current_task",
                return_value=task,
            ):
                attempt_id = entry.begin(42)
            entry.bind_order("ORD1")
            entry.observe_fill(42)

            now = 25.0
            with pytest.raises(TimeoutError):
                await entry.wait_for_persistence(42, "ORD1", attempt_id=attempt_id)

            assert not task.done()
            assert not task.cancelled()
            snap = entry.snapshot()
            assert snap is not None
            assert snap.is_active is True
            assert snap.completed_at is None
            assert snap.timed_out_observed_at == pytest.approx(25.0)
            assert snap.deadline_expired is True
            assert snap.is_expired(now=25.0) is True
            assert snap.completed_on_time is None

            # Later completion by the owner still cannot claim success.
            final = entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=attempt_id)
            assert final is not None
            assert final.outcome is EntryOutcome.TIMED_OUT
            assert final.completed_at == pytest.approx(25.0)
            assert final.completed_on_time is False
        finally:
            release_owner.set()
            await task
    assert not owner_cancelled


@pytest.mark.asyncio
async def test_active_entry_cleanup_during_reconciliation_retains_evidence():
    entry = ActiveEntry()
    now = 50.0
    with patch("butterfly_guy.execution.order_manager.monotonic", side_effect=lambda: now):
        attempt_id = entry.begin(42)
        entry.bind_order("  ORD1  ")
        entry.mark_order_persisted(42, "ORD1", attempt_id=attempt_id)
        entry.observe_fill(42, order_id="ORD1", attempt_id=attempt_id)

        waiter = asyncio.create_task(
            entry.wait_for_persistence(42, "  ORD1  ", attempt_id=attempt_id)
        )
        await asyncio.sleep(0)
        now = 54.0
        entry.clear()
        assert await asyncio.wait_for(waiter, timeout=1) is True

    assert entry.snapshot() is None
    assert entry.intent_id is None
    assert entry.order_id is None
    retained = entry.get_attempt(attempt_id)
    assert retained is not None
    assert retained == entry.latest_snapshot()
    assert retained == entry.find_attempt(42, "ORD1")
    assert retained.order_id == "ORD1"
    assert retained.order_id_persisted is True
    assert retained.first_fill_observed_at == pytest.approx(50.0)
    assert retained.deadline == pytest.approx(60.0)
    assert retained.completed_at == pytest.approx(54.0)
    assert retained.outcome is EntryOutcome.SUCCEEDED
    assert retained.completed_on_time is True
    assert entry.find_attempt(42, "ORD2") is None


@pytest.mark.asyncio
async def test_active_entry_owner_cancellation_and_replacement():
    entry = ActiveEntry()
    now = 1.0
    with patch("butterfly_guy.execution.order_manager.monotonic", side_effect=lambda: now):
        started = asyncio.Event()

        async def cancelled_owner():
            aid = entry.begin(41)
            entry.bind_order("ORD41")
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                # Legacy clear() inside a cancelling task must record CANCELLED.
                entry.clear()
            return aid

        task = asyncio.create_task(cancelled_owner())
        await started.wait()
        first_id = entry.attempt_id
        waiter_cancel = asyncio.create_task(entry.wait_for_persistence(41, "ORD41"))
        await asyncio.sleep(0)
        now = 2.0
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.wait_for(waiter_cancel, timeout=1) is False
        cancelled_snap = entry.get_attempt(first_id)
        assert cancelled_snap is not None
        assert cancelled_snap.outcome is EntryOutcome.CANCELLED
        assert cancelled_snap.completed_at == pytest.approx(2.0)

        # Replacement attempt while previous attempt is still active.
        now = 3.0
        old_id = entry.begin(42)
        entry.bind_order("ORD42")
        old_waiter = asyncio.create_task(
            entry.wait_for_persistence(42, "ORD42", attempt_id=old_id)
        )
        await asyncio.sleep(0)
        now = 4.0
        new_id = entry.begin(43)
        entry.bind_order("ORD43")
        assert await asyncio.wait_for(old_waiter, timeout=1) is False

        old_snap = entry.get_attempt(old_id)
        assert old_snap is not None
        assert old_snap.outcome is EntryOutcome.REPLACED
        assert old_snap.completed_at == pytest.approx(4.0)

        # Previous attempt's cleanup or completion must never affect replacement.
        now = 5.0
        entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=old_id)
        assert entry.complete(42, "ORD42", attempt_id=old_id) is None
        current = entry.snapshot()
        assert current is not None
        assert current.attempt_id == new_id
        assert current.intent_id == 43
        assert current.order_id == "ORD43"
        assert current.is_active is True
        assert await entry.wait_for_persistence(42, "ORD42") is False

        new_waiter = asyncio.create_task(
            entry.wait_for_persistence(43, "ORD43", attempt_id=new_id)
        )
        await asyncio.sleep(0)
        now = 6.0
        entry.clear(outcome=EntryOutcome.SUCCEEDED, attempt_id=new_id)
        assert await asyncio.wait_for(new_waiter, timeout=1) is True


@pytest.mark.asyncio
async def test_active_entry_no_deadline_renewal_on_repeated_observations():
    entry = ActiveEntry()
    now = 10.0
    with patch("butterfly_guy.execution.order_manager.monotonic", side_effect=lambda: now):
        attempt_id = entry.begin(42)
        entry.bind_order("ORD1")
        d1 = entry.observe_fill(42)
        now = 15.0
        d2 = entry.observe_fill(42, order_id="ORD1", attempt_id=attempt_id)
        # Mismatched calls are ignored and cannot disturb or renew the deadline.
        assert entry.observe_fill(99) is None
        assert entry.observe_fill(42, order_id="ORD2") is None
        assert entry.observe_fill(42, attempt_id=attempt_id + 1) is None
        now = 22.0
        d3 = entry.observe_fill(42)
        assert d1 == d2 == d3 == pytest.approx(20.0)
        snap = entry.snapshot()
        assert snap is not None
        assert snap.first_fill_observed_at == pytest.approx(10.0)
        assert snap.deadline == pytest.approx(20.0)
        assert snap.timed_out_observed_at == pytest.approx(22.0)

        entry.clear(outcome=EntryOutcome.FAILED, attempt_id=attempt_id)
        now = 30.0
        assert entry.observe_fill(42) is None
        retained = entry.get_attempt(attempt_id)
        assert retained is not None
        assert retained.first_fill_observed_at == pytest.approx(10.0)
        assert retained.deadline == pytest.approx(20.0)
        assert retained.completed_at == pytest.approx(22.0)
        assert retained.outcome is EntryOutcome.FAILED


@pytest.mark.asyncio
async def test_active_entry_exposes_normalized_order_id_before_db_persistence():
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=2))
    om.active_entry = ActiveEntry()
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    allow_db_ack = asyncio.Event()
    db_ack_entered = asyncio.Event()
    schwab.place_order = AsyncMock(return_value="  ORD99  ")
    schwab.get_order_status = AsyncMock(return_value=filled_entry_order(orderId="ORD99"))

    async def mark_order_id(intent_id, order_id):
        db_ack_entered.set()
        await allow_db_ack.wait()

    om.intent_queries.mark_broker_order_id.side_effect = mark_order_id
    entry_task = asyncio.create_task(
        om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.5), 2.5)
    )
    await asyncio.wait_for(db_ack_entered.wait(), timeout=1)

    in_flight = om.active_entry.snapshot()
    assert in_flight is not None
    assert in_flight.intent_id == 42
    assert in_flight.order_id == "ORD99"
    assert in_flight.order_id_persisted is False
    assert in_flight.order_id_persisted_at is None
    assert om.active_entry.order_id == "ORD99"
    assert om.active_entry.order_id_persisted is False

    allow_db_ack.set()
    result = await asyncio.wait_for(entry_task, timeout=1)
    assert result["order_id"] == "ORD99"

    persisted = om.active_entry.snapshot()
    assert persisted is not None
    assert persisted.order_id == "ORD99"
    assert persisted.order_id_persisted is True
    assert persisted.order_id_persisted_at is not None
    assert persisted.first_fill_observed_at is not None
    assert persisted.deadline == pytest.approx(
        persisted.first_fill_observed_at + ENTRY_PERSIST_TIMEOUT_SECONDS
    )


@pytest.mark.asyncio
async def test_active_entry_rejects_blank_and_conflicting_order_ids():
    entry = ActiveEntry()
    entry.begin(42)
    with pytest.raises(ValueError, match="blank"):
        entry.bind_order("   ")
    assert entry.bind_order("ORD1") is True
    assert entry.bind_order("  ORD1  ") is True
    with pytest.raises(ValueError, match="already bound"):
        entry.bind_order("ORD2")

    om, schwab = make_order_manager(make_settings())
    om.active_entry = ActiveEntry()
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.place_order = AsyncMock(return_value="   ")
    with pytest.raises(AmbiguousOrderError):
        await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.5), 2.5)
    latest = om.active_entry.latest_snapshot()
    assert latest is not None
    assert latest.outcome is EntryOutcome.FAILED
    assert latest.order_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected_outcome,exc_type",
    [
        ("unfilled", EntryOutcome.CANCELLED, None),
        ("replaced", EntryOutcome.REPLACED, EntryOrderReplacedError),
        ("cancelled", EntryOutcome.CANCELLED, asyncio.CancelledError),
        ("failed", EntryOutcome.FAILED, AmbiguousOrderError),
    ],
)
async def test_execute_single_attempt_records_distinct_terminal_outcomes(
    scenario, expected_outcome, exc_type
):
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=2))
    om.active_entry = ActiveEntry()
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    candidate = make_entry_candidate(5900, 5950, 6000, 2.5)

    if scenario == "unfilled":
        schwab.get_order_status = AsyncMock(return_value={"status": "CANCELED"})
    elif scenario == "replaced":
        schwab.get_order_status = AsyncMock(return_value={"status": "REPLACED"})
    elif scenario == "cancelled":
        om.intent_queries.mark_broker_order_id.side_effect = asyncio.CancelledError()
    elif scenario == "failed":
        om.intent_queries.mark_broker_order_id.side_effect = RuntimeError("db down")

    if exc_type is None:
        assert await om.execute_single_attempt(candidate, 2.5) is None
    else:
        with pytest.raises(exc_type):
            await om.execute_single_attempt(candidate, 2.5)

    assert om.active_entry.snapshot() is None
    latest = om.active_entry.latest_snapshot()
    assert latest is not None
    assert latest.intent_id == 42
    assert latest.order_id == "ORD1"
    assert latest.outcome is expected_outcome
    assert latest.completed_at is not None


@pytest.mark.asyncio
async def test_rejected_child_with_filled_parent_does_not_start_fill_deadline():
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=2))
    om.active_entry = ActiveEntry()
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.get_order_status = AsyncMock(
        return_value={
            "status": "FILLED",
            "orderId": "ORD1",
            "childOrderStrategies": [{"status": "REJECTED"}],
        }
    )

    with pytest.raises(TerminalOrderError, match="REJECTED"):
        await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.5), 2.5)

    latest = om.active_entry.latest_snapshot()
    assert latest is not None
    assert latest.outcome is EntryOutcome.FAILED
    assert latest.first_fill_observed_at is None
    assert latest.deadline is None


@pytest.mark.asyncio
async def test_post_cancel_fill_records_deadline_before_db_status_write():
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=0))
    om.active_entry = ActiveEntry()
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.get_order_status = AsyncMock(return_value=filled_entry_order())
    seen_before_status_write: list[EntryAttemptSnapshot | None] = []
    now = 200.0

    async def update_status(intent_id, status, payload=None):
        if status == "FILLED":
            seen_before_status_write.append(om.active_entry.snapshot())

    om.intent_queries.update_broker_status.side_effect = update_status
    with patch("butterfly_guy.execution.order_manager.monotonic", side_effect=lambda: now):
        result = await om.execute_single_attempt(
            make_entry_candidate(5900, 5950, 6000, 2.5), 2.5
        )

    assert result is not None
    assert result["post_cancel"] is True
    assert result["intent_id"] == 42
    assert len(seen_before_status_write) == 1
    snap = seen_before_status_write[0]
    assert snap is not None
    assert snap.is_active is True
    assert snap.order_id == "ORD1"
    assert snap.order_id_persisted is True
    assert snap.first_fill_observed_at == pytest.approx(200.0)
    assert snap.deadline == pytest.approx(210.0)
    assert om.active_entry.snapshot() == snap


@pytest.mark.asyncio
async def test_single_attempt_creates_intent_before_live_submit_and_saves_order_id():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    schwab.get_order_status = AsyncMock(return_value=filled_entry_order(candidate))

    result = await om.execute_single_attempt(candidate, limit_price=2.50)

    assert result["intent_id"] == 42
    om.intent_queries.create_intent.assert_awaited_once()
    schwab.place_order.assert_awaited_once()
    om.intent_queries.mark_broker_order_id.assert_awaited_once_with(42, "ORD1")


@pytest.mark.asyncio
async def test_single_attempt_rejects_broker_fill_above_submitted_limit():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)
    schwab.get_order_status = AsyncMock(return_value=filled_entry_order(candidate))

    with pytest.raises(BrokerFillError, match="exceeds submitted limit"):
        await om.execute_single_attempt(
            candidate,
            limit_price=0.40,
        )

    schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_entry_intent_db_failure_prevents_broker_write():
    om, schwab = make_order_manager(
        make_settings(paper_trading=False, retry_interval_seconds=0)
    )
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.side_effect = CheckViolationError("db unavailable")

    with pytest.raises(CheckViolationError, match="db unavailable"):
        await om.execute_single_attempt(
            make_entry_candidate(5900, 5950, 6000, 2.50), limit_price=2.50
        )

    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_exit_intent_db_failure_prevents_broker_write():
    om, schwab = make_order_manager(
        make_settings(paper_trading=False, retry_interval_seconds=0)
    )
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.side_effect = CheckViolationError("db unavailable")

    with patch.object(
        om, "_fetch_live_spread", new=AsyncMock(return_value=None)
    ), pytest.raises(CheckViolationError, match="db unavailable"):
        await om.execute_exit(
            make_candidate(5900, 5950, 6000, 2.50),
            current_value=3.00,
            trade_id=7,
        )

    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "db_error,expected_error",
    [
        (UniqueViolationError("private DB detail"), AmbiguousOrderError),
        (CheckViolationError("db unavailable"), CheckViolationError),
    ],
)
async def test_exit_intent_conflict_halts_but_definitive_failure_remains_retryable(
    db_error, expected_error,
):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.side_effect = db_error

    with pytest.raises(expected_error) as caught:
        await om.execute_exit(
            make_candidate(5900, 5950, 6000, 2.50), current_value=3.00, trade_id=7
        )

    if isinstance(db_error, UniqueViolationError):
        assert str(caught.value) == "an active exit intent already exists for this trade"
        assert caught.value.__cause__ is db_error
    else:
        assert caught.value is db_error
    om.intent_queries.create_intent.assert_awaited_once()
    om.intent_queries.mark_unknown.assert_not_awaited()
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_entry_intent_conflict_logs_distinct_event_and_preserves_exception():
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    db_error = UniqueViolationError("private DB detail")
    om.intent_queries.create_intent.side_effect = db_error

    with patch("butterfly_guy.execution.order_manager.log") as logger, \
         pytest.raises(UniqueViolationError) as caught:
        await om.execute_single_attempt(
            make_entry_candidate(5900, 5950, 6000, 2.50), limit_price=2.50
        )

    assert caught.value is db_error
    logger.error.assert_called_once_with("entry_blocked_active_intent", underlying="SPX")
    om.intent_queries.mark_unknown.assert_not_awaited()
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_attempt_ambiguous_submit_leaves_unsafe_intent_without_retry():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.place_order = AsyncMock(side_effect=RuntimeError("missing Location"))
    candidate = make_entry_candidate(5900, 5950, 6000, 2.50)

    with pytest.raises(AmbiguousOrderError, match="outcome is unknown"):
        await om.execute_single_attempt(candidate, limit_price=2.50)

    schwab.place_order.assert_awaited_once()
    om.intent_queries.mark_unknown.assert_awaited_once_with(42, "missing Location")


@pytest.mark.asyncio
async def test_single_attempt_4xx_submit_is_rejected_not_ambiguous():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.place_order = AsyncMock(side_effect=OrderRejectedError(400, "bad price"))

    with pytest.raises(TerminalOrderError, match="REJECTED"):
        await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.50), 2.50)

    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_not_called()
    om.intent_queries.update_broker_status.assert_awaited_once_with(
        42, "REJECTED", {"http_status": 400, "error": "bad price"}
    )
    om.intent_queries.mark_unknown.assert_not_called()


@pytest.mark.asyncio
async def test_exit_ladder_stops_after_4xx_submit_rejection():
    om, schwab = make_order_manager(
        make_settings(paper_trading=False, price_ladder_steps=2)
    )
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.place_order.side_effect = OrderRejectedError(400, "bad price")

    with patch.object(
        om, "_fetch_live_spread", new=AsyncMock(return_value=None)
    ), pytest.raises(TerminalOrderError, match="REJECTED"):
        await om.execute_exit(
            make_candidate(5900, 5950, 6000, 2.50), current_value=3.00, trade_id=7
        )

    schwab.place_order.assert_awaited_once()
    om.intent_queries.mark_unknown.assert_not_called()


async def _rejected_submit(om, side):
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    if side == "entry":
        return await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.50), 2.50)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=None)):
        return await om.execute_exit(candidate, current_value=3.00, trade_id=7)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["entry", "exit"])
async def test_recorded_rejection_stops_the_ladder_as_terminal(side):
    om, schwab = make_order_manager(make_settings(price_ladder_steps=2))
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.place_order = AsyncMock(side_effect=OrderRejectedError(400, "bad price"))

    with pytest.raises(TerminalOrderError, match="REJECTED"):
        await _rejected_submit(om, side)

    om.intent_queries.update_broker_status.assert_awaited_once_with(
        42, "REJECTED", {"http_status": 400, "error": "bad price"}
    )
    schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["entry", "exit"])
@pytest.mark.parametrize("db_error", [RuntimeError("db down"), ConnectionError("reset")])
async def test_unrecorded_rejection_halts_as_unsafe_intent_state(side, db_error):
    # Schwab refused it, but the intent still says SUBMITTING and holds its index.
    om, schwab = make_order_manager(make_settings(price_ladder_steps=2))
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    om.intent_queries.update_broker_status.side_effect = db_error
    om.intent_queries.mark_unknown.side_effect = RuntimeError("must not be called")
    rejection = OrderRejectedError(403, "forbidden for account 1234-5678")
    schwab.place_order = AsyncMock(side_effect=rejection)

    with pytest.raises(IntentPersistenceError) as caught:
        await _rejected_submit(om, side)

    error = caught.value
    assert not isinstance(error, (TerminalOrderError, AmbiguousOrderError))
    assert error.__cause__ is db_error and error.__cause__.__context__ is rejection
    assert "rejected at submit (HTTP 403)" in str(error) and "1234" not in str(error)
    om.intent_queries.create_intent.assert_awaited_once()
    schwab.place_order.assert_awaited_once()
    om.intent_queries.mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_attempt_raises_ambiguous_when_mark_unknown_also_fails():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    om.intent_queries.mark_broker_order_id.side_effect = RuntimeError("db down")
    om.intent_queries.mark_unknown.side_effect = RuntimeError("db still down")

    with pytest.raises(AmbiguousOrderError, match="outcome is unknown"):
        await om.execute_single_attempt(
            make_entry_candidate(5900, 5950, 6000, 2.50), limit_price=2.50
        )

    schwab.place_order.assert_awaited_once()
    om.intent_queries.mark_unknown.assert_awaited_once_with(42, "db down")


@pytest.mark.asyncio
async def test_exit_raises_ambiguous_when_mark_unknown_also_fails():
    om, schwab = make_order_manager(
        make_settings(paper_trading=False, price_ladder_steps=2)
    )
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    om.intent_queries.mark_broker_order_id.side_effect = RuntimeError("db down")
    om.intent_queries.mark_unknown.side_effect = RuntimeError("db still down")

    with patch.object(
        om, "_fetch_live_spread", new=AsyncMock(return_value=None)
    ), pytest.raises(AmbiguousOrderError, match="outcome is unknown"):
        await om.execute_exit(
            make_candidate(5900, 5950, 6000, 2.50),
            current_value=3.00,
            trade_id=7,
        )

    schwab.place_order.assert_awaited_once()


# A status read that keeps failing is ambiguous once the settle budget is spent.
ZERO_SETTLE_BUDGET = patch(
    "butterfly_guy.execution.order_manager.POST_CANCEL_SETTLE_SECONDS", 0.0
)


@pytest.mark.asyncio
async def test_post_cancel_raises_ambiguous_when_mark_unknown_also_fails():
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    om.intent_queries.mark_unknown.side_effect = RuntimeError("db down")
    schwab.get_order_status.side_effect = RuntimeError("status unavailable")

    with ZERO_SETTLE_BUDGET, pytest.raises(AmbiguousOrderError, match="post-cancel"):
        await om._check_post_cancel_fill("ORD1", 1, intent_id=42)


PENDING_CANCEL = {"status": "PENDING_CANCEL"}
NO_SLEEP = patch("butterfly_guy.execution.order_manager.asyncio.sleep", new=AsyncMock())


@pytest.mark.asyncio
async def test_post_cancel_waits_out_pending_cancel():
    # Live 2026-11-19: the read 0.3 s after the DELETE said PENDING_CANCEL; Schwab closed
    # the order as CANCELED, 0 filled, a second later. That is not a partial fill.
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(
        side_effect=[PENDING_CANCEL, PENDING_CANCEL, {"status": "CANCELED"}]
    )

    with NO_SLEEP:
        assert await om._check_post_cancel_fill("ORD1", 1, order_type="exit") is None

    assert schwab.get_order_status.await_count == 3


@pytest.mark.asyncio
async def test_post_cancel_waits_out_working_then_reports_the_fill():
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(side_effect=[{"status": "WORKING"}, filled_order()])

    with NO_SLEEP:
        result = await om._check_post_cancel_fill("ORD1", 1, order_type="exit")

    assert result["post_cancel"] is True
    assert result["fill_price"] == pytest.approx(0.41)


@pytest.mark.asyncio
async def test_post_cancel_that_never_settles_stops_the_bot():
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(return_value=PENDING_CANCEL)

    with NO_SLEEP, patch(
        "butterfly_guy.execution.order_manager.POST_CANCEL_SETTLE_SECONDS", 0.0
    ), pytest.raises(PartialFillError, match="still PENDING_CANCEL"):
        await om._check_post_cancel_fill("ORD1", 1, order_type="exit")


@pytest.mark.asyncio
async def test_post_cancel_partial_fill_stops_the_bot_without_waiting():
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(return_value={"status": "PARTIALLY_FILLED"})

    with NO_SLEEP, pytest.raises(PartialFillError, match="partially filled"):
        await om._check_post_cancel_fill("ORD1", 1, order_type="exit")

    schwab.get_order_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_exit_ladder_moves_on_after_a_pending_cancel_settles():
    settings = make_settings(price_ladder_steps=2, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=3.20, mark=3.40, ask=3.60)
    schwab.get_order_status = AsyncMock(
        side_effect=[PENDING_CANCEL, {"status": "CANCELED"}, filled_order()]
    )

    with NO_SLEEP, \
         patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)):
        result = await om.execute_exit(candidate, current_value=2.50, quantity=1)

    assert schwab.place_order.await_count == 2
    assert result["post_cancel"] is True


@pytest.mark.asyncio
async def test_single_attempt_refuses_live_entry_when_broker_holds_positions():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    schwab.get_account_snapshot.return_value = {
        "securitiesAccount": {
            "positions": [
                {
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "SPXW  260321P05950000",
                        "underlyingSymbol": "$SPX",
                    },
                    "longQuantity": 0,
                    "shortQuantity": 2,
                }
            ]
        }
    }

    with pytest.raises(AmbiguousOrderError, match="option position"):
        await om.execute_single_attempt(
            make_entry_candidate(5900, 5950, 6000, 2.50), limit_price=2.50
        )

    om.intent_queries.create_intent.assert_not_awaited()
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_attempt_blocks_live_entry_when_position_check_fails():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    schwab.get_account_snapshot.side_effect = RuntimeError("account unavailable")

    result = await om.execute_single_attempt(
        make_entry_candidate(5900, 5950, 6000, 2.50), limit_price=2.50
    )

    assert result is None
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_attempt_ignores_other_underlying_positions():
    settings = make_settings(paper_trading=False, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    schwab.get_account_snapshot.return_value = {
        "securitiesAccount": {
            "positions": [
                {
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "NDXP  260321P20000000",
                        "underlyingSymbol": "$NDX",
                    },
                    "longQuantity": 1,
                    "shortQuantity": 0,
                }
            ]
        }
    }
    schwab.get_order_status = AsyncMock(return_value=filled_entry_order())

    result = await om.execute_single_attempt(
        make_entry_candidate(5900, 5950, 6000, 2.50), limit_price=2.50
    )

    assert result is not None
    schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_wait_for_fill_counts_request_latency_against_timeout():
    om, schwab = make_order_manager(make_settings())
    clock = [0.0]

    async def slow_status(_order_id):
        clock[0] += 6.0
        return {"status": "WORKING"}

    async def fake_sleep(seconds):
        clock[0] += seconds

    schwab.get_order_status = AsyncMock(side_effect=slow_status)
    with patch(
        "butterfly_guy.execution.order_manager.monotonic", new=lambda: clock[0]
    ), patch("butterfly_guy.execution.order_manager.asyncio.sleep", new=fake_sleep):
        result = await om._wait_for_fill("ORD1", 10)

    assert result is False
    # 0s: poll (+6s) and sleep (+2s); 8s: poll (+6s) and sleep (+2s); 16s: deadline.
    assert schwab.get_order_status.await_count == 2


@pytest.mark.asyncio
async def test_post_cancel_status_failure_is_ambiguous():
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    schwab.get_order_status.side_effect = RuntimeError("status unavailable")

    with ZERO_SETTLE_BUDGET, pytest.raises(AmbiguousOrderError, match="post-cancel"):
        await om._check_post_cancel_fill("ORD1", 1, intent_id=42)

    om.intent_queries.mark_unknown.assert_awaited_once_with(42, "status unavailable")


@pytest.mark.asyncio
async def test_fetch_live_spread_returns_none_on_missing_strikes():
    settings = make_settings()
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)

    schwab.get_option_chain = AsyncMock(return_value={
        "putExpDateMap": {
            f"{exp}:0": {
                "5900.0": [{"bid": 0.9, "mark": 1.0, "ask": 1.1}],
                "5950.0": [{"bid": 1.4, "mark": 1.5, "ask": 1.6}],
            }
        }
    })

    result = await om._fetch_live_spread(candidate)

    assert result is None


@pytest.mark.asyncio
async def test_fetch_live_spread_returns_none_on_nonpositive_mark():
    settings = make_settings()
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)

    # mark = 1.0 + 1.0 - 2*2.0 = -2.0
    schwab.get_option_chain = AsyncMock(
        return_value=make_chain_data_with_spread(
            exp, 5900, 5950, 6000,
            0.9, 1.0, 1.1,
            1.9, 2.0, 2.1,
            0.9, 1.0, 1.1,
        )
    )

    result = await om._fetch_live_spread(candidate)

    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lower_bid,lower_mark,lower_ask",
    [(-0.1, 1.0, 1.1), (1.2, 1.1, 1.0)],
    ids=["negative", "crossed"],
)
async def test_fetch_live_spread_rejects_invalid_leg_quotes(
    lower_bid, lower_mark, lower_ask
):
    om, schwab = make_order_manager(make_settings())
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)
    schwab.get_option_chain = AsyncMock(
        return_value=make_chain_data_with_spread(
            exp, 5900, 5950, 6000,
            lower_bid, lower_mark, lower_ask,
            1.4, 1.5, 1.6,
            2.3, 2.4, 2.5,
        )
    )

    assert await om._fetch_live_spread(candidate) is None


# ---------------------------------------------------------------------------
# execute_exit live mark repricing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_exit_uses_live_bid_not_current_value():
    settings = make_settings(price_ladder_steps=4)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    live_bid = 3.20
    current_value = 2.50

    live_spread = LiveSpread(bid=live_bid, mark=3.40, ask=3.60)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=live_spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=broker_fill())):
        result = await om.execute_exit(candidate, current_value=current_value, quantity=1)

    assert result is not None
    limit_price_used = om.builder.build_butterfly_close.call_args[0][1]
    # Step 0: bid anchor + (max_steps-1)*step = 3.20 + 3*0.05 = 3.35
    assert limit_price_used == pytest.approx(live_bid + 3 * 0.05)


@pytest.mark.asyncio
async def test_exit_falls_back_to_current_value_when_fetch_fails():
    settings = make_settings(price_ladder_steps=4)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    current_value = 3.75

    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=None)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=broker_fill())):
        result = await om.execute_exit(candidate, current_value=current_value, quantity=1)

    assert result is not None
    limit_price_used = om.builder.build_butterfly_close.call_args[0][1]
    # fetch failed → mid_price = current_value; step 0 = current_value + (4-1)*0.05
    assert limit_price_used == pytest.approx(current_value + 3 * 0.05)


@pytest.mark.asyncio
async def test_exit_steps_down_from_live_bid():
    settings = make_settings(price_ladder_steps=4)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    live_bid = 3.20

    live_spread = LiveSpread(bid=live_bid, mark=3.40, ask=3.60)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=live_spread)), \
         patch.object(
             om, "_wait_for_fill", new=AsyncMock(side_effect=[False, broker_fill()])
         ):
        result = await om.execute_exit(candidate, current_value=2.50, quantity=1)

    assert result is not None
    calls = om.builder.build_butterfly_close.call_args_list
    assert len(calls) == 2
    # Step 0: bid anchor + (4-1)*0.05 = 3.35  (best price first)
    # Step 1: bid anchor + (4-2)*0.05 = 3.30  (step down)
    assert calls[0][0][1] == pytest.approx(live_bid + 3 * 0.05)
    assert calls[1][0][1] == pytest.approx(live_bid + 2 * 0.05)


@pytest.mark.parametrize(
    ("underlying", "expected"),
    [("SPX", [3.40, 3.35]), ("XSP", [3.36, 3.31])],
)
@pytest.mark.asyncio
async def test_exit_limits_round_up_to_the_underlyings_increment(underlying, expected):
    settings = make_settings(price_ladder_steps=4)
    om, _ = make_order_manager(settings, underlying=underlying)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    live_spread = LiveSpread(bid=3.21, mark=3.40, ask=3.60)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=live_spread)), \
         patch.object(
             om, "_wait_for_fill", new=AsyncMock(side_effect=[False, broker_fill()])
         ):
        await om.execute_exit(candidate, current_value=2.50, quantity=1)

    limits = [c[0][1] for c in om.builder.build_butterfly_close.call_args_list]
    assert limits == pytest.approx(expected)


async def _exit_limits_for_bids(bids: list[float]) -> list[float]:
    settings = make_settings(price_ladder_steps=4)
    om, _ = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spreads = [LiveSpread(bid=b, mark=b + 0.20, ask=b + 0.40) for b in bids]
    fills = [False] * (len(bids) - 1) + [broker_fill()]
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(side_effect=spreads)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(side_effect=fills)):
        await om.execute_exit(candidate, current_value=2.50, quantity=1)
    return [c[0][1] for c in om.builder.build_butterfly_close.call_args_list]


@pytest.mark.asyncio
async def test_exit_single_bad_bid_does_not_pin_later_steps():
    # A lone 1.00 tick used to anchor every later step near 1.00.
    limits = await _exit_limits_for_bids([3.20, 1.00, 3.20, 3.20])
    assert limits == pytest.approx([3.35, 2.20, 3.25, 3.20])


@pytest.mark.asyncio
async def test_exit_sustained_bid_decline_still_lowers_the_ladder():
    limits = await _exit_limits_for_bids([3.20, 2.90, 2.60, 2.30])
    assert limits == pytest.approx([3.35, 3.15, 2.95, 2.60])


@pytest.mark.asyncio
async def test_exit_detects_post_cancel_fill():
    settings = make_settings(price_ladder_steps=1, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=3.20, mark=3.40, ask=3.60)
    schwab.get_order_status = AsyncMock(return_value=filled_order())

    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)):
        result = await om.execute_exit(candidate, current_value=2.50, quantity=1)

    assert result is not None
    assert result["post_cancel"] is True
    assert result["fill_price"] == pytest.approx(0.41)
    assert result["ladder_steps"][-1]["filled"] is True
    schwab.cancel_order.assert_called_once_with("ORD1")


@pytest.mark.asyncio
async def test_exit_returns_none_on_timeout():
    settings = make_settings(order_timeout_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)

    result = await om.execute_exit(candidate, current_value=3.75, quantity=1)

    assert result is None


def make_chain_data_with_oi(
    expiration: dt.date,
    lower: float,
    center: float,
    upper: float,
    lower_oi: int,
    center_oi: int,
    upper_oi: int,
    direction: str = "PUT",
) -> dict:
    map_key = "callExpDateMap" if direction == "CALL" else "putExpDateMap"
    exp_key = f"{expiration}:0"
    return {
        map_key: {
            exp_key: {
                str(lower): [
                    {
                        "symbol": f"SPXW_{float(lower)}",
                        "bid": 1.0, "mark": 1.1, "ask": 1.2, "openInterest": lower_oi,
                    }
                ],
                str(center): [
                    {
                        "symbol": f"SPXW_{float(center)}",
                        "bid": 1.4, "mark": 1.5, "ask": 1.6, "openInterest": center_oi,
                    }
                ],
                str(upper): [
                    {
                        "symbol": f"SPXW_{float(upper)}",
                        "bid": 2.3, "mark": 2.4, "ask": 2.5, "openInterest": upper_oi,
                    }
                ],
            }
        }
    }


@pytest.mark.asyncio
async def test_paper_spread_oi_gate_returns_none_when_oi_insufficient():
    settings = make_settings(paper_trading=True, paper_min_oi_per_leg=50)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)

    # center has OI=10 < 50 → gate fires
    schwab.get_option_chain = AsyncMock(
        return_value=make_chain_data_with_oi(exp, 5900, 5950, 6000, 100, 10, 100)
    )

    result = await om._fetch_live_spread(candidate)

    assert result is None


@pytest.mark.asyncio
async def test_paper_spread_oi_gate_passes_when_all_oi_sufficient():
    settings = make_settings(paper_trading=True, paper_min_oi_per_leg=50)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)

    schwab.get_option_chain = AsyncMock(
        return_value=make_chain_data_with_oi(exp, 5900, 5950, 6000, 100, 200, 150)
    )

    result = await om._fetch_live_spread(candidate)

    assert result is not None


@pytest.mark.asyncio
async def test_paper_spread_oi_gate_disabled_when_zero():
    # paper_min_oi_per_leg=0 means disabled; even OI=0 should not block
    settings = make_settings(paper_trading=True, paper_min_oi_per_leg=0)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)

    schwab.get_option_chain = AsyncMock(
        return_value=make_chain_data_with_oi(exp, 5900, 5950, 6000, 0, 0, 0)
    )

    result = await om._fetch_live_spread(candidate)

    assert result is not None


@pytest.mark.asyncio
async def test_paper_spread_oi_gate_skipped_in_live_mode():
    # paper_trading=False → OI gate should not fire even if OI is low
    settings = make_settings(paper_trading=False, paper_min_oi_per_leg=50)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    exp = dt.date(2026, 3, 21)

    schwab.get_option_chain = AsyncMock(
        return_value=make_chain_data_with_oi(exp, 5900, 5950, 6000, 1, 1, 1)
    )

    result = await om._fetch_live_spread(candidate)

    assert result is not None


# ---------------------------------------------------------------------------
# execute_single_attempt (TradeService entry path)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("underlying", ["SPX", "NDX", "XSP"])
async def test_paper_single_attempt_fills_at_ask_plus_commission(underlying: str):
    settings = make_settings(
        paper_trading=True,
        paper_slippage_per_spread=0.05,
        paper_commission_per_contract=0.65,
    )
    om, _schwab = make_order_manager(settings, underlying=underlying)
    candidate = make_candidate(5900, 5950, 6000, 3.30)

    # 2026-12-02 live entry: limit 3.00 = natural ask, filled at 3.00 vs mid 2.82.
    spread = LiveSpread(bid=2.65, mark=2.82, ask=2.999999999999999)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)):
        result = await om.execute_single_attempt(candidate, limit_price=3.00)

    assert result is not None
    assert result["fill_price"] == pytest.approx(3.03)
    assert result["fill_price_before_fees"] == 3.00
    assert result["paper_fill_model"] == "ask_entry_v1"
    assert result["execution_diagnostics"] == {
        "observed_bid": 2.65,
        "observed_mark": 2.82,
        "observed_ask": 2.999999999999999,
        "marketable_entry_estimate": 3.08,
        "estimated_execution_drag": 0.05,
        "configured_slippage": 0.05,
        "configured_fill_buffer": 0.0,
    }


@pytest.mark.asyncio
async def test_paper_single_attempt_requires_observed_spread():
    settings = make_settings(paper_trading=True)
    om, _schwab = make_order_manager(settings, underlying="SPX")
    candidate = make_candidate(5900, 5950, 6000, 3.30)

    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=None)):
        result = await om.execute_single_attempt(candidate, limit_price=5.00)

    assert result is None


@pytest.mark.asyncio
async def test_paper_single_attempt_blocks_fill_above_submitted_limit():
    settings = make_settings(
        paper_trading=True,
        paper_commission_per_contract=0.65,
    )
    om, schwab = make_order_manager(settings, underlying="XSP")
    candidate = make_candidate(5900, 5950, 6000, 0.34)
    # Mid is inside the limit but the ask is not: a live limit would not be marketable.
    spread = LiveSpread(bid=0.20, mark=0.33, ask=0.45)

    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)):
        result = await om.execute_single_attempt(candidate, limit_price=0.40)

    assert result is None
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("ask", "expected_debit"), [(4.90, None), (4.00, 4.00)])
async def test_paper_single_attempt_uses_cap_before_fees(ask, expected_debit):
    settings = make_settings(
        paper_trading=True, paper_max_entry_debit=4.0, paper_commission_per_contract=1.22,
    )
    manager, schwab = make_order_manager(settings, underlying="SPX")
    candidate = make_candidate(6885, 6935, 6985, ask - 0.15)
    spread = LiveSpread(bid=ask - 0.30, mark=ask - 0.15, ask=ask)

    with patch.object(manager, "_fetch_live_spread", new=AsyncMock(return_value=spread)):
        fill = await manager.execute_single_attempt(candidate, limit_price=5.00)

    if expected_debit is None:
        assert fill is None
    else:
        assert fill["fill_price_before_fees"] == expected_debit
        assert fill["fill_price"] == pytest.approx(4.05)
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("underlying", ["SPX", "NDX", "XSP"])
async def test_paper_exit_uses_signal_mark_and_slippage_only_in_diagnostics(
    underlying: str,
):
    settings = make_settings(
        paper_trading=True,
        paper_slippage_per_spread=0.10,
        paper_commission_per_contract=0.65,
    )
    om, schwab = make_order_manager(settings, underlying=underlying)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=2.00, mark=3.20, ask=3.60)

    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)):
        result = await om.execute_exit(candidate, current_value=3.30, quantity=1)

    assert result is not None
    assert result["fill_price"] == pytest.approx(3.27)
    assert result["paper_fill_model"] == "ask_entry_v1"
    assert result["execution_diagnostics"]["marketable_exit_estimate"] == 1.87
    assert result["execution_diagnostics"]["estimated_execution_drag"] == 1.40
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_paper_exit_falls_back_to_fresh_signal_mark():
    settings = make_settings(
        paper_trading=True,
        paper_commission_per_contract=0.65,
    )
    om, _schwab = make_order_manager(settings, underlying="SPX")
    candidate = make_candidate(5900, 5950, 6000, 2.50)

    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=None)):
        result = await om.execute_exit(candidate, current_value=3.30, quantity=1)

    assert result is not None
    assert result["fill_price"] == pytest.approx(3.27)
    assert result["execution_diagnostics"]["observed_mark"] == 3.30
    assert result["execution_diagnostics"]["observed_bid"] is None


# ---------------------------------------------------------------------------
# execute_exit pricing rules (core/exit_pricing.py)
# ---------------------------------------------------------------------------

async def _exit_limits_for_rule(rule: str, spreads: list[LiveSpread]) -> list[float]:
    settings = make_settings(price_ladder_step=0.10, price_ladder_steps=4, exit_pricing=rule)
    om, _ = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    fills = [False] * (len(spreads) - 1) + [broker_fill()]
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(side_effect=spreads)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(side_effect=fills)):
        await om.execute_exit(candidate, current_value=2.50, quantity=1)
    return [c[0][1] for c in om.builder.build_butterfly_close.call_args_list]


_PATH = [  # 415-like wide spread, a bad tick, then a restart of the 4-step cycle
    LiveSpread(bid=1.00, mark=1.85, ask=2.70),
    LiveSpread(bid=0.80, mark=1.80, ask=2.80),
    LiveSpread(bid=0.10, mark=0.60, ask=1.10),
    LiveSpread(bid=1.30, mark=1.70, ask=2.10),
    LiveSpread(bid=1.20, mark=1.60, ask=2.00),
    LiveSpread(bid=1.25, mark=1.55, ask=1.85),
]


@pytest.mark.parametrize("rule", EXIT_PRICING_RULES)
@pytest.mark.asyncio
async def test_exit_submits_exactly_the_shared_rule_limits(rule):
    """Live/research parity: execute_exit prices every step with exit_limit."""
    limits = await _exit_limits_for_rule(rule, _PATH)
    bids, mids, expected = [], [], []
    for n, s in enumerate(_PATH):
        bids = (bids + [s.bid])[-3:]
        mids = (mids + [(s.bid + s.ask) / 2])[-3:]
        expected.append(exit_limit(
            rule, n, statistics.median(bids), statistics.median(mids),
            ladder_step=0.10, ladder_steps=4, underlying="SPX",
        ))
    assert limits == pytest.approx(expected)


@pytest.mark.asyncio
async def test_default_exit_pricing_is_the_original_bid_ladder_with_restart():
    assert ExecutionSettings().exit_pricing == "bid_ladder"
    limits = await _exit_limits_for_rule("bid_ladder", _PATH)
    # median bid + (3 - i mod 4) x 0.10, rounded up to $0.05
    assert limits == pytest.approx([1.30, 1.10, 0.90, 0.80, 1.50, 1.45])


@pytest.mark.asyncio
async def test_mid_walk_starts_at_mid_and_holds_at_the_bid():
    limits = await _exit_limits_for_rule("mid_walk", _PATH)
    assert limits[0] == pytest.approx(1.85)
    assert limits[3:] == pytest.approx([0.80, 1.20, 1.25])  # bid anchor, no restart


@pytest.mark.asyncio
async def test_mid_walk_falls_back_to_the_signal_mark_without_quotes():
    settings = make_settings(price_ladder_step=0.10, exit_pricing="mid_walk")
    om, _ = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=None)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=broker_fill())):
        await om.execute_exit(candidate, current_value=3.72, quantity=1)
    assert om.builder.build_butterfly_close.call_args[0][1] == pytest.approx(3.75)


def test_exit_pricing_setting_matches_the_rules_and_rejects_unknown_values():
    allowed = ExecutionSettings.model_fields["exit_pricing"].annotation.__args__
    assert tuple(allowed) == EXIT_PRICING_RULES
    with pytest.raises(ValidationError):
        ExecutionSettings(exit_pricing="mid")


@pytest.mark.asyncio
async def test_paper_exit_records_the_live_rule_estimate_without_changing_the_fill():
    settings = make_settings(
        paper_trading=True, price_ladder_step=0.10, paper_commission_per_contract=1.15,
        exit_pricing="mid_walk",
    )
    om, _ = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=1.00, mark=1.85, ask=2.70)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)):
        result = await om.execute_exit(candidate, current_value=1.65, quantity=1)

    diag = result["execution_diagnostics"]
    assert result["fill_price"] == pytest.approx(1.65 - 0.046, abs=0.005)
    assert diag["live_exit_rule"] == "mid_walk"
    assert diag["live_rule_first_limit"] == 1.85
    assert diag["live_rule_exit_estimate"] == round(
        static_quote_estimate("mid_walk", 1.00, 1.85, ladder_step=0.10, ladder_steps=4,
                              underlying="SPX") - 0.046, 2)


@pytest.mark.asyncio
async def test_paper_exit_live_rule_fields_are_empty_without_a_quote():
    settings = make_settings(paper_trading=True)
    om, _ = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    with patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=None)):
        result = await om.execute_exit(candidate, current_value=3.30, quantity=1)
    diag = result["execution_diagnostics"]
    assert diag["live_exit_rule"] == "bid_ladder"
    assert diag["live_rule_exit_estimate"] is None


# ---------------------------------------------------------------------------
# Post-cancel settle: 2026-11-19 halt audit (reports/execution_audits/
# spx-live-halt-audit-20261119). Payload shapes are Schwab's from live exit 100001.
# ---------------------------------------------------------------------------

def live_1119_canceled_exit() -> dict:
    """Schwab's final read of live exit 100001: CANCELED, 0 filled, plus an
    EXECUTION activity of executionType CANCELED at price 0 (not a fill).

    Redaction replaced its orderId with "REDACTED"; Schwab's real read named the order
    that was polled, which these tests call ORD1 (review 2026-12-15 Phase 1E: a response
    naming a different order is rejected).
    """
    order = json.loads(
        (Path(__file__).parent / "fixtures/live_20261119_exit_cancel_redacted.json").read_text()
    )
    assert order["orderId"] == "REDACTED"
    order["orderId"] = "ORD1"
    return order


def live_1119_status(status: str, **fields) -> dict:
    order = live_1119_canceled_exit()
    order.pop("orderActivityCollection")
    order.pop("closeTime")
    order.update(status=status, remainingQuantity=1.0, cancelable=True, **fields)
    return order


def fake_clock():
    """A monotonic clock that only advances when the code sleeps."""
    clock = [0.0]

    async def sleep(seconds):
        clock[0] += seconds

    return clock, patch(
        "butterfly_guy.execution.order_manager.monotonic", new=lambda: clock[0]
    ), patch("butterfly_guy.execution.order_manager.asyncio.sleep", new=sleep)


@pytest.mark.asyncio
async def test_post_cancel_1119_payloads_settle_as_unfilled():
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    schwab.get_order_status = AsyncMock(
        side_effect=[live_1119_status("PENDING_CANCEL"), live_1119_canceled_exit()]
    )

    with NO_SLEEP:
        assert await om._check_post_cancel_fill("ORD1", 1, "exit", intent_id=100001) is None

    final = om.intent_queries.update_broker_status.await_args_list[-1].args
    assert final[:2] == (100001, "CANCELED")


@pytest.mark.asyncio
async def test_post_cancel_pending_for_the_whole_budget_halts_before_a_late_cancel():
    om, schwab = make_order_manager(make_settings())
    reads = [live_1119_status("PENDING_CANCEL")] * 8 + [live_1119_status("WORKING")] * 8
    schwab.get_order_status = AsyncMock(side_effect=[*reads, live_1119_canceled_exit()])
    clock, mono, sleep = fake_clock()

    with mono, sleep, pytest.raises(PartialFillError, match="still WORKING 15s after cancel"):
        await om._check_post_cancel_fill("ORD1", 1, order_type="exit")

    assert clock[0] == pytest.approx(15.0)
    assert schwab.get_order_status.await_count == 16  # the CANCELED at 16 s is never read


@pytest.mark.asyncio
async def test_post_cancel_canceled_with_a_filled_quantity_is_a_partial_fill():
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(
        return_value={**live_1119_canceled_exit(), "filledQuantity": 1.0}
    )

    with NO_SLEEP, pytest.raises(PartialFillError, match="filled quantity"):
        await om._check_post_cancel_fill("ORD1", 1, order_type="exit")


@pytest.mark.asyncio
async def test_post_cancel_filled_child_under_a_canceled_parent_is_a_partial_fill():
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(return_value={
        "status": "CANCELED",
        "filledQuantity": 0.0,
        "childOrderStrategies": [{"status": "FILLED", "orderId": "C1"}],
    })

    with NO_SLEEP, pytest.raises(PartialFillError):
        await om._check_post_cancel_fill("ORD1", 1, order_type="exit")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["PENDING_REPLACE", "AWAITING_MANUAL_REVIEW", "NEW", "UNKNOWN", "SOMETHING_NEW"]
)
async def test_post_cancel_waits_on_any_non_final_status(status):
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(
        side_effect=[live_1119_status(status), live_1119_canceled_exit()]
    )

    with NO_SLEEP:
        assert await om._check_post_cancel_fill("ORD1", 1, order_type="exit") is None

    assert schwab.get_order_status.await_count == 2


@pytest.mark.asyncio
async def test_post_cancel_never_final_status_halts():
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(return_value=live_1119_status("PENDING_REPLACE"))
    _, mono, sleep = fake_clock()

    with mono, sleep, pytest.raises(PartialFillError, match="still PENDING_REPLACE"):
        await om._check_post_cancel_fill("ORD1", 1, order_type="exit")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["REJECTED", "EXPIRED"])
async def test_post_cancel_terminal_failure_stops_the_ladder(status):
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(return_value=live_1119_status(status))

    with NO_SLEEP, pytest.raises(TerminalOrderError):
        await om._check_post_cancel_fill("ORD1", 1, order_type="exit")


@pytest.mark.asyncio
@pytest.mark.parametrize("order_type", ["entry", "exit"])
async def test_post_cancel_replaced_hands_over_exits_and_stops_entries(order_type):
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(return_value=live_1119_status("REPLACED"))

    with NO_SLEEP:
        if order_type == "exit":
            with pytest.raises(OperatorExitTakeoverError, match="operator replaced"):
                await om._check_post_cancel_fill("ORD1", 1, order_type=order_type)
        else:
            with pytest.raises(EntryOrderReplacedError, match="operator replaced"):
                await om._check_post_cancel_fill("ORD1", 1, order_type=order_type)


@pytest.mark.asyncio
async def test_exit_post_cancel_replaced_stops_before_another_intent_or_order():
    om, schwab = make_order_manager(make_settings(price_ladder_steps=2))
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    candidate.lower_symbol = "SPXW  260321P05900000"
    candidate.center_symbol = "SPXW  260321P05950000"
    candidate.upper_symbol = "SPXW  260321P06000000"
    schwab.get_account_snapshot.return_value = {"securitiesAccount": {"positions": [
        {
            "instrument": {"assetType": "OPTION", "symbol": symbol},
            "longQuantity": max(quantity, 0), "shortQuantity": max(-quantity, 0),
        }
        for symbol, quantity in (
            (candidate.lower_symbol, 1), (candidate.center_symbol, -2),
            (candidate.upper_symbol, 1),
        )
    ]}}
    # No working replacement is listed: the REPLACED status itself must stop us.
    schwab.get_todays_orders.return_value = []
    payload = live_1119_status("REPLACED")
    schwab.get_order_status = AsyncMock(return_value=payload)

    with patch.object(om, "_wait_for_fill", new=AsyncMock(side_effect=[False, broker_fill()])), \
         pytest.raises(OperatorExitTakeoverError, match="operator replaced"):
        await om.execute_exit(candidate, current_value=3.00, trade_id=7)

    om.intent_queries.create_intent.assert_awaited_once()
    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_awaited_once_with("ORD1")
    om.intent_queries.update_broker_status.assert_any_await(42, "REPLACED", payload)
    om.intent_queries.mark_unknown.assert_not_awaited()


MALFORMED_STATUS_READS = {
    "empty": {},
    "null": {"status": None},
    "blank": {"status": ""},
    "whitespace": {"status": "  "},
    "parent-missing-child-final": {
        "childOrderStrategies": [{"orderId": "C1", "status": "CANCELED"}],
    },
    "parent-final-child-missing": {
        "status": "CANCELED", "childOrderStrategies": [{"orderId": "C1"}],
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", MALFORMED_STATUS_READS.values(), ids=MALFORMED_STATUS_READS)
async def test_post_cancel_read_without_a_status_is_never_settled(read):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    schwab.get_order_status = AsyncMock(return_value=read)
    clock, mono, sleep = fake_clock()

    with mono, sleep, pytest.raises(PartialFillError, match="15s after cancel; reconcile"):
        await om._check_post_cancel_fill("ORD1", 1, "exit", intent_id=42)

    assert clock[0] == pytest.approx(15.0)
    om.intent_queries.update_broker_status.assert_not_awaited()  # nothing authoritative
    om.intent_queries.mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("final", ["canceled", "filled"])
async def test_post_cancel_recovers_from_one_read_without_a_status(final):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    last = live_1119_canceled_exit() if final == "canceled" else filled_order()
    schwab.get_order_status = AsyncMock(side_effect=[{}, last])
    _, mono, sleep = fake_clock()

    with mono, sleep:
        result = await om._check_post_cancel_fill("ORD1", 1, "exit", intent_id=42)

    assert schwab.get_order_status.await_count == 2
    assert (result is None) == (final == "canceled")
    expected = {**last, "orderId": "ORD1"} if final == "filled" else last
    om.intent_queries.update_broker_status.assert_awaited_once_with(42, last["status"], expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_intents", [True, False], ids=["intents", "no-intent-store"])
async def test_exit_without_post_cancel_status_sends_no_second_order(with_intents):
    # Without an intent store no unique index stands in the way: the status rule must.
    om, schwab = make_order_manager(make_settings(price_ladder_steps=2))
    if with_intents:
        om.intent_queries = AsyncMock()
        om.intent_queries.create_intent.return_value = 42
    schwab.place_order = AsyncMock(side_effect=["ORD1", RuntimeError("a second order")])
    schwab.get_order_status = AsyncMock(return_value={})
    _, mono, sleep = fake_clock()

    with mono, sleep, patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)), \
         patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=None)), \
         pytest.raises(PartialFillError, match="missing its status 15s after cancel"):
        await om.execute_exit(make_candidate(5900, 5950, 6000, 2.50), 3.00, trade_id=7)

    schwab.place_order.assert_awaited_once()
    if with_intents:
        om.intent_queries.create_intent.assert_awaited_once()
        om.intent_queries.mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
async def test_entry_without_post_cancel_status_stops_instead_of_moving_on():
    om, schwab = make_order_manager(make_settings())
    schwab.get_order_status = AsyncMock(return_value={"status": None})
    _, mono, sleep = fake_clock()

    with mono, sleep, patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)), \
         pytest.raises(PartialFillError, match="missing its status"):
        await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.50), 2.50)

    schwab.place_order.assert_awaited_once()


def _working_replacement() -> dict:
    """The operator's order that replaced the bot's: a new id, still working."""
    return {**live_1119_status("WORKING"), "orderId": "OPERATOR-2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_listed", [False, True], ids=["none-listed", "working"])
async def test_entry_poll_replaced_stops_without_cancel_or_another_order(replacement_listed):
    # An operator edit of the resting entry: stop now, not at the fill timeout, and
    # leave both the REPLACED original and any replacement alone.
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=20))
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    # Listed only after the bot submitted: the pre-submit working-order check saw none.
    listed = [_working_replacement()] if replacement_listed else []
    schwab.get_todays_orders = AsyncMock(side_effect=[[], *[listed] * 5])
    payload = live_1119_status("REPLACED")
    reads = iter([live_1119_status("WORKING")])
    schwab.get_order_status = AsyncMock(side_effect=lambda _order_id: next(reads, payload))
    clock, mono, sleep = fake_clock()

    with mono, sleep, pytest.raises(EntryOrderReplacedError, match="operator replaced"):
        await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.50), 2.50)

    assert clock[0] == pytest.approx(2.0)  # one poll interval, not the 20 s fill wait
    om.intent_queries.create_intent.assert_awaited_once()
    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_not_called()
    assert om.intent_queries.update_broker_status.await_args_list[-1].args == (
        42, "REPLACED", payload
    )
    om.intent_queries.mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_listed", [False, True], ids=["none-listed", "working"])
async def test_entry_post_cancel_replaced_stops_before_another_order(replacement_listed):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    # Listed only after the bot submitted: the pre-submit working-order check saw none.
    listed = [_working_replacement()] if replacement_listed else []
    schwab.get_todays_orders = AsyncMock(side_effect=[[], *[listed] * 5])
    payload = live_1119_status("REPLACED")
    schwab.get_order_status = AsyncMock(return_value=payload)

    with NO_SLEEP, patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)), \
         pytest.raises(EntryOrderReplacedError, match="operator replaced"):
        await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.50), 2.50)

    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_awaited_once_with("ORD1")  # the bot's own, never the operator's
    assert om.intent_queries.update_broker_status.await_args_list[-1].args == (
        42, "REPLACED", payload
    )
    om.intent_queries.mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CANCELED", "REJECTED", "EXPIRED"])
async def test_entry_poll_final_statuses_keep_their_handling(status):
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=20))
    schwab.get_order_status = AsyncMock(return_value=live_1119_status(status))
    _, mono, sleep = fake_clock()

    with mono, sleep:
        if status == "CANCELED":
            assert await om._wait_for_fill("ORD1", 20) is False
        else:
            with pytest.raises(TerminalOrderError, match=status):
                await om._wait_for_fill("ORD1", 20)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "API call failed after 3 retries: HTTP 429 rate limited on get_order",
        "API call failed after 3 retries: Server error '502 Bad Gateway'",
        "API call failed after 3 retries: ReadTimeout",
        "API call failed after 3 retries: [Errno 104] Connection reset by peer",
        "API call failed with non-retryable HTTP 401: Unauthorized",
    ],
)
async def test_post_cancel_one_failed_status_read_does_not_halt(error):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    schwab.get_order_status = AsyncMock(
        side_effect=[RuntimeError(error), live_1119_canceled_exit()]
    )

    with NO_SLEEP:
        assert await om._check_post_cancel_fill("ORD1", 1, "exit", intent_id=7) is None

    om.intent_queries.mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_cancel_status_reads_failing_for_the_whole_budget_are_ambiguous():
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    schwab.get_order_status = AsyncMock(side_effect=RuntimeError("status unavailable"))
    _, mono, sleep = fake_clock()

    with mono, sleep, pytest.raises(AmbiguousOrderError, match="post-cancel"):
        await om._check_post_cancel_fill("ORD1", 1, "exit", intent_id=7)

    om.intent_queries.mark_unknown.assert_awaited_once_with(7, "status unavailable")


@pytest.mark.asyncio
async def test_exit_cancel_that_lost_the_race_books_the_fill_and_sends_no_more_steps():
    settings = make_settings(price_ladder_steps=4, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=3.20, mark=3.40, ask=3.60)
    schwab.get_order_status = AsyncMock(side_effect=[PENDING_CANCEL, filled_order()])

    with NO_SLEEP, \
         patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)):
        result = await om.execute_exit(candidate, current_value=2.50, quantity=1)

    assert result["post_cancel"] is True
    schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_exit_cancel_refused_because_the_order_filled_books_the_fill():
    # Schwab refuses to DELETE a filled order; that refusal is not an unknown outcome.
    settings = make_settings(price_ladder_steps=4, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=3.20, mark=3.40, ask=3.60)
    schwab.cancel_order = AsyncMock(side_effect=RuntimeError(
        "API call failed with non-retryable HTTP 400: order is not cancelable"
    ))
    schwab.get_order_status = AsyncMock(return_value=filled_order())

    with NO_SLEEP, \
         patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)):
        result = await om.execute_exit(candidate, current_value=2.50, quantity=1)

    assert result["post_cancel"] is True
    schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_exit_cancel_refused_with_the_order_still_working_halts_without_a_new_step():
    settings = make_settings(price_ladder_steps=4, retry_interval_seconds=0)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=3.20, mark=3.40, ask=3.60)
    schwab.cancel_order = AsyncMock(side_effect=RuntimeError("API call failed after 3 retries"))
    schwab.get_order_status = AsyncMock(return_value=live_1119_status("WORKING"))
    _, mono, sleep = fake_clock()

    with mono, sleep, \
         patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)), \
         pytest.raises(PartialFillError, match="still WORKING"):
        await om.execute_exit(candidate, current_value=2.50, quantity=1)

    schwab.place_order.assert_awaited_once()


def _broker_event_log(om, schwab, cancel_reads: list[list[dict]], final: dict):
    """Record place/cancel/status calls; each cancel settles through its own reads."""
    events: list[tuple[str, str]] = []
    orders = iter(f"ORD{n}" for n in range(1, 100))
    pending: dict[str, list[dict]] = {}
    reads = iter(cancel_reads)

    async def place(_spec):
        order_id = next(orders)
        events.append(("place", order_id))
        return order_id

    async def cancel(order_id):
        events.append(("cancel", order_id))
        pending[order_id] = list(next(reads))

    async def status(order_id):
        queue = pending.get(order_id)
        read = queue.pop(0) if queue else final
        events.append(("status:" + read["status"], order_id))
        return read

    schwab.place_order = AsyncMock(side_effect=place)
    schwab.cancel_order = AsyncMock(side_effect=cancel)
    schwab.get_order_status = AsyncMock(side_effect=status)
    return events


def _assert_one_order_at_a_time(events):
    """Every new order follows a final read of the one before it: no double exit."""
    live: str | None = None
    for event, order_id in events:
        if event == "place":
            assert live is None, f"{order_id} placed while {live} was not final: {events}"
            live = order_id
        elif event in {"status:CANCELED", "status:FILLED"} and order_id == live:
            live = None


@pytest.mark.asyncio
async def test_mid_walk_full_exit_with_pending_cancel_on_every_cancel():
    # Day-2 config: mid_walk, 4 steps, 0.10, 20 s. Every cancel reads PENDING_CANCEL
    # twice before CANCELED; the fifth order (held at the bid) fills.
    settings = make_settings(
        exit_pricing="mid_walk", price_ladder_steps=4, price_ladder_step=0.10,
        retry_interval_seconds=20,
    )
    om, schwab = make_order_manager(settings)
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent = AsyncMock(side_effect=range(1, 100))
    candidate = make_candidate(5900, 5950, 6000, 3.75)
    spread = LiveSpread(bid=1.85, mark=1.97, ask=2.10)  # live 100001's quote at signal
    cancel_reads = [[PENDING_CANCEL, PENDING_CANCEL, {"status": "CANCELED"}]] * 4
    events = _broker_event_log(om, schwab, cancel_reads, final={"status": "CANCELED"})
    fills = [False, False, False, False, broker_fill()]

    with NO_SLEEP, \
         patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(side_effect=fills)):
        result = await om.execute_exit(candidate, current_value=1.97, quantity=1)

    assert result is not None and result["ladder_steps"][-1]["filled"] is True
    limits = [c[0][1] for c in om.builder.build_butterfly_close.call_args_list]
    assert limits == pytest.approx([2.00, 1.95, 1.90, 1.85, 1.85])  # mid -> bid, hold
    assert [e for e, _ in events].count("cancel") == 4
    _assert_one_order_at_a_time(events)
    statuses = [c.args[1] for c in om.intent_queries.update_broker_status.await_args_list]
    assert statuses.count("CANCELED") == 4 and "PENDING_CANCEL" in statuses


@pytest.mark.asyncio
async def test_bid_ladder_never_overlaps_orders_across_a_restart_cycle():
    settings = make_settings(price_ladder_steps=4, price_ladder_step=0.10)
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 3.75)
    spread = LiveSpread(bid=1.85, mark=1.97, ask=2.10)
    cancel_reads = [[PENDING_CANCEL, {"status": "WORKING"}, {"status": "CANCELED"}]] * 6
    events = _broker_event_log(om, schwab, cancel_reads, final={"status": "CANCELED"})
    fills = [False] * 6 + [broker_fill()]

    with NO_SLEEP, \
         patch.object(om, "_fetch_live_spread", new=AsyncMock(return_value=spread)), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(side_effect=fills)):
        await om.execute_exit(candidate, current_value=1.97, quantity=1)

    limits = [c[0][1] for c in om.builder.build_butterfly_close.call_args_list]
    assert limits == pytest.approx([2.15, 2.05, 1.95, 1.85, 2.15, 2.05, 1.95])
    _assert_one_order_at_a_time(events)


@pytest.mark.asyncio
async def test_live_test_exit_refetches_a_stale_quote_instead_of_halting():
    # One stale leg (> live_test_quote_max_age_seconds) or a 429 burst returns None.
    settings = make_settings(price_ladder_steps=1, live_test_date=dt.date(2026, 11, 20))
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    spread = LiveSpread(bid=1.85, mark=1.97, ask=2.10)
    # Stub the loader so the real fetch records the recovered leg clocks for submission.
    observation = {"legs": [
        {"quote_time_ms": dt.datetime.now(dt.timezone.utc).timestamp() * 1000}
        for _ in range(3)
    ]}
    fetch = AsyncMock(side_effect=[(None, None)] * 3 + [(spread, observation)])
    _, mono, sleep = fake_clock()

    with mono, sleep, patch.object(om, "_load_spread_observation", new=fetch), \
         patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=broker_fill())):
        result = await om.execute_exit(candidate, current_value=1.97, quantity=1)

    assert result is not None
    schwab.place_order.assert_awaited_once()
    assert om.builder.build_butterfly_close.call_args[0][1] == pytest.approx(1.85)


@pytest.mark.asyncio
async def test_live_test_exit_halts_without_an_order_when_quotes_stay_stale():
    settings = make_settings(live_test_date=dt.date(2026, 11, 20))
    om, schwab = make_order_manager(settings)
    candidate = make_candidate(5900, 5950, 6000, 2.50)
    fetch = AsyncMock(return_value=None)
    clock, mono, sleep = fake_clock()

    with mono, sleep, patch.object(om, "_fetch_live_spread", new=fetch), \
         pytest.raises(BrokerFillError, match="fresh leg quotes"):
        await om.execute_exit(candidate, current_value=1.97, quantity=1)

    assert clock[0] == pytest.approx(20.0)
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True], ids=["created", "blocked"])
async def test_entry_intent_created_event_proves_insert_succeeded_before_submit(conflict):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    if conflict:
        om.intent_queries.create_intent.side_effect = UniqueViolationError("active intent")
    with patch("butterfly_guy.execution.order_manager.log") as logger:
        async def place(_):
            logger.info.assert_any_call("entry_intent_created", underlying="SPX")
            return "ORD1"
        schwab.place_order.side_effect = place
        with patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=broker_fill())):
            if conflict:
                with pytest.raises(UniqueViolationError):
                    await om.execute_single_attempt(
                        make_entry_candidate(5900, 5950, 6000, 2.5), 2.5
                    )
            else:
                assert await om.execute_single_attempt(
                    make_entry_candidate(5900, 5950, 6000, 2.5), 2.5
                ) is not None
        if conflict:
            assert not any(c.args[0] == "entry_intent_created" for c in logger.info.call_args_list)
            schwab.place_order.assert_not_awaited()
        else:
            schwab.place_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [
    {}, {"status": None}, {"status": ""}, {"status": " \t"},
    {"status": "WORKING", "childOrderStrategies": [{}]},
    {**filled_order(), "childOrderStrategies": [{}]},
], ids=["absent", "null", "empty", "whitespace", "missing-child", "filled-missing-child"])
async def test_fill_poll_missing_status_preserves_last_real_intent_status(read):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    persisted = {
        "status": "WORKING", "last_broker_status": "WORKING", "payload": {"status": "WORKING"},
    }

    async def update(_id, status, payload):
        persisted.update(status=status, last_broker_status=status, payload=payload)
    om.intent_queries.update_broker_status.side_effect = update
    schwab.get_order_status = AsyncMock(return_value=read)
    clock, mono, sleep = fake_clock()
    with mono, sleep:
        assert await om._wait_for_fill("ORD1", 6, intent_id=42) is False

    assert persisted == {
        "status": "WORKING", "last_broker_status": "WORKING", "payload": {"status": "WORKING"},
    }
    om.intent_queries.update_broker_status.assert_not_awaited()
    assert clock[0] == 6
    assert schwab.get_order_status.await_count == 3
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("final", ["FILLED", "CANCELED"])
async def test_fill_poll_recovers_from_missing_status_without_recording_it(final):
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    payload = filled_order() if final == "FILLED" else {"status": "CANCELED"}
    schwab.get_order_status = AsyncMock(side_effect=[{}, payload])
    clock, mono, sleep = fake_clock()
    with mono, sleep:
        result = await om._wait_for_fill("ORD1", 6, intent_id=42)
    assert bool(result) == (final == "FILLED")
    assert clock[0] == 2
    expected = {**payload, "orderId": "ORD1"} if final == "FILLED" else payload
    om.intent_queries.update_broker_status.assert_awaited_once_with(42, final, expected)
    schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["entry", "exit"])
async def test_missing_fill_poll_status_times_out_then_post_cancel_halts_without_resubmit(side):
    om, schwab = make_order_manager(make_settings(retry_interval_seconds=4))
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    schwab.get_order_status = AsyncMock(return_value={})
    candidate = make_candidate(5900, 5950, 6000, 2.5)
    clock, mono, sleep = fake_clock()
    with mono, sleep, pytest.raises(PartialFillError, match="missing its status 15s after cancel"):
        if side == "entry":
            await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.5), 2.5)
        else:
            await om.execute_exit(candidate, 2.5, trade_id=7)
    assert clock[0] == 19  # original 4s fill budget, then the existing 15s cancel budget
    om.intent_queries.update_broker_status.assert_awaited_once_with(42, "CANCEL_REQUESTED")
    om.intent_queries.mark_unknown.assert_not_awaited()
    om.intent_queries.create_intent.assert_awaited_once()
    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_awaited_once_with("ORD1")


@pytest.mark.asyncio
async def test_entry_post_cancel_read_budget_exhaustion_preserves_original_unknown_detail():
    om, schwab = make_order_manager(make_settings())
    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.return_value = 42
    original = ConnectionError("original status read failure")
    schwab.get_order_status = AsyncMock(side_effect=original)
    _, mono, sleep = fake_clock()
    with mono, sleep, patch.object(om, "_wait_for_fill", new=AsyncMock(return_value=False)), \
         pytest.raises(AmbiguousOrderError) as caught:
        await om.execute_single_attempt(make_entry_candidate(5900, 5950, 6000, 2.5), 2.5)

    om.intent_queries.mark_unknown.assert_awaited_once_with(42, "original status read failure")
    assert str(caught.value) == "post-cancel broker state is unknown"
    assert caught.value.__cause__ is original
    schwab.place_order.assert_awaited_once()
    schwab.cancel_order.assert_awaited_once_with("ORD1")


@pytest.mark.asyncio
async def test_single_attempt_waits_the_callers_walk_interval():
    settings = make_settings(paper_trading=False, retry_interval_seconds=20)
    om, schwab = make_order_manager(settings)
    schwab.get_order_status = AsyncMock(return_value=filled_entry_order())
    om._wait_for_fill = AsyncMock(wraps=om._wait_for_fill)

    await om.execute_single_attempt(
        make_entry_candidate(5900, 5950, 6000, 2.50), limit_price=2.50, wait_seconds=15,
    )

    assert om._wait_for_fill.await_args.args[1] == 15
