from __future__ import annotations

import datetime as dt
import json

import pytest

from butterfly_guy.reports.spx_paired import (
    intent_order_marks,
    pair_report,
    render_markdown,
    session_window,
)

DAY = dt.date(2026, 11, 20)
UTC = dt.timezone.utc


def _trade(trade_id, *, center=7440.0, width=20, entry=2.0, mark=1.85, exit_price=1.3,
           exit_mark=1.65, exit_minute=23, reason="drawdown_afternoon", paper=False,
           chain_read="2026-11-20T10:00:12.30-05:00", spot=7420.5, vix=21.07,
           order_mark=None, exit_order_mark=None):
    # Order-time marks default to the selection/signal marks (no drift).
    order_mark = mark if order_mark is None else order_mark
    exit_order_mark = exit_mark if exit_order_mark is None else exit_order_mark
    meta = {
        "per_width_bests": [
            {"cost": mark, "width": width, "center": center, "reward_risk": 9.81},
            {"cost": 3.9, "width": 40, "center": 7400.0, "reward_risk": 9.26},
        ],
        "exit_mark_at_signal": exit_mark,
        "vix": vix,
        "vix_timestamp": "2026-11-20T15:00:00.013267+00:00",
        "selected_chain_snapshot_time": chain_read,
        "entry_spot": spot,
    }
    intent_marks = {}
    if paper:
        meta["paper_fill_model"] = "mark_v1"
        meta["entry_execution_diagnostics"] = {"observed_mark": order_mark}
        if reason != "cash_settled":
            meta["exit_execution_diagnostics"] = {"observed_mark": exit_order_mark}
    else:
        intent_marks = {"ENTRY": order_mark, "EXIT": exit_order_mark}
    return {
        "id": trade_id,
        "status": "CLOSED",
        "entry_time": dt.datetime(2026, 11, 20, 15, 0, 15, tzinfo=UTC),
        "direction": "PUT",
        "lower_strike": center - width,
        "center_strike": center,
        "upper_strike": center + width,
        "wing_width": width,
        "entry_price": entry,
        "exit_time": dt.datetime(2026, 11, 20, 20, exit_minute, tzinfo=UTC),
        "exit_price": exit_price,
        "exit_reason": reason,
        "pnl": exit_price - entry,
        "quantity": 1,
        "metadata": json.dumps(meta),
        "intent_order_marks": intent_marks,
    }


def test_same_fly_attributes_pnl_to_fills_and_path():
    paper = _trade(418, entry=1.85, exit_price=1.65, paper=True)
    live = _trade(100_000)

    report = pair_report(DAY, [paper], [live], [], [])

    assert report["paper"][0]["entry_vs_mark"] == 0.0
    assert report["live"][0]["entry_vs_mark"] == 0.15
    assert report["live"][0]["exit_vs_mark"] == -0.35
    assert report["live"][0]["entry_time_pt"] == "07:00:15"
    assert report["pnl_attribution"] == {
        "live_minus_paper_usd": -50.0,
        "entry_fill_usd": -15.0,
        "exit_fill_usd": -35.0,
        "path_and_timing_usd": 0.0,
    }
    assert report["flags"] == []


def test_live_fill_check_prices_lives_own_fly_at_its_marks():
    live = _trade(100_000)  # entry 2.00 vs mark 1.85; exit 1.30 vs mark 1.65

    report = pair_report(DAY, [], [live], [], [])

    assert report["live_fill_check"] == {
        "order_mark_pnl_usd": -20.0,
        "actual_pnl_usd": -70.0,
        "fill_cost_usd": -50.0,
        "entry_fill_usd": -15.0,
        "exit_fill_usd": -35.0,
    }
    assert "Live fill check" in render_markdown(report)


def test_live_fill_check_needs_both_order_marks():
    live = _trade(100_000)
    live["intent_order_marks"] = {"ENTRY": 1.85}  # no recorded exit quote

    assert "live_fill_check" not in pair_report(DAY, [], [live], [], [])


