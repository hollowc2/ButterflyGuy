"""Offline reproduction of the December 1 gross-versus-cash reporting gap."""

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from butterfly_guy.core.config import ProfitManagementSettings
from butterfly_guy.position.position_manager import PositionState
from butterfly_guy.position.state_machine import ProfitStateMachine
from butterfly_guy.reports.spx_paired import (
    intent_execution_details,
    intent_order_marks,
    pair_report,
    render_markdown,
)
from butterfly_guy.reports.trade_accounting import posted_trade_accounting, trade_accounting
from butterfly_guy.strategy.butterfly_builder import vix_target_center
from butterfly_guy.strategy.width_selection import select_cross_width_candidate
from tools.report_spx_live_test import cash_reconciliation


def evidence():
    return json.loads(Path("tests/fixtures/execution/spx_live_20261201.json").read_text())


def live_trade():
    trade = evidence()["trades"][0]
    for key in ("entry_time", "exit_time"):
        trade[key] = dt.datetime.fromisoformat(trade[key])
    return trade


def test_posted_broker_cash_reconciles_without_changing_the_gross_ledger():
    trade = live_trade()
    original = json.dumps(trade, default=str, sort_keys=True)
    cash = posted_trade_accounting(evidence()["transactions"], trade)
    assert cash == dict(gross_pnl_usd=-205.0, actual_fees_usd=9.22,
                        net_pnl_usd=-214.22, fee_status="confirmed")
    assert json.dumps(trade, default=str, sort_keys=True) == original
    trade["metadata"]["broker_cash_pnl"] = cash
    rows = [{**i, "observations": i["candidate_snapshot"]["execution_observations"]}
            for i in evidence()["intents"]]
    trade["intent_order_marks"] = intent_order_marks(rows)
    trade["intent_execution_details"] = intent_execution_details(rows)
    report = pair_report(dt.date(2026, 12, 1), [], [trade], [], [])
    live = report["live"][0]
    assert live["pnl_usd"] == -205.0
    assert live["actual_fees_usd"] == 9.22
    assert live["net_pnl_usd"] == -214.22
    assert live["execution_timing"]["ENTRY"]["broker_working_s"] == 1.0
    assert live["execution_timing"]["EXIT"]["broker_working_s"] == 12.0
    assert report["live_fill_check"]["fill_cost_usd"] == 14.0  # a timing benchmark
    markdown = render_markdown(report)
    assert "execution-time NBBO" in markdown
    assert "posted broker fees $ | — | 9.22" in markdown
    assert "-214.22" in markdown


def test_evidence_export_adds_a_cash_summary_without_rewriting_raw_rows():
    captured = evidence()
    raw = json.dumps(captured, sort_keys=True)
    assert cash_reconciliation(captured["trades"], captured["transactions"]) == [{
        "trade_id": 100001, "gross_pnl_usd": -205.0, "actual_fees_usd": 9.22,
        "net_pnl_usd": -214.22, "fee_status": "confirmed",
    }]
    assert json.dumps(captured, sort_keys=True) == raw


@pytest.mark.parametrize("mutate,expected", [
    (lambda tx: tx.pop(), "pending"),
    (lambda tx: tx.extend(tx[:1]), "unavailable"),
    (lambda tx: tx[0].pop("netAmount"), "unavailable"),
    (lambda tx: tx[0].update(netAmount=float("nan")), "unavailable"),
    (lambda tx: tx[0].update(netAmount=999.0), "unavailable"),
    (lambda tx: tx[0].update(status="PENDING"), "pending"),
    (lambda tx: tx[0].update(time="2026-12-02T15:09:38+00:00"), "pending"),
    (lambda tx: tx[0].update(transferItems=tx[0]["transferItems"][3:]), "pending"),
])
def test_incomplete_or_conflicting_cash_never_becomes_actual_zero(mutate, expected):
    tx = evidence()["transactions"]
    mutate(tx)
    cash = posted_trade_accounting(tx, live_trade())
    assert cash["fee_status"] == expected
    assert cash["actual_fees_usd"] is None and cash["net_pnl_usd"] is None


def _without_fee_items(tx):
    import copy
    tx = copy.deepcopy(tx)
    tx["transferItems"] = [i for i in tx["transferItems"] if not i.get("feeType")]
    tx["netAmount"] = sum(i["cost"] for i in tx["transferItems"])
    return tx


@pytest.mark.parametrize("effect,amount", [("OPENING", 1.0), ("OPENING", -1.0),
                                           ("CLOSING", -1.0)])
