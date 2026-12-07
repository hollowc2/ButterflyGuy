"""Synthetic accounting, selection and trail fixtures for the Time Warp research replay."""

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

spec = importlib.util.spec_from_file_location(
    "time_warp", Path(__file__).resolve().parents[1] / "tools/research_studies/time_warp.py"
)
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

DAY = "2023-06-15"


def quotes(rows):
    return pd.DataFrame(
        [
            dict(right=r, strike=k, bid=b, ask=a, bid_size=bs, ask_size=as_)
            for r, k, b, a, bs, as_ in rows
        ]
    ).set_index(["right", "strike"])


def test_ratio_is_debit_over_max_profit_not_width():
    assert s.max_debit(0.05) == pytest.approx(20 / 21)
    assert s.ratio(s.max_debit(0.10)) == pytest.approx(0.10)
    assert s.ratio(1.0) == pytest.approx(1 / 19)


def test_select_keeps_every_strike_otm_and_picks_closest_ratio():
    # Forward 4000. Call fly 4020/4040/4060 has its lower wing at 4020 >= forward.
    q = quotes(
        [
            ("CALL", 4000.0, 20.0, 21.0, 5, 5),  # body 4020's lower wing would be 4000: ITM-ish
            ("CALL", 4020.0, 9.0, 9.4, 5, 5),
            ("CALL", 4040.0, 3.0, 3.2, 5, 5),
            ("CALL", 4060.0, 0.9, 1.1, 5, 5),
            ("CALL", 4080.0, 0.2, 0.3, 5, 5),
        ]
    )
    pick = s.select(q, "CALL", 4000.0, 0.05)
    # body 4040: 9.2 - 2*3.1 + 1.0 = 4.0 (ratio 0.25); body 4060: 3.1 - 2.0 + 0.25 = 1.35.
    assert pick["body"] == 4060.0
    assert pick["mid"] == pytest.approx(1.35)
    # The 0.05 target needs the ratio within +/-50%; 1.35/18.65 = 0.072 qualifies.
    assert s.select(q, "CALL", 4000.0, 0.02) is None


def test_open_and_close_use_correct_sides_and_sizes():
    q = quotes(
        [
            ("PUT", 3940.0, 0.5, 0.6, 1, 1),
            ("PUT", 3960.0, 1.0, 1.1, 2, 2),
            ("PUT", 3980.0, 2.0, 2.2, 1, 1),
        ]
    )
    assert s.price(q, "PUT", 3960.0, side="open")["px"] == pytest.approx(0.6 - 2.0 + 2.2)
    assert s.price(q, "PUT", 3960.0, side="close")["px"] == pytest.approx(0.5 - 2.2 + 2.0)
    q.loc[("PUT", 3960.0), "bid_size"] = 1
    assert s.price(q, "PUT", 3960.0, side="open") is None


def minute_frame(marks, closes, start="10:00"):
    idx = pd.date_range(s.ts(DAY, start), periods=len(marks), freq="1min")
    return pd.DataFrame({"mark": marks, "close": closes}, index=idx)


def test_zero_bid_wing_sells_for_nothing_and_missing_leg_is_nan():
    t = [s.ts(DAY, "10:00"), s.ts(DAY, "10:01")]
    f = pd.DataFrame(
        [
            dict(right="CALL", strike=k, timestamp=ts, bid=b, ask=a, bid_size=bs, ask_size=5)
            for ts in t
            for k, b, a, bs in (
                (4040.0, 1.0, 1.2, 3),
                (4060.0, 0.3, 0.4, 3),
                (4080.0, 0.0, 0.05, 0),
            )
        ]
    )
    f = f.loc[~((f.strike == 4080.0) & (f.timestamp == t[1]))]
    m = s.fly_minutes(f, "CALL", 4060.0)
    assert m.close.iloc[0] == pytest.approx(1.0 - 0.8 + 0.0)
    assert np.isnan(m.close.iloc[1]) and np.isnan(m.mark.iloc[1])


