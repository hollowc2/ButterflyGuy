"""Regression tests for Finding 10: third-Friday contract identity and held-quote validation."""

from __future__ import annotations

import datetime as dt
import math
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.core.config import AppConfig, ExecutionSettings
from butterfly_guy.core.time_utils import now_utc
from butterfly_guy.data.chain_utils import (
    iter_chain_options,
    select_pm_settled_rows,
    select_strike_contract,
)
from butterfly_guy.data.schemas import ButterflyCandidate, OptionQuote
from butterfly_guy.execution.order_manager import OrderManager
from butterfly_guy.services.position_service import PositionService
from butterfly_guy.services.trade_service import _reprice_locked_fly

THIRD_FRIDAY = dt.date(2026, 12, 18)


def _fresh_ts_ms() -> int:
    return int(now_utc().timestamp() * 1000)


def _opt(
    symbol: str,
    *,
    bid: object = 1.0,
    ask: object = 1.2,
    mark: object = 1.1,
    settlement_type: str | None = "P",
    quote_time_ms: int | None = None,
) -> dict:
    data: dict[str, object] = {"symbol": symbol}
    if bid is not None or bid == 0:
        data["bid"] = bid
    if ask is not None or ask == 0:
        data["ask"] = ask
    if mark is not None or mark == 0:
        data["mark"] = mark
    if settlement_type is not None:
        data["settlementType"] = settlement_type
    data["quoteTimeInLong"] = _fresh_ts_ms() if quote_time_ms is None else quote_time_ms
    return data


def _held_spx_candidate(direction: str = "CALL") -> ButterflyCandidate:
    code = "C" if direction == "CALL" else "P"
    return ButterflyCandidate(
        direction=direction,
        wing_width=30,
        lower_strike=7150.0,
        center_strike=7180.0,
        upper_strike=7210.0,
        cost=2.50,
        max_profit=27.50,
        reward_risk=11.0,
        lower_be=7152.50,
        upper_be=7207.50,
        distance_from_spot=30.0,
        spot_price=7150.0,
        lower_symbol=f"SPXW  261218{code}07150000",
        center_symbol=f"SPXW  261218{code}07180000",
        upper_symbol=f"SPXW  261218{code}07210000",
    )


def _spx_chain(
    strike_map: dict[str, list[dict]],
    *,
    exp_key: str = "2026-12-18:0",
    direction: str = "CALL",
) -> dict:
    map_key = "callExpDateMap" if direction == "CALL" else "putExpDateMap"
    return {map_key: {exp_key: strike_map}}


def _live_position_service() -> PositionService:
    config = AppConfig()
    config.execution.paper_trading = False
    return PositionService(
        config=config,
        schwab=MagicMock(),
        order_manager=MagicMock(),
        risk_engine=MagicMock(),
        trade_queries=MagicMock(),
        decision_queries=MagicMock(),
        chain_queries=MagicMock(),
        monitoring_leg_queries=None,
        tent_queries=MagicMock(),
    )


def _live_order_manager(chain_data: dict) -> OrderManager:
    settings = ExecutionSettings(
        paper_trading=False,
        allow_live_trading=True,
        live_test_date=THIRD_FRIDAY,
        live_test_quote_max_age_seconds=10.0,
    )
    schwab = MagicMock()
    schwab.get_option_chain = AsyncMock(return_value=chain_data)
    return OrderManager(
        settings=settings,
        schwab=schwab,
        builder=MagicMock(),
        underlying="SPX",
    )


# --- 1. Third-Friday AM/PM settlement & exact expiration validation ---


def test_singleton_am_settled_spx_contract_is_rejected() -> None:
    am_only = [_opt("SPX   261218C07180000", settlement_type="A")]
    assert select_strike_contract(am_only) is None


def test_singleton_am_settled_spx_without_settlement_field_is_rejected() -> None:
    am_only = [_opt("SPX   261218C07180000", settlement_type=None)]
    assert select_strike_contract(am_only) is None


def test_singleton_am_settled_ndx_contract_is_rejected() -> None:
    am_only = [_opt("NDX   261218C25000000", settlement_type="A")]
    assert select_strike_contract(am_only) is None


def test_contradictory_spxw_with_am_settlement_flag_is_rejected() -> None:
    contradictory = [_opt("SPXW  261218C07180000", settlement_type="A")]
    assert select_strike_contract(contradictory) is None


def test_contradictory_spx_root_with_pm_settlement_flag_is_rejected() -> None:
    contradictory = [_opt("SPX   261218C07180000", settlement_type="P")]
    assert select_strike_contract(contradictory) is None