def test_live_report_keeps_canceled_attempts_and_uses_traded_flys_selection_mark():
    trade = _trade(100_009)
    metadata = json.loads(trade["metadata"])
    metadata["per_width_bests"][0] = {"cost": 3.44, "width": 20, "center": 7445}
    metadata["entry_attempts"] = [{"width": 20, "center": 7440, "mark": 3.97}]
    metadata["pending_exit"] = {"signal_time": "2026-11-20T20:22:57+00:00", "urgency": "high"}
    trade["metadata"] = metadata

    def intent(intent_id, side, status, start, end, trade_id):
        return {
            "id": intent_id, "side": side, "status": status, "trade_id": trade_id,
            "broker_order_id": str(intent_id), "quantity": 1, "limit_price": 2,
            "candidate_snapshot": {"execution_observations": [{
                "phase": "before_submit", "quote": {"spread": {"bid": 1.20, "ask": 2.00}},
            }]},
            "raw_broker_payload": json.dumps({
                "status": status, "enteredTime": f"2026-11-20T{start}+0000",
                "closeTime": f"2026-11-20T{end}+0000",
                "filledQuantity": int(status == "FILLED"), "accountNumber": "private",
            }),
        }

    attempts = [
        intent(1, "ENTRY", "CANCELED", "15:00:18", "15:00:36", None),
        intent(2, "ENTRY", "FILLED", "15:00:41", "15:00:46", trade["id"]),
        intent(3, "EXIT", "FILLED", "20:22:59", "20:23:00", trade["id"]),
    ]
    report = pair_report(DAY, [], [trade], [], [], live_intents=attempts)

    assert report["live"][0]["entry_mark"] == 3.97
    assert [row["status"] for row in report["live_order_attempts"]] == [
        "CANCELED", "FILLED", "FILLED",
    ]
    assert "private" not in json.dumps(report)
    assert report["live_execution_summary"]["first_entry_submit_to_fill_s"] == 28
    summary, = report["live_execution_summary"]["exits"]
    assert summary["first_attempt_filled"] is True
    assert summary["first_submit_spread_width"] == 0.80
    assert summary["signal_to_fill_s"] == 3.0
    assert summary["urgency"] == "high"
    assert "CANCELED" in render_markdown(report)


def test_live_report_includes_unfilled_session_without_a_trade():
    report = pair_report(DAY, [], [], [], [], live_intents=[{
        "id": 1, "side": "ENTRY", "status": "REJECTED", "trade_id": None,
        "broker_order_id": None, "quantity": 1, "limit_price": 2, "candidate_snapshot": {},
        "raw_broker_payload": None,
    }])
    assert report["live_execution_summary"]["first_entry_submit_to_fill_s"] is None
    assert "REJECTED" in render_markdown(report)


def test_paired_report_uses_filled_attempt_when_mid_walk_reprices_same_fly():
    trade = _trade(100_010, order_mark=1.95)
    metadata = json.loads(trade["metadata"])
    metadata["entry_attempts"] = [
        {"width": 20, "center": 7440, "mark": 1.70, "reward_risk": 10.76},
        {"width": 20, "center": 7440, "mark": 1.90, "reward_risk": 9.53},
    ]
    trade["metadata"] = metadata

    live, = pair_report(DAY, [], [trade], [], [])["live"]

    assert live["first_entry_attempt"]["mark"] == 1.70
    assert live["entry_mark"] == 1.90
    assert live["reward_risk"] == 9.53
    assert live["entry_drift"] == 0.05


def test_paper_fees_are_backed_out_so_both_sides_are_pre_fee():
    # Paper books 4 x $1.15 = $0.046 per side into its fills: 1.85 + 0.046 -> 1.90 entry,
    # 1.65 - 0.046 -> 1.60 exit.
    paper = _trade(418, entry=1.90, exit_price=1.60, paper=True)
    live = _trade(100_000)

    report = pair_report(DAY, [paper], [live], [], [], paper_commission_per_contract=1.15)
    p = report["paper"][0]

    assert p["entry_fill"] == 1.854 and p["exit_fill"] == 1.646
    assert p["pnl_usd"] == -20.8
    assert p["paper_fees_backed_out_usd"] == 9.2
    assert report["live"][0]["pnl_usd"] == -70.0  # live rows are never adjusted
    assert report["live"][0]["paper_fees_backed_out_usd"] == 0.0
    assert report["pnl_attribution"]["live_minus_paper_usd"] == -49.2


def test_cash_settled_paper_trade_backs_out_only_the_entry_fee():
    paper = _trade(418, entry=1.90, exit_price=0.0, exit_mark=0.0, reason="cash_settled",
                   paper=True)

    p = pair_report(DAY, [paper], [], [], [], paper_commission_per_contract=1.15)["paper"][0]

    assert p["exit_fill"] == 0.0
    assert p["exit_fill_cost_usd"] == 0.0
    assert p["paper_fees_backed_out_usd"] == 4.6
    assert p["pnl_usd"] == -185.4


