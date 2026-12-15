from butterfly_guy.core.config import StrategySettings
from butterfly_guy.data.schemas import ButterflyCandidate
from butterfly_guy.strategy.width_selection import select_cross_width_candidate


def _candidate(
    width: int, rr: float, *, center: float = 0.0, cost: float = 1.0
) -> ButterflyCandidate:
    return ButterflyCandidate(
        direction="PUT",
        wing_width=width,
        center_strike=center,
        lower_strike=center - width,
        upper_strike=center + width,
        cost=cost,
        max_profit=10.0,
        reward_risk=rr,
        lower_be=0.0,
        upper_be=0.0,
        distance_from_spot=0.0,
        spot_price=0.0,
    )


def test_cross_width_selection_prefers_wider_wing_on_rr_tie():
    best = select_cross_width_candidate(
        [_candidate(20, 10.0), _candidate(30, 10.0)],
    )

    assert best is not None
    assert best.wing_width == 30


def test_cross_width_selection_can_prefer_first_bucket_width():
    best = select_cross_width_candidate(
        [_candidate(2, 12.0), _candidate(4, 9.0)],
        prefer_first_width=True,
    )

    assert best is not None
    assert best.wing_width == 2


def test_cross_width_selection_returns_none_for_empty_pool():
    assert select_cross_width_candidate([], prefer_first_width=True) is None


def test_spx_december_10_shortlist_prefers_40_wide_when_reward_risk_meets_target():
    shortlist = [
        _candidate(20, 9.8108, center=7185.0, cost=1.85),
        _candidate(30, 9.3448, center=7160.0, cost=2.90),
        _candidate(40, 10.5942, center=7135.0, cost=3.45),
    ]
    settings = StrategySettings(rr_target=10.0, rr_max=12.0)

    assert select_cross_width_candidate(shortlist) == shortlist[0]
    assert select_cross_width_candidate(shortlist, prefer_at_or_above_target=settings) == (
        shortlist[2]
    )


def test_reward_risk_preference_keeps_the_ceiling_and_below_target_fallback():
    settings = StrategySettings(rr_target=10.0, rr_max=12.0)
    too_high = _candidate(40, 12.01)
    closest_below = _candidate(20, 9.99)
    assert select_cross_width_candidate(
        [too_high, _candidate(30, 9.9), closest_below],
        prefer_at_or_above_target=settings,
    ) == closest_below


def test_reward_risk_preference_accepts_exact_target_and_keeps_wider_tie_break():
    settings = StrategySettings(rr_target=10.0, rr_max=12.0)
    exact_wider = _candidate(30, 10.0)

    assert select_cross_width_candidate(
        [_candidate(40, 10.4), exact_wider, _candidate(20, 10.0)],
        prefer_at_or_above_target=settings,
    ) == exact_wider