def test_mixed_third_friday_spx_and_spxw_selects_only_spxw() -> None:
    chain = _spx_chain(
        {
            "7180.0": [
                _opt("SPX   261218C07180000", bid=9.0, ask=9.2, mark=9.1, settlement_type="A"),
                _opt("SPXW  261218C07180000", bid=2.0, ask=2.2, mark=2.1, settlement_type="P"),
            ]
        }
    )
    items = list(iter_chain_options(chain, THIRD_FRIDAY, direction="CALL"))
    assert len(items) == 1
    assert items[0][2]["symbol"] == "SPXW  261218C07180000"


def test_snapshot_rows_reject_singleton_am_settled_contract() -> None:
    rows = [
        {
            "snapshot_time": "t1",
            "strike": 7180.0,
            "option_type": "CALL",
            "symbol": "SPX   261218C07180000",
        },
        {
            "snapshot_time": "t1",
            "strike": 7210.0,
            "option_type": "CALL",
            "symbol": "SPXW  261218C07210000",
        },
    ]
    assert [r["symbol"] for r in select_pm_settled_rows(rows)] == ["SPXW  261218C07210000"]


def test_iter_chain_options_rejects_occ_expiration_and_type_mismatch() -> None:
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261224C07150000")],  # wrong OCC date
            "7180.0": [_opt("SPXW  261218P07180000")],  # PUT inside callExpDateMap
            "7210.0": [_opt("SPXW  261218C07210000")],  # valid
        }
    )
    items = list(iter_chain_options(chain, THIRD_FRIDAY, direction="CALL"))
    assert [(strike, opt["symbol"]) for strike, _, opt in items] == [
        (7210.0, "SPXW  261218C07210000")
    ]


# --- 2. Position valuation held-symbol and quote-integrity validation ---


def test_position_extract_quotes_rejects_same_strike_symbol_substitution() -> None:
    service = _live_position_service()
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            # Substituted different symbol at held center strike (different expiry/series)
            "7180.0": [_opt("SPXW  261224C07180000", bid=5.0, ask=5.2, mark=5.1)],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    quotes = service._extract_quotes(chain, THIRD_FRIDAY, candidate)
    assert 7180.0 not in quotes
    assert set(quotes.keys()) == {7150.0, 7210.0}


def test_position_extract_quotes_rejects_am_settled_substitution_at_held_strike() -> None:
    service = _live_position_service()
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            "7180.0": [
                _opt("SPX   261218C07180000", bid=5.0, ask=5.2, mark=5.1, settlement_type="A")
            ],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    quotes = service._extract_quotes(chain, THIRD_FRIDAY, candidate)
    assert 7180.0 not in quotes


def test_position_extract_quotes_handles_mixed_spx_spxw_and_picks_held_symbol() -> None:
    service = _live_position_service()
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [
                _opt("SPX   261218C07150000", bid=99.0, ask=99.5, mark=99.25, settlement_type="A"),
                _opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1, settlement_type="P"),
            ],
            "7180.0": [_opt("SPXW  261218C07180000", bid=5.0, ask=5.2, mark=5.1)],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    quotes = service._extract_quotes(chain, THIRD_FRIDAY, candidate)
    assert set(quotes.keys()) == {7150.0, 7180.0, 7210.0}
    assert quotes[7150.0].symbol == "SPXW  261218C07150000"
    assert quotes[7150.0].mark == 10.1


@pytest.mark.parametrize(
    "bad_leg",
    [
        {"symbol": "SPXW  261218C07180000", "bid": 5.0, "ask": 5.2},  # missing mark
        {"symbol": "SPXW  261218C07180000", "ask": 5.2, "mark": 5.1},  # missing bid
        {"symbol": "SPXW  261218C07180000", "bid": 5.0, "mark": 5.1},  # missing ask
        {"symbol": "SPXW  261218C07180000", "bid": None, "ask": 5.2, "mark": 5.1},  # None bid
        {"symbol": "SPXW  261218C07180000", "bid": 5.5, "ask": 5.2, "mark": 5.3},  # crossed
        {"symbol": "SPXW  261218C07180000", "bid": -0.1, "ask": 5.2, "mark": 5.1},  # negative
        {"symbol": "SPXW  261218C07180000", "bid": math.nan, "ask": 5.2, "mark": 5.1},  # NaN
    ],
)
def test_position_extract_quotes_rejects_missing_or_malformed_quotes(bad_leg: dict) -> None:
    service = _live_position_service()
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            "7180.0": [bad_leg],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    quotes = service._extract_quotes(chain, THIRD_FRIDAY, candidate)
    assert 7180.0 not in quotes