def test_fee_less_activity_on_a_used_leg_is_never_confirmed(effect, amount):
    # A distinct same-day VALID transaction without fee items still touches this
    # fly's legs; skipping it would confirm $9.22 fees despite shared-leg activity.
    transactions = evidence()["transactions"]
    extra = _without_fee_items(transactions[3])  # lower leg, already fully used
    extra["transferItems"][0].update(positionEffect=effect, amount=amount,
                                     cost=-534.0 * amount)
    extra["netAmount"] = -534.0 * amount
    cash = posted_trade_accounting([*transactions, extra], live_trade())
    assert cash["fee_status"] == "unavailable"
    assert cash["actual_fees_usd"] is None and cash["net_pnl_usd"] is None


def test_complete_legs_with_a_fee_less_transaction_stay_pending():
    transactions = evidence()["transactions"]
    transactions[0] = _without_fee_items(transactions[0])
    cash = posted_trade_accounting(transactions, live_trade())
    assert cash["fee_status"] == "pending"
    assert cash["actual_fees_usd"] is None and cash["net_pnl_usd"] is None


def test_fee_less_transaction_with_contradictory_fill_cash_is_unavailable():
    transactions = evidence()["transactions"]
    transactions[0] = _without_fee_items(transactions[0])
    transactions[0]["transferItems"][0]["cost"] = 260.0
    assert posted_trade_accounting(transactions, live_trade())["fee_status"] == "unavailable"


def test_explicit_posted_zero_fees_can_be_confirmed():
    transactions = evidence()["transactions"]
    for tx in transactions:
        for item in tx["transferItems"]:
            if item.get("feeType"):
                item.update(cost=0, amount=0)
        tx["netAmount"] = sum(i["cost"] for i in tx["transferItems"])
    cash = posted_trade_accounting(transactions, live_trade())
    assert cash["fee_status"] == "confirmed" and cash["actual_fees_usd"] == 0
    assert cash["net_pnl_usd"] == -205


def test_unrelated_account_activity_is_ignored_but_mixed_cash_is_not_allocated():
    transactions = evidence()["transactions"]
    unrelated = {**transactions[0], "transferItems": [
        {"instrument": {"symbol": "OTHER", "assetType": "OPTION"}, "amount": -1,
         "positionEffect": "CLOSING", "cost": 100},
    ]}
    assert posted_trade_accounting([*transactions, unrelated], live_trade())["fee_status"] \
        == "confirmed"
    transactions[0]["transferItems"].extend(unrelated["transferItems"])
    assert posted_trade_accounting(transactions, live_trade())["fee_status"] == "unavailable"


def test_opposite_direction_activity_cannot_be_netted_into_the_same_fly():
    transactions = evidence()["transactions"]
    # Equal and opposite unrelated openings leave aggregate quantity/cash unchanged.
    # They must still prevent confirmed attribution of this trade's fees.
    import copy
    extra = copy.deepcopy(transactions[0])
    extra["transferItems"][-1]["positionEffect"] = "OPENING"
    for item in extra["transferItems"]:
        if item.get("feeType"):
            item.update(cost=0, amount=0)
    extra["netAmount"] = sum(item["cost"] for item in extra["transferItems"])
    reverse = copy.deepcopy(extra)
    for item in reverse["transferItems"]:
        item["cost"] = -item["cost"]
        item["amount"] = -item["amount"]
    reverse["netAmount"] = -reverse["netAmount"]
    assert posted_trade_accounting([extra, reverse, *transactions], live_trade())["fee_status"] \
        == "unavailable"


def test_quantities_scale_cash_once():
    transactions, trade = evidence()["transactions"], live_trade()
    trade["quantity"] = 2
    for tx in transactions:
        tx["netAmount"] *= 2
        for item in tx["transferItems"]:
            item["amount"] *= 2
            item["cost"] *= 2
    assert posted_trade_accounting(transactions, trade) == dict(
        gross_pnl_usd=-410.0, actual_fees_usd=18.44, net_pnl_usd=-428.44,
        fee_status="confirmed",
    )


