import datetime as dt
import json
import runpy

import pytest

REPORT = runpy.run_path("tools/spx_live_pricing_report.py")
ET = dt.timezone(dt.timedelta(hours=-5))


def _attempt(step, *, rule="mid_walk", ask=3.80, mark=3.62, cap=4.0):
    return {"step": step, "entry_pricing": rule, "ask": ask, "mark": mark,
            "max_entry_price": cap}


def _trade(**kw):
    row = {"id": 100004, "trade_date": dt.date(2026, 12, 7), "entry_price": 3.70,
           "exit_price": None, "exit_time": None, "exit_reason": None, "metadata": {}}
    row.update(kw)
    return row


def test_entry_row_measures_the_walk_against_the_ask_rule_first_limit():
    trade = _trade(metadata=json.dumps({"entry_attempts": [_attempt(0), _attempt(1)]}))
    row = REPORT["entry_row"](trade)
    assert row["ask_rule_limit"] == 3.80
    assert row["filled_step"] == 1
    assert row["saving_usd"] == 10.0


def test_entry_row_caps_the_ask_rule_and_skips_ask_entries():
    capped = _trade(entry_price=2.95,
                    metadata={"entry_attempts": [_attempt(0, ask=3.25, mark=2.85, cap=3.0)]})
    assert REPORT["entry_row"](capped)["saving_usd"] == 5.0
    ask = _trade(metadata={"entry_attempts": [{"step": 0, "ask": 3.8, "mark": 3.62,
                                               "max_entry_price": 4.0}]})
    assert REPORT["entry_row"](ask) is None


def test_missed_entry_counts_only_walks_whose_ask_was_under_the_cap():
    missed = REPORT["missed_entry"]
    assert missed({"entry_attempts": [_attempt(0), _attempt(1)]})["steps"] == 2
    assert missed({"entry_attempts": [_attempt(0, ask=3.25, cap=3.0)]}) is None
    assert missed({"entry_attempts": [_attempt(0, rule="ask")]}) is None


def test_missed_entry_ignores_asks_above_the_live_four_point_ceiling():
    # 12-11: 50-wide flies with ask 4.55-5.00 under the 5.00 width cap were never sent.
    missed = REPORT["missed_entry"]
    assert missed({"entry_attempts": [_attempt(0, ask=4.60, mark=4.42, cap=5.0)]}) is None
    assert missed({"entry_attempts": [_attempt(0, ask=3.95, mark=3.80, cap=5.0)]})["cap"] == 4.0
    wide = _trade(entry_price=3.95,
                  metadata={"entry_attempts": [_attempt(0, ask=4.10, mark=3.97, cap=5.0)]})
    assert REPORT["entry_row"](wide)["ask_rule_limit"] == 4.0


def _exit_trade(seconds, **kw):
    signal = dt.datetime(2026, 12, 3, 10, 32, 25, tzinfo=ET)
    meta = {"exit_ladder_steps": [{"step": 0, "limit": 2.05, "bid": 1.8499999999999996,
                                   "mark": 2.01, "ask": 2.2, "filled": True}],
            "pending_exit": {"signal_time": signal.isoformat()}}
    return _trade(id=100003, trade_date=dt.date(2026, 12, 3), exit_price=2.05,
                  exit_time=signal + dt.timedelta(seconds=seconds),
                  exit_reason="drawdown_morning", metadata=meta, **kw)


def test_exit_row_reads_trade_100003_as_a_mid_walk_exit():
    row = REPORT["exit_row"](_exit_trade(2.8))
    assert (row["filled_step"], row["signal_to_fill_s"], row["bid"]) == (0, 2.8, 1.85)
    assert row["vs_bid_usd"] == 20.0 and row["late"] is False


def test_exit_row_skips_operator_closes_and_bid_ladder_exits():
    assert REPORT["exit_row"](_trade(exit_price=5.4, exit_reason="manual_close")) is None
    old = _exit_trade(5)
    old["trade_date"] = dt.date(2026, 11, 19)
    assert REPORT["exit_row"](old) is None


def test_completed_exits_report_the_worst_delay_and_first_attempt_by_spread_and_urgency():
    wide = _exit_trade(31.7, exit_urgency="high")
    first = wide["metadata"]["exit_ladder_steps"][0]
    first.update(ask=2.55, filled=False)
    wide["metadata"]["exit_ladder_steps"].append({**first, "filled": True})
    narrow = _exit_trade(2.8, exit_urgency="high")

    summary = REPORT["exit_spread_summary"]([REPORT["exit_row"](t) for t in (wide, narrow)])

    assert summary["high/wide"]["worst_signal_to_fill_s"] == 31.7
    assert summary["high/wide"]["first_attempt_fills"] == 0
    assert summary["high/narrow"]["first_attempt_fills"] == 1


@pytest.mark.parametrize(
    ("entries", "missed", "exits", "entry", "exit_"),
    [
        ([{"saving_usd": -1.0}] * 4, [], [], "CONTINUE", "CONTINUE"),
        ([{"saving_usd": -1.0}] * 5, [], [], "REVERT: mean saving", "CONTINUE"),
        ([{"saving_usd": 5.0}] * 10, [], [], "REVIEW", "CONTINUE"),
        ([], [{"ask": 3.8}], [], "REVERT: a walk missed", "CONTINUE"),
        ([], [], [{"late": True}], "CONTINUE", "REVERT: an exit"),
        ([], [], [{"late": False}] * 10, "CONTINUE", "REFIT"),
    ],
)
def test_verdicts_apply_the_preregistered_stop_rules(entries, missed, exits, entry, exit_):
    v = REPORT["verdicts"](entries, missed, exits)
    assert v["entry"].startswith(entry)
    assert v["exit"].startswith(exit_)