def test_unarmed_fly_settles_and_trail_needs_75pct_profit():
    close = s.ts(DAY, "16:00")
    m = minute_frame([1.0, 1.7, 1.0, 0.2], [0.9, 1.6, 0.9, 0.1])
    assert s.simulate(m, 1.0, close) == {
        "status": "completed",
        "how": "settlement",
        "armed_at": None,
        "peak": None,
    }


def test_trail_giveback_by_time_and_next_minute_fill():
    close = s.ts(DAY, "16:00")
    # Debit 1.0; arms at 2.0 (10:00), peak 3.0; before 10:30 gives back 75% -> stop 1.5.
    m = minute_frame([2.0, 3.0, 1.6, 1.5, 1.4], [1.8, 2.8, 1.4, np.nan, 1.2])
    out = s.simulate(m, 1.0, close)
    assert out["signal_at"] == s.ts(DAY, "10:03").isoformat()
    assert out["exit_at"] == s.ts(DAY, "10:04").isoformat()
    assert out["credit"] == pytest.approx(1.2)
    # Same path after noon gives back only 30% -> stop 2.4 fires at the 1.6 mark.
    late = s.simulate(minute_frame([2.0, 3.0, 1.6, 1.5], [1.8, 2.8, 1.4, 1.3], "13:00"), 1.0, close)
    assert late["signal_at"] == s.ts(DAY, "13:02").isoformat()
    assert [s.trail_giveback(s.ts(DAY, t)) for t in ("10:29", "10:30", "12:00")] == [0.75, 0.5, 0.3]


def test_missing_exit_quote_is_unresolved_not_settled():
    close = s.ts(DAY, "16:00")
    m = minute_frame([2.0, 3.0, 1.0, 1.0, 1.0, 1.0], [1.8, 2.8, np.nan, np.nan, np.nan, np.nan])
    assert s.simulate(m, 1.0, close)["status"] == "unresolved_exit_quote"


def test_fees_stress_and_settlement_accounting():
    fill = {"natural": 1.0, "entry_mid": 0.9}
    settled = s.fly_pnl(fill, {"status": "completed", "how": "settlement"}, 4050.0, 4060.0)
    # Payoff 10; one transaction: 4 contracts x $1.22 and $5 stress.
    assert settled["pnl"] == pytest.approx((10 - 1.0 - 0.05) * 100 - 4.88)
    assert settled["pnl_mid"] == pytest.approx((10 - 0.9) * 100 - 4.88)
    traded = {"status": "completed", "how": "trail", "credit": -0.1, "exit_mid": 0.2}
    out = s.fly_pnl(fill, traded, 0.0, 4060.0)
    assert out["pnl"] == pytest.approx((-0.1 - 1.0 - 0.10) * 100 - 9.76)
    assert out["pnl_high"] == pytest.approx((-0.1 - 1.0 - 0.40) * 100 - 9.76)


def fly(natural, pnl, status="completed", how="settlement"):
    o = {"status": status, "how": how, "pnl": pnl, "pnl_high": pnl, "pnl_mid": pnl}
    return {"status": "filled", "natural": natural, "entry_mid": natural, "trail": o, "hold": o}


def test_one_side_fill_keeps_the_filled_fly_and_single_avg_needs_both():
    rec = {
        "date": DAY,
        "status": "entered",
        "trend": -1,
        "plan": {
            "tw_call": {"status": "no_fill_limit"},
            "tw_put": fly(1.2, 50.0),
            "single_call": fly(2.0, -205.0),
            "single_put": fly(2.1, 300.0),
        },
    }
    rows = {(r["arm"], r["exit"]): r for r in s.arm_rows(rec)}
    tw = rows[("tw", "trail")]
    assert tw["tw_fill"] == "put" and tw["pnl"] == 50.0 and tw["debit"] == pytest.approx(120)
    avg = rows[("single_avg", "hold")]
    assert avg["pnl"] == pytest.approx(47.5) and avg["debit"] == pytest.approx(205)
    assert rows[("single_trend", "hold")]["pnl"] == 300.0
    assert rows[("tw_call", "hold")]["entered"] is False
    rec["plan"]["tw_put"]["trail"] = {"status": "unresolved_exit_quote"}
    assert s.arm_rows(rec)[0]["resolved"] is False