def test_multi_lot_paper_report_backs_out_per_spread_commission_once():
    paper = _trade(418, entry=1.90, exit_price=1.60, paper=True)
    paper["quantity"] = 3
    p = pair_report(DAY, [paper], [], [], [], paper_commission_per_contract=1.15)["paper"][0]
    assert p["entry_fill"] == 1.854 and p["exit_fill"] == 1.646
    assert p["paper_fees_backed_out_usd"] == 27.6
    assert p["net_pnl_usd"] == -90.0
    assert p["gross_pnl_usd"] == -62.4
    assert p["exit_fill_time_basis"] == "modeled paper fill"
    assert p["exit_signal_to_fill_uncertainty_s"] is None


def test_paired_net_return_and_costs_use_each_trades_own_evidence():
    paper = _trade(418, entry=1.90, exit_price=1.60, paper=True)
    live = _trade(100_000, order_mark=1.95)
    live["quantity"] = 2
    live["intent_order_marks"].pop("EXIT")
    report = pair_report(DAY, [paper], [live], [], [], paper_commission_per_contract=1.15)
    p, q = report["paper"][0], report["live"][0]
    assert p["initial_debit_usd"] == 190.0
    assert p["net_pnl_per_debit"] == pytest.approx(-30 / 190)
    assert q["initial_debit_usd"] == 400.0
    assert q["net_pnl_per_debit"] is None  # gross intraday P&L with fees pending
    assert q["entry_fill_cost_usd"] == 10.0
    assert q["exit_fill_cost_usd"] is None

    meta = json.loads(live["metadata"])
    meta["broker_cash_pnl"] = {
        "fee_status": "confirmed", "gross_pnl_usd": -140.0,
        "actual_fees_usd": 19.52, "net_pnl_usd": -159.52,
    }
    live["metadata"] = json.dumps(meta)
    report = pair_report(DAY, [], [live], [], [])
    assert report["live"][0]["net_pnl_per_debit"] == pytest.approx(-159.52 / 400)
    assert "Net P&L / initial debit" in render_markdown(report)


def test_fill_check_uses_order_time_marks_and_reports_drift_apart():
    # Selection mark 1.85 but 1.95 at the order: 0.10 is drift, only 0.05 is fill cost.
    # Exit signal mark 1.65, 1.60 at the order, filled 1.30.
    live = _trade(100_000, order_mark=1.95, exit_order_mark=1.60)

    report = pair_report(DAY, [], [live], [], [])
    q = report["live"][0]

    assert q["entry_drift"] == 0.1 and q["entry_vs_order_mark"] == 0.05
    assert q["exit_drift"] == -0.05 and q["exit_vs_order_mark"] == -0.3
    assert q["entry_fill_cost_usd"] == 5.0 and q["exit_fill_cost_usd"] == 30.0
    assert report["live_fill_check"] == {
        "order_mark_pnl_usd": -35.0,
        "actual_pnl_usd": -70.0,
        "fill_cost_usd": -35.0,
        "entry_fill_usd": -5.0,
        "exit_fill_usd": -30.0,
    }


def test_paper_order_marks_come_from_its_execution_diagnostics():
    # 2026-11-18 trade 420: selection 3.45, order-time mark 3.63, booked 3.68 with fees.
    paper = _trade(420, entry=3.68, mark=3.45, order_mark=3.63, paper=True)

    p = pair_report(DAY, [paper], [], [], [], paper_commission_per_contract=1.15)["paper"][0]

    assert p["entry_drift"] == 0.18
    assert abs(p["entry_vs_order_mark"]) < 0.005  # only cent rounding of the booked fee


def test_cash_settled_exit_uses_the_settlement_value_as_its_order_mark():
    live = _trade(100_000, exit_price=0.0, exit_mark=0.0, reason="cash_settled")
    live["intent_order_marks"] = {"ENTRY": 1.85}

    report = pair_report(DAY, [], [live], [], [])

    assert report["live"][0]["exit_order_mark"] == 0.0
    assert report["live_fill_check"]["exit_fill_usd"] == 0.0