def test_paper_and_settlement_pnl_never_pay_fees_twice():
    trade = live_trade()
    trade["metadata"]["paper_fill_model"] = "mark_v1"
    cash = posted_trade_accounting(evidence()["transactions"], trade)
    assert cash["fee_status"] == "modeled_in_fills"
    assert cash["actual_fees_usd"] is None and cash["net_pnl_usd"] == -205
    del trade["metadata"]["paper_fill_model"]
    trade.update(exit_reason="cash_settled", pnl=-2.1422)
    cash = posted_trade_accounting(evidence()["transactions"], trade)
    assert cash["net_pnl_usd"] == -214.22 and cash["actual_fees_usd"] == 9.22
    trade["metadata"]["settlement_provisional"] = True
    assert trade_accounting(trade)["fee_status"] == "provisional"
    assert trade_accounting(trade)["actual_fees_usd"] is None


def test_intraday_live_report_does_not_imply_zero_actual_fees():
    report = pair_report(dt.date(2026, 12, 1), [], [live_trade()], [], [])
    live = report["live"][0]
    assert live["pnl_usd"] == -205.0  # documented gross comparison stays intact
    assert live["actual_fees_usd"] is None
    assert live["net_pnl_usd"] is None
    assert live["fee_status"] == "pending"


def test_corrected_fill_cannot_leave_unknown_cash_labeled_confirmed():
    trade = live_trade()
    trade["metadata"]["broker_cash_pnl"] = posted_trade_accounting(
        evidence()["transactions"], trade,
    )
    trade["exit_price"] = 1.75
    cash = trade_accounting(trade)
    assert cash["gross_pnl_usd"] == -210
    assert cash["fee_status"] == "stale"
    assert cash["actual_fees_usd"] is None and cash["net_pnl_usd"] is None


def test_comparison_exposes_the_captured_snapshot_signal_mismatch():
    report = pair_report(dt.date(2026, 12, 1), [], [live_trade()], [], [])
    flags = "\n".join(report["flags"])
    assert "entry snapshot" in flags and "7470" in flags and "7465" in flags
    assert "exit snapshot" in flags and "24.76" in flags
    assert "same live peak" in flags
    live = report["live"][0]
    assert live["exit_signal_time_pt"] == "07:09:24.7"
    assert live["exit_signal_to_fill_s"] == 13.2361
    assert live["exit_signal_to_fill_uncertainty_s"] == 1.0
    assert live["exit_fill_time_basis"] == "broker timestamp (~±1 s)"


def test_captured_entry_shortlists_reproduce_different_centers_with_the_real_ranker():
    """Shortlist reproduction; the raw entry chains are not in this capture."""
    meta = live_trade()["metadata"]
    parity = meta["selection_parity"]
    for side, center in (("live", 7465), ("db", 7470)):
        shortlist = [SimpleNamespace(
            wing_width=c["width"], center_strike=c["center"], reward_risk=c["reward_risk"],
            cost=c["cost"], distance_from_spot=abs(c["center"] - parity[f"{side}_spot"]),
        ) for c in parity[f"{side}_per_width"]]
        selected = select_cross_width_candidate(shortlist)
        assert selected.wing_width == 40 and selected.center_strike == center
        # The VIX anchor did not move a strike. Quote-dependent ranking did.
        assert vix_target_center(meta["vix"], parity[f"{side}_spot"], "CALL", 40,
                                 sigma_fraction=.75) == 7465


def test_actual_instrument_monitor_path_reproduces_signal_but_minute_path_does_not():
    captured = json.loads(Path("tests/fixtures/execution/spx_live_20261201_paths.json").read_text())
    settings = ProfitManagementSettings.model_validate(
        yaml.safe_load(Path("configs/config.yaml").read_text())["profit_management"]
    )
    entry_time = live_trade()["entry_time"]

    def replay(rows):
        machine = ProfitStateMachine(settings)
        peak = 3.85
        for ts, lower, center, upper in rows:
            timestamp = dt.datetime.fromisoformat(ts)
            if timestamp < entry_time:
                continue  # the 15:00:00 snapshot predates the actual position
            mark = round(lower - 2 * center + upper, 4)
            peak = max(peak, mark)
            pos = PositionState(
                entry_price=3.85, current_value=mark, peak_value=peak, pnl=mark - 3.85,
                drawdown_from_peak=(peak - mark) / peak, time_regime="morning",
                minutes_to_close=350, minutes_since_open=39,
            )
            signal = machine.evaluate(pos)
            if signal:
                return timestamp, mark, peak, signal.reason
        return None, mark, peak, None

    assert len(captured["monitoring"]) == 191
    assert replay(captured["monitoring"]) == (
        dt.datetime(2026, 12, 1, 15, 9, 24, 763410, tzinfo=dt.timezone.utc),
        1.60, 4.10, "drawdown_morning",
    )
    assert replay(captured["minute"]) == (None, 1.90, 3.85, None)
