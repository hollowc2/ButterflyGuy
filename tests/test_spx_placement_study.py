"""Research selection must preserve widths and respect the requested RR band."""
import datetime as dt

import pytest

from butterfly_guy.data.schemas import OptionQuote
from butterfly_guy.research.entry import load_spx_config
from butterfly_guy.strategy.entry_selection import select_entry_candidate
from tools.backtest_spx_placement import price_candidate


def quotes_for_cost(cost):
    return [OptionQuote(symbol=f'SPXW{strike}', underlying='SPX',
                        expiration=dt.date(2026, 11, 23), strike=strike,
                        option_type='CALL', bid=mark, ask=mark, mark=mark)
            for strike, mark in [(180, cost + 6), (220, 4), (260, 2)]]


def test_price_selection_can_enter_when_vix_anchor_rejects():
    config = load_spx_config()
    quotes = quotes_for_cost(4)
    baseline = select_entry_candidate(quotes=quotes, spot=200, direction='CALL', vix=27,
                                      config=config, asset='SPX')
    assert baseline.candidate is None  # center 220 lies beyond VIX target tolerance
    candidate = price_candidate(quotes, 200, 'CALL', 27, config, 'TARGET_COST')
    assert candidate is not None
    assert candidate.wing_width == 40  # preserve active bucket, not default [10,20,30]
    assert candidate.cost == 4
    assert config.entry.strike_selection_method == 'VIX'
    assert config.strategy.wing_widths == [10, 20, 30]


@pytest.mark.parametrize(('cost', 'accepted'), [(5, True), (40/11, True), (6, False), (2, False)])
def test_user_rr_range_is_a_hard_filter(cost, accepted):
    config = load_spx_config()
    candidate = price_candidate(quotes_for_cost(cost), 200, 'CALL', 27,
                                config, 'PRICE_RR_7_12')
    assert (candidate is not None) == accepted
    if candidate:
        assert 7 <= candidate.reward_risk <= 12
    if cost == 5:
        assert price_candidate(quotes_for_cost(cost), 200, 'CALL', 27,
                               config, 'TARGET_COST') is None