def test_intent_order_marks_reads_before_submit_quotes():
    rows = [
        {"side": "ENTRY", "observations": json.dumps([
            {"phase": "before_submit", "quote": {"spread": {"mark": 2.1000000000000014}}},
            {"phase": "fill_detected", "quote": {"spread": {"mark": 1.95}}},
        ])},
        {"side": "EXIT", "observations": [{"phase": "before_submit", "quote": None}]},
    ]

    assert intent_order_marks(rows) == {"ENTRY": 2.1, "EXIT": None}


def test_different_fly_exit_and_timing_are_flagged():
    paper = _trade(418, center=7400.0, width=40, mark=3.9, entry=3.9, exit_price=3.0,
                   exit_mark=3.0, exit_minute=0, reason="cash_settled", paper=True)
    live = _trade(100_000)

    report = pair_report(DAY, [paper], [live], [], [])
    flags = "\n".join(report["flags"])

    assert "different fly" in flags
    assert "different exit: paper cash_settled vs live drawdown_afternoon" in flags
    assert "exit time gap +23.0 min" in flags
    assert set(report["pnl_attribution"]) == {"live_minus_paper_usd"}  # no fill split
    assert report["live_fill_check"]["fill_cost_usd"] == -50.0  # still isolated
    assert "Candidates at selection" in render_markdown(report)


def test_one_bot_without_a_trade_shows_its_last_entry_decisions():
    blocks = [{
        "ts": dt.datetime(2026, 11, 20, 15, 44, tzinfo=UTC),
        "event_type": "entry_blocked",
        "data": json.dumps({"reason": "chain_snapshot_stale"}),
    }]

    report = pair_report(DAY, [_trade(418, paper=True)], [], [], blocks)

    assert report["flags"] == ["only paper traded"]
    assert report["live_no_trade_reasons"] == [
        {"time_pt": "07:44:00", "event": "entry_blocked", "reason": "chain_snapshot_stale"}
    ]
    assert "live did not trade:** 07:44:00 entry_blocked chain_snapshot_stale" in (
        render_markdown(report)
    )


def test_paper_row_in_the_live_db_is_flagged():
    report = pair_report(DAY, [_trade(418, paper=True)], [_trade(5, paper=True)], [], [])
    assert report["flags"][0].startswith("live DB holds a paper trade")


@pytest.mark.parametrize("cash,status", [
    ({"fee_status": "unavailable"}, "unavailable"),
    ({"fee_status": "confirmed", "gross_pnl_usd": -1.0, "actual_fees_usd": 9.22,
      "net_pnl_usd": -10.22}, "stale"),
])
def test_live_fees_needing_manual_review_are_flagged(cash, status):
    live = _trade(100_000)
    live["metadata"] = json.dumps({**json.loads(live["metadata"]), "broker_cash_pnl": cash})

    report = pair_report(DAY, [], [live], [], [])

    assert report["live"][0]["fee_status"] == status
    assert report["live"][0]["actual_fees_usd"] is None
    assert any(f.startswith(f"live trade 100000 broker fees {status}: ")
               for f in report["flags"])


@pytest.mark.parametrize("cash", [None, {"fee_status": "pending"},
                                  {"fee_status": "read_error"}])
def test_retrying_live_fees_are_not_flagged_for_manual_review(cash):
    live = _trade(100_000)
    if cash:
        live["metadata"] = json.dumps({**json.loads(live["metadata"]),
                                       "broker_cash_pnl": cash})

    flags = pair_report(DAY, [], [live], [], [])["flags"]

    assert not any("manual review" in f for f in flags)


def test_session_window_is_the_eastern_calendar_day():
    start, end = session_window(DAY)
    assert start.isoformat() == "2026-11-20T00:00:00-05:00"
    assert end - start == dt.timedelta(days=1)


def test_entry_inputs_read_seconds_apart_are_flagged_as_timing():
    # 2026-11-18 rehearsal: the 15 s entry loops ran 4.9 s apart and picked 7455 vs 7450.
    paper = _trade(420, center=7455.0, paper=True, chain_read="2026-11-18T10:00:07.426487-05:00",
                   spot=7360.16, vix=24.49)
    live = _trade(100_000, center=7450.0, chain_read="2026-11-18T10:00:12.316712-05:00",
                  spot=7358.14, vix=24.33)

    report = pair_report(DAY, [paper], [live], [], [])

    assert report["entry_inputs_live_minus_paper"] == {
        "chain_read_gap_s": 4.9, "spot_diff": -2.02, "vix_diff": -0.16,
    }
    assert any(f.startswith("entry inputs read +4.9 s apart") for f in report["flags"])
    markdown = render_markdown(report)
    assert "| latest entry chain read | 07:00:07.4 | 07:00:12.3 |" in markdown
    assert "| VIX as of | 07:00:00.0 | 07:00:00.0 |" in markdown