def test_live_position_extract_quotes_rejects_empty_held_symbol() -> None:
    service = _live_position_service()
    candidate = _held_spx_candidate("CALL")
    candidate.center_symbol = ""
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            "7180.0": [_opt("SPXW  261218C07180000", bid=5.0, ask=5.2, mark=5.1)],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    quotes = service._extract_quotes(chain, THIRD_FRIDAY, candidate)
    assert 7180.0 not in quotes


# --- 3. Exit preparation held-symbol & quote validation in OrderManager ---


@pytest.mark.asyncio
async def test_live_exit_spread_rejects_same_strike_symbol_substitution(monkeypatch) -> None:
    monkeypatch.setattr(
        "butterfly_guy.execution.order_manager.get_0dte_expiration", lambda: THIRD_FRIDAY
    )
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            # Different PM-settled symbol at the same strike
            "7180.0": [_opt("SPXW  261218C07180999", bid=4.0, ask=4.2, mark=4.1)],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    om = _live_order_manager(chain)
    # Exit preparation calls _fetch_live_spread(candidate) without explicit match_symbols
    spread = await om._fetch_live_spread(candidate)
    assert spread is None


@pytest.mark.asyncio
async def test_live_exit_spread_rejects_missing_quote_fields(monkeypatch) -> None:
    monkeypatch.setattr(
        "butterfly_guy.execution.order_manager.get_0dte_expiration", lambda: THIRD_FRIDAY
    )
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            # Omitted bid field must NOT default to 0
            "7180.0": [
                {
                    "symbol": "SPXW  261218C07180000",
                    "ask": 4.2,
                    "mark": 4.1,
                    "quoteTimeInLong": _fresh_ts_ms(),
                }
            ],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    om = _live_order_manager(chain)
    spread = await om._fetch_live_spread(candidate)
    assert spread is None


@pytest.mark.asyncio
async def test_live_exit_spread_accepts_exact_held_spxw_in_mixed_third_friday_chain(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "butterfly_guy.execution.order_manager.get_0dte_expiration", lambda: THIRD_FRIDAY
    )
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [
                _opt("SPX   261218C07150000", bid=50.0, ask=51.0, mark=50.5, settlement_type="A"),
                _opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1, settlement_type="P"),
            ],
            "7180.0": [_opt("SPXW  261218C07180000", bid=4.0, ask=4.2, mark=4.1)],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    om = _live_order_manager(chain)
    spread = await om._fetch_live_spread(candidate)
    assert spread is not None
    assert spread.mark == pytest.approx(10.1 + 2.1 - 2 * 4.1)


@pytest.mark.asyncio
async def test_live_exit_spread_rejects_stale_quote(monkeypatch) -> None:
    monkeypatch.setattr(
        "butterfly_guy.execution.order_manager.get_0dte_expiration", lambda: THIRD_FRIDAY
    )
    candidate = _held_spx_candidate("CALL")
    stale_ms = int((now_utc() - dt.timedelta(seconds=30)).timestamp() * 1000)
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            "7180.0": [
                _opt("SPXW  261218C07180000", bid=4.0, ask=4.2, mark=4.1, quote_time_ms=stale_ms)
            ],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    om = _live_order_manager(chain)
    spread = await om._fetch_live_spread(candidate)
    assert spread is None


def test_reprice_locked_fly_rejects_symbol_substitution_by_default_when_symbols_present() -> None:
    locked = _held_spx_candidate("CALL")
    quotes = [
        OptionQuote(
            symbol="SPXW  261218C07150000",
            underlying="SPX",
            expiration=THIRD_FRIDAY,
            strike=7150.0,
            option_type="CALL",
            bid=10.0,
            ask=10.2,
            mark=10.1,
        ),
        OptionQuote(
            symbol="SPX   261218C07180000",
            underlying="SPX",
            expiration=THIRD_FRIDAY,
            strike=7180.0,
            option_type="CALL",
            bid=4.0,
            ask=4.2,
            mark=4.1,
        ),
        OptionQuote(
            symbol="SPXW  261218C07210000",
            underlying="SPX",
            expiration=THIRD_FRIDAY,
            strike=7210.0,
            option_type="CALL",
            bid=2.0,
            ask=2.2,
            mark=2.1,
        ),
    ]
    assert _reprice_locked_fly(locked, quotes, 7150.0) is None


