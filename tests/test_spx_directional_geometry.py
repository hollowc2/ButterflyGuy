"""Entry geometry and observed-path checks for the directional SPX study."""

from dataclasses import replace

import numpy as np
import pytest

from butterfly_guy.data.schemas import ButterflyCandidate
from butterfly_guy.research.entry import BaselineEntry, Entry, RunContext, load_spx_config
from butterfly_guy.research.market import Fly
from butterfly_guy.strategy.entry_selection import EntrySelectionResult
from tools.research_studies.spx_directional_geometry import (
    MINUTE,
    GeometryEntry,
    ScenarioPayoffEntry,
    first_hour,
    path_diagnostics,
)


def put_candidate(center: float, width: int) -> ButterflyCandidate:
    return ButterflyCandidate(
        direction="PUT", wing_width=width, center_strike=center,
        lower_strike=center - width, upper_strike=center + width,
        cost=width / 11, max_profit=width * 10 / 11, reward_risk=10,
        lower_be=center - width + width / 11, upper_be=center + width - width / 11,
        distance_from_spot=7222.16 - center, spot_price=7222.16,
    )


@pytest.fixture
def live_entry() -> Entry:
    return Entry(
        Fly("PUT", 7165, 7185, 7205), 0, 0, 1.85, "PUT", vix=20.64, spot=7222.16
    )


def test_exact_arms_isolate_center_and_width(live_entry):
    base = BaselineEntry()
    widths = (20, 30, 40)
    assert GeometryEntry(base, center_shift_fraction=.25).target(live_entry, widths) == (7160, 20)
    assert GeometryEntry(base, widest=True).target(live_entry, widths) == (7185, 40)
    assert GeometryEntry(base, center_shift_fraction=.25, widest=True).target(
        live_entry, widths
    ) == (7160, 40)


def test_joint_search_keeps_the_tent_entrance_at_least_as_far_away(live_entry):
    joint = GeometryEntry(BaselineEntry(), center_shift_fraction=.25, widest=True)
    nearer_wing = put_candidate(7170, 40)
    today_40 = put_candidate(7135, 40)
    closer_to_target = put_candidate(7140, 40)
    small_width = put_candidate(7150, 30)
    assert joint.nearby_candidate(
        live_entry, (nearer_wing, today_40, closer_to_target, small_width), 7160
    ) == closer_to_target
    assert joint.nearby_candidate(live_entry, (nearer_wing,), 7160) is None


def test_farther_center_search_keeps_width_and_limits_shift(live_entry):
    farther = GeometryEntry(BaselineEntry(), center_shift_fraction=.25)
    chosen = put_candidate(7165, 20)
    assert farther.nearby_candidate(
        live_entry, (put_candidate(7155, 20), chosen, put_candidate(7180, 20),
                     put_candidate(7160, 30)), 7160
    ) == chosen


def test_first_hour_uses_at_or_before_samples_and_refuses_large_gaps():
    clock = np.arange(62) * MINUTE
    spot = 7220.0 - np.arange(62)
    assert first_hour(clock, spot, MINUTE // 2)[-1] == spot[60]
    assert first_hour(np.delete(clock, [8, 9, 10]), np.delete(spot, [8, 9, 10]), 0) is None


def test_put_diagnostics_distinguish_inside_tent_and_a_far_wing_cross(live_entry):
    path = np.linspace(7222, 7125, 61)
    narrow = path_diagnostics(path, live_entry.fly, 94.0)
    wide = path_diagnostics(path, Fly("PUT", 7095, 7135, 7175), 94.0)
    assert narrow["sustained_directional_move"] and wide["sustained_directional_move"]
    assert narrow["far_wing_crossed"] and not wide["far_wing_crossed"]
    assert narrow["center_reached"] and wide["center_reached"]


def test_scenario_ranking_uses_placement_instead_of_distance_to_ten(live_entry):
    rule = ScenarioPayoffEntry(BaselineEntry())
    near = replace(put_candidate(7185, 20), cost=1.85, reward_risk=9.8108)
    middle = replace(put_candidate(7160, 30), cost=2.90, reward_risk=9.3448)
    wide = replace(put_candidate(7135, 40), cost=3.45, reward_risk=10.5942)
    shortlist = (near, middle, wide)
    selection = EntrySelectionResult(near, shortlist, (20, 30, 40),
                                     (0.25, 0.50, 0.75), shortlist, "VIX")
    ctx = RunContext(load_spx_config())

    assert rule.pick(live_entry, ctx, selection) == middle
    assert rule.score(live_entry, middle) == rule.score(
        live_entry, replace(middle, reward_risk=11.2)
    )
    assert rule.pick(
        live_entry, ctx, replace(selection, candidates=(near, replace(middle, reward_risk=12.01)))
    ) == near