def test_entry_inputs_read_together_are_not_flagged():
    report = pair_report(DAY, [_trade(418, paper=True)], [_trade(100_000)], [], [])

    assert report["entry_inputs_live_minus_paper"]["chain_read_gap_s"] == 0.0
    assert report["flags"] == []


def test_monitor_polls_and_rate_limits_are_shown_per_bot():
    paper, live = _trade(418, paper=True), _trade(100_000)
    paper.update(monitor_polls=215, monitor_median_gap_s=2.64)
    live.update(monitor_polls=224, monitor_median_gap_s=2.61)

    report = pair_report(DAY, [paper], [live], [], [], rate_limited={"paper": 6, "live": 8})
    markdown = render_markdown(report)

    assert "| monitor polls | 215 | 224 |" in markdown
    assert "| median poll gap s | 2.64 | 2.61 |" in markdown
    assert "| Schwab 429s | 6 | 8 |" in markdown


def test_rate_limit_row_is_omitted_when_counts_are_unknown():
    report = pair_report(DAY, [_trade(418, paper=True)], [_trade(100_000)], [], [])
    assert "Schwab 429s" not in render_markdown(report)


def _settled_live(*, exit_price, net_pnl_dollars, **settlement_meta):
    """A live cash settlement: Schwab's net P&L (fees included) is the stored pnl."""
    live = _trade(100_000, entry=3.75, mark=3.72, exit_price=exit_price,
                  exit_mark=exit_price, reason="cash_settled")
    live["intent_order_marks"] = {"ENTRY": 3.72}
    live["pnl"] = net_pnl_dollars / 100
    meta = json.loads(live["metadata"])
    meta.update(net_pnl_dollars=net_pnl_dollars, **settlement_meta)
    live["metadata"] = json.dumps(meta)
    return live


SETTLEMENTS = {
    # Trade 100000 on 2026-11-19, closed by the settle tool: gross -375.00, net -379.79.
    "settle_tool": dict(exit_price=0.0, net_pnl_dollars=-379.79,
                        gross_pnl_dollars=-375.0, operator_settlement={"by": "operator"}),
    "provisional": dict(exit_price=0.0, net_pnl_dollars=-379.79,
                        gross_pnl_dollars=-375.0, settlement_provisional=True),
    # Schwab posted a 0.05 settlement; the provisional's gross_pnl_dollars is now stale.
    "finalized": dict(exit_price=0.05, net_pnl_dollars=-374.79,
                      gross_pnl_dollars=-375.0, settlement_provisional=False,
                      provisional_net_pnl_dollars=-379.79),
}


@pytest.mark.parametrize("path", SETTLEMENTS)
def test_live_settlement_fees_are_not_counted_as_fill_cost(path):
    """Review 2026-11-20 finding 6: live settlements store net P&L; fills are gross."""
    live = _settled_live(**SETTLEMENTS[path])
    gross = round((live["exit_price"] - 3.75) * 100, 2)

    report = pair_report(DAY, [], [live], [], [])
    q = report["live"][0]

    assert q["pnl_usd"] == gross
    assert q["live_fees_in_db_pnl_usd"] == 4.79
    check = report["live_fill_check"]
    assert check["actual_pnl_usd"] == gross
    assert check["entry_fill_usd"] == -3.0 and check["exit_fill_usd"] == 0.0
    assert check["fill_cost_usd"] == -3.0  # only the entry fill, no fees
    assert "| live fees in DB P&L $ | — | 4.79 |" in render_markdown(report)


def test_live_exit_fill_pnl_is_unchanged_and_shows_no_db_fees():
    q = pair_report(DAY, [], [_trade(100_000)], [], [])["live"][0]

    assert q["pnl_usd"] == -70.0
    assert q["live_fees_in_db_pnl_usd"] == 0.0


def test_paper_rows_never_report_live_db_fees():
    paper = _trade(418, entry=1.90, exit_price=1.60, paper=True)

    p = pair_report(DAY, [paper], [], [], [], paper_commission_per_contract=1.15)["paper"][0]

    assert p["pnl_usd"] == -20.8  # fee normalization unchanged
    assert p["live_fees_in_db_pnl_usd"] is None