@pytest.mark.asyncio
async def test_monitor_loop_rejects_substituted_contract_without_updating_state_machine(
    monkeypatch,
) -> None:
    import asyncio

    from butterfly_guy.data.schemas import TradeRecord

    service = _live_position_service()
    candidate = _held_spx_candidate("CALL")
    trade = TradeRecord(
        trade_id=100010,
        trade_date=THIRD_FRIDAY,
        direction="CALL",
        wing_width=30,
        lower_strike=7150.0,
        center_strike=7180.0,
        upper_strike=7210.0,
        entry_price=2.50,
        entry_time=now_utc(),
        lower_symbol=candidate.lower_symbol,
        center_symbol=candidate.center_symbol,
        upper_symbol=candidate.upper_symbol,
    )
    bad_chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            # AM-settled substitution with huge bogus price that would distort peak/drawdown
            "7180.0": [
                _opt("SPX   261218C07180000", bid=0.05, ask=0.10, mark=0.075, settlement_type="A")
            ],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    good_chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            "7180.0": [_opt("SPXW  261218C07180000", bid=4.8, ask=5.0, mark=4.9)],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    service.market_data = MagicMock()
    service.market_data.get_option_chain = AsyncMock(
        side_effect=[bad_chain, good_chain, asyncio.CancelledError]
    )
    service.state_machine = MagicMock()
    service.state_machine.evaluate.return_value = MagicMock(should_exit=False)
    service._manual_close_fill = AsyncMock(return_value=(None, None, False))
    service.trade_queries.update_peak = AsyncMock()
    service.tent_queries.insert_tent = AsyncMock()

    monkeypatch.setattr("butterfly_guy.services.position_service.is_market_open", lambda: True)
    monkeypatch.setattr(
        "butterfly_guy.services.position_service.session_date", lambda: THIRD_FRIDAY
    )
    monkeypatch.setattr(
        "butterfly_guy.services.position_service.get_0dte_expiration", lambda: THIRD_FRIDAY
    )
    monkeypatch.setattr("butterfly_guy.services.position_service.asyncio.sleep", AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await service.monitor_loop(trade, candidate)

    # First poll (substituted AM contract) rejected; only second valid SPXW poll evaluated.
    service.state_machine.evaluate.assert_called_once()
    pos_state = service.state_machine.evaluate.call_args.args[0]
    assert pos_state.current_value == pytest.approx(10.1 + 2.1 - 2 * 4.9)


def test_duplicate_held_symbol_at_same_strike_is_rejected() -> None:
    service = _live_position_service()
    candidate = _held_spx_candidate("CALL")
    chain = _spx_chain(
        {
            "7150.0": [_opt("SPXW  261218C07150000", bid=10.0, ask=10.2, mark=10.1)],
            "7180.0": [
                _opt("SPXW  261218C07180000", bid=4.8, ask=5.0, mark=4.9),
                _opt("SPXW  261218C07180000", bid=5.8, ask=6.0, mark=5.9),
            ],
            "7210.0": [_opt("SPXW  261218C07210000", bid=2.0, ask=2.2, mark=2.1)],
        }
    )
    quotes = service._extract_quotes(chain, THIRD_FRIDAY, candidate)
    assert 7180.0 not in quotes


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"quoteTimeInLong": 1}, {"quoteTimeInLong": None}, {"quoteTimeInLong": 9e15},
    {"symbol": "XSP   261218C07180000"}, {"symbol": "SPXW  261218C07185000"},
    {"symbol": "SPXW  261218C0718000X"}, {"settlementType": "unknown"},
    {"strikePrice": 7185}, {"putCall": "PUT"}, {"expirationDate": "2026-12-21"},
])
async def test_dated_spx_rejects_bad_leg_at_each_boundary(monkeypatch, change):
    from butterfly_guy.services.trade_service import TradeService

    monkeypatch.setattr(
        "butterfly_guy.execution.order_manager.get_0dte_expiration", lambda: THIRD_FRIDAY
    )
    service = _live_position_service()
    service.config.execution.live_test_date = THIRD_FRIDAY
    candidate = _held_spx_candidate()
    center = _opt(candidate.center_symbol, bid=4.0, ask=4.2, mark=4.1)
    center.update(change)
    candidate.center_symbol = center["symbol"]  # even when the stored symbol agrees
    chain = _spx_chain({
        "7150": [_opt(candidate.lower_symbol, bid=10.0, ask=10.2, mark=10.1)],
        "7180": [center], "7210": [_opt(candidate.upper_symbol)],
    })
    entry = TradeService.__new__(TradeService)
    entry.config = service.config
    assert [q.strike for q in entry._parse_chain_to_quotes(chain, THIRD_FRIDAY)] == [7150, 7210]
    assert set(service._extract_quotes(chain, THIRD_FRIDAY, candidate)) == {7150, 7210}
    assert await _live_order_manager(chain)._fetch_live_spread(candidate) is None


def test_dated_monitor_skips_stale_leg_even_if_symbol_matches():
    service = _live_position_service()
    service.config.execution.live_test_date = THIRD_FRIDAY
    candidate = _held_spx_candidate()
    chain = _spx_chain({"7180": [_opt(candidate.center_symbol, quote_time_ms=1)]})
    assert not service._extract_quotes(chain, THIRD_FRIDAY, candidate)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["entry", "exit"])
async def test_quote_aging_during_intent_insert_cannot_reach_broker(monkeypatch, side):
    from butterfly_guy.execution.order_manager import EntryWalkStoppedError

    monkeypatch.setattr("butterfly_guy.core.time_utils.session_date", lambda: THIRD_FRIDAY)
    monkeypatch.setattr(
        "butterfly_guy.execution.order_manager.get_0dte_expiration", lambda: THIRD_FRIDAY
    )
    candidate = _held_spx_candidate()
    chain = _spx_chain({
        "7150": [_opt(candidate.lower_symbol, bid=10.0, ask=10.2, mark=10.1)],
        "7180": [_opt(candidate.center_symbol, bid=4.0, ask=4.2, mark=4.1)],
        "7210": [_opt(candidate.upper_symbol)],
    })
    om = _live_order_manager(chain)
    now = now_utc()
    monkeypatch.setattr("butterfly_guy.execution.order_manager.now_utc", lambda: now)

    async def slow_insert(**kwargs):
        nonlocal now
        now += dt.timedelta(seconds=11)
        return 55

    om.intent_queries = AsyncMock()
    om.intent_queries.create_intent.side_effect = slow_insert
    om._operator_exit_conflict = AsyncMock(return_value=None)
    om._entry_blocked_by_working_orders = AsyncMock(return_value=False)
    om._assert_broker_flat_before_entry = AsyncMock(return_value=True)
    om.schwab.place_order = AsyncMock(side_effect=AssertionError("stale order"))
    if side == "exit":
        async def reach_deadline(_delay):
            nonlocal now
            now += dt.timedelta(seconds=300)

        monkeypatch.setattr("butterfly_guy.execution.order_manager.asyncio.sleep", reach_deadline)
        assert await om.execute_exit(candidate, 3.0, trade_id=22) is None
        om.schwab.get_option_chain.assert_awaited_once()
        om.intent_queries.cancel_unsent_exit.assert_awaited_once_with(55)
    else:
        with pytest.raises(EntryWalkStoppedError):
            await om.execute_single_attempt(candidate, 2.0, entry_can_submit=lambda: True)
        om.intent_queries.cancel_unsent_entry.assert_awaited_once_with(55)
    om.schwab.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["empty_order_symbol", "duplicate_settlement", "different_day"])
async def test_pilot_requires_actual_order_symbols_and_unambiguous_today(monkeypatch, problem):
    candidate = _held_spx_candidate()
    center = _opt(candidate.center_symbol, bid=4.0, ask=4.2, mark=4.1)
    strikes = {
        "7150": [_opt(candidate.lower_symbol, bid=10.0, ask=10.2, mark=10.1)],
        "7180": [center], "7210": [_opt(candidate.upper_symbol)],
    }
    candidate.lower_quote = OptionQuote(
        symbol=candidate.lower_symbol, strike=7150, option_type="CALL",
        expiration=THIRD_FRIDAY, underlying="SPX", bid=10, ask=10.2, mark=10.1,
    )
    today = THIRD_FRIDAY
    if problem == "empty_order_symbol":
        candidate.lower_symbol = ""
    elif problem == "duplicate_settlement":
        strikes["7180"].append(dict(center, settlementType="A"))
    else:
        today -= dt.timedelta(days=1)
    monkeypatch.setattr("butterfly_guy.execution.order_manager.get_0dte_expiration", lambda: today)
    chain = _spx_chain(strikes)
    assert await _live_order_manager(chain)._fetch_live_spread(candidate) is None
    service = _live_position_service()
    service.config.execution.live_test_date = today
    assert len(service._extract_quotes(chain, today, candidate)) < 3
