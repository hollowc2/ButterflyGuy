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
        ([{"saving_usd": -1.0}] * 4, [], [], "CONTINUE", "NO_APPLICABLE_EXITS"),
        ([{"saving_usd": -1.0}] * 5, [], [], "REVERT: mean saving", "NO_APPLICABLE_EXITS"),
        ([{"saving_usd": 5.0}] * 10, [], [], "REVIEW", "NO_APPLICABLE_EXITS"),
        ([], [{"ask": 3.8}], [], "REVERT: a walk missed", "NO_APPLICABLE_EXITS"),
        ([], [], [{"late": True}], "CONTINUE", "REVERT: an exit"),
        ([], [], [{"late": False}] * 10, "CONTINUE", "REFIT"),
    ],
)
def test_verdicts_apply_the_preregistered_stop_rules(entries, missed, exits, entry, exit_):
    v = REPORT["verdicts"](entries, missed, exits)
    assert v["entry"].startswith(entry)
    assert v["exit"].startswith(exit_)


@pytest.mark.parametrize(("seconds", "expected"), [(2.8, "CONTINUE"), (60, "CONTINUE"),
                                                    (60.001, "REVERT"), (61, "REVERT")])
def test_exit_verdict_uses_unrounded_elapsed_time(seconds, expected):
    row = REPORT["exit_row"](_exit_trade(seconds))
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith(expected)


@pytest.mark.parametrize("missing", ["signal", "fill", "ladder", "inconsistent"])
def test_incomplete_exit_cannot_continue(missing):
    trade = _exit_trade(-1 if missing == "inconsistent" else 10)
    if missing == "signal":
        trade["metadata"].pop("pending_exit")
    elif missing == "fill":
        trade["exit_time"] = None
    elif missing == "ladder":
        trade["metadata"].pop("exit_ladder_steps")
    row = REPORT["exit_row"](trade)
    assert row is not None
    assert row["evidence_issues"]
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


@pytest.mark.parametrize("failed", [False, True])
def test_outstanding_and_failed_exits_are_retained(failed):
    trade = _exit_trade(0)
    pending = trade["metadata"]["pending_exit"]
    trade.update(exit_price=None, exit_time=None, exit_reason=None,
                 metadata={"pending_exit": pending})
    events = [{"event_type": "exit_order_failed", "ts": dt.datetime.fromisoformat(
        pending["signal_time"]
    ) + dt.timedelta(seconds=50), "data": {}}] if failed else []
    row = REPORT["exit_row"](trade, events)
    assert row["outcome"] == ("failed" if failed else "outstanding")
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


@pytest.mark.parametrize(("reason", "seconds", "outcome", "verdict"), [
    ("manual_close", 15, "operator_completed", "REVIEW"),
    ("manual_close", 70, "operator_completed", "REVERT"),
    ("cash_settled", 80, "cash_settled", "REVERT"),
    ("broker_reconciled_exit", 70, "recovered", "REVERT"),
    ("broker_reconciled_exit", 15, "recovered", "REVIEW"),
])
def test_alternate_exit_resolutions_are_visible(reason, seconds, outcome, verdict):
    trade = _exit_trade(seconds)
    trade["exit_reason"] = reason
    trade["metadata"].pop("exit_ladder_steps")
    if reason == "cash_settled":
        # Cash resolution is the session close, independent of posting time.
        trade["exit_time"] = dt.datetime.combine(trade["trade_date"], dt.time(16), tzinfo=ET)
        trade["metadata"]["pending_exit"]["signal_time"] = (
            trade["exit_time"] - dt.timedelta(seconds=seconds)
        ).isoformat()
    row = REPORT["exit_row"](trade)
    assert row["outcome"] == outcome
    assert row["signal_to_resolution_s"] == seconds
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith(verdict)


@pytest.mark.parametrize("seconds", [10, 90])
def test_late_evidence_takes_priority_in_a_mixed_session(seconds):
    incomplete = _exit_trade(10)
    incomplete["metadata"].pop("exit_ladder_steps")
    rows = [REPORT["exit_row"](trade) for trade in (_exit_trade(seconds), incomplete)]
    expected = "REVERT" if seconds > 60 else "REVIEW"
    assert REPORT["verdicts"]([], [], rows)["exit"].startswith(expected)


def test_cash_settlement_without_exit_signal_is_not_missing_evidence():
    trade = _trade(exit_price=0, exit_reason="cash_settled")
    assert REPORT["exit_row"](trade) is None
    assert REPORT["verdicts"]([], [], [])["exit"] == "NO_APPLICABLE_EXITS"


@pytest.mark.parametrize(("earlier", "expected"), [(50, "REVIEW"), (80, "REVERT")])
def test_historical_retry_cannot_hide_the_earlier_signal(earlier, expected):
    trade = _exit_trade(5)
    signal = dt.datetime.fromisoformat(trade["metadata"]["pending_exit"]["signal_time"])
    failed = {"event_type": "exit_order_failed", "ts": signal - dt.timedelta(seconds=earlier),
              "data": {}}
    row = REPORT["exit_row"](trade, [failed])
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith(expected)


def test_open_exit_intent_without_signal_or_ladder_is_reported():
    row = REPORT["exit_row"](_trade(), intents=[{"status": "UNKNOWN"}])
    assert row["outcome"] == "outstanding"
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


@pytest.mark.asyncio
async def test_read_only_report_joins_prior_failures_and_outstanding_intents(monkeypatch, capsys):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    late = _exit_trade(5)
    signal = dt.datetime.fromisoformat(late["metadata"]["pending_exit"]["signal_time"])
    outstanding = _trade(id=100005)
    cash = _trade(id=100006, trade_date=dt.date(2026, 12, 8),
                  exit_price=0, exit_reason="cash_settled")
    conn = MagicMock(close=AsyncMock())
    conn.fetch = AsyncMock(side_effect=[
        [late, outstanding, cash],
        [],
        [{"trade_id": str(late["id"]), "event_type": "exit_order_failed",
          "ts": signal - dt.timedelta(seconds=80), "data": "{}"}],
        [{"trade_id": outstanding["id"], "created_at": signal, "status": "UNKNOWN_ABORTED"}],
    ])
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock()
    connect = AsyncMock(return_value=conn)
    globals_ = REPORT["main"].__globals__
    monkeypatch.setitem(globals_, "connect_read_only", connect)
    monkeypatch.setitem(globals_, "load_config", lambda _path: SimpleNamespace(database=object()))

    await REPORT["main"]()

    conn.transaction.assert_called_once_with(isolation="repeatable_read", readonly=True)
    conn.close.assert_awaited_once()
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["verdicts"]["exit"].startswith("REVERT")
    assert result["no_applicable_exit_dates"] == ["2026-12-08"]
    assert [x["outcome"] for x in result["exits"]] == ["filled", "outstanding"]


def test_operator_only_signal_requires_review_without_a_bot_lateness_verdict():
    trade = _exit_trade(90)
    pending = trade["metadata"]["pending_exit"]
    trade.update(exit_reason="manual_close", metadata={"suppressed_exit_signal": pending})
    row = REPORT["exit_row"](trade)
    assert row["signal_to_resolution_s"] == 90
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


def test_conflicting_ledger_and_broker_fill_times_require_review():
    trade = _exit_trade(90)
    trade["metadata"]["broker_fill_evidence"] = {
        "executions": [{"time": (trade["exit_time"] - dt.timedelta(seconds=85)).isoformat()}],
    }
    row = REPORT["exit_row"](trade)
    assert "recorded fill time disagrees with broker executions" in row["evidence_issues"]
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


def test_restarted_operator_monitor_cannot_understate_suppressed_signal_timing():
    trade = _exit_trade(90)
    first = trade["metadata"]["pending_exit"]
    original = dt.datetime.fromisoformat(first["signal_time"])
    last = {"signal_time": (original + dt.timedelta(seconds=85)).isoformat()}
    trade.update(exit_reason="manual_close", metadata={"suppressed_exit_signal": last})
    events = [{"event_type": "manual_exit_signal_suppressed", "ts": original, "data": first}]

    row = REPORT["exit_row"](trade, events)

    assert row["signal_to_resolution_s"] == 90
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


def test_malformed_historical_signal_record_requires_review():
    trade = _exit_trade(5)
    trade["metadata"]["pending_exit"] = "malformed legacy metadata"
    row = REPORT["exit_row"](trade)
    assert "missing or invalid original signal timestamp" in row["evidence_issues"]
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


@pytest.mark.parametrize("rule", ["bid_ladder", "mid_capped_ladder"])
def test_explicit_non_pilot_rule_is_excluded_even_after_pilot_start(rule):
    trade = _exit_trade(90)
    trade["metadata"]["exit_ladder_steps"][0]["rule"] = rule
    assert REPORT["exit_row"](trade) is None


def _cash_row(*, with_opening=True, provisional=False):
    close = dt.datetime(2026, 12, 7, 16, tzinfo=ET)
    opened = dt.datetime(2026, 12, 7, 10, 0, 18, tzinfo=ET)
    signal = close - dt.timedelta(seconds=90)
    # close_trade merges metadata, preserving the opening NET_DEBIT evidence.
    meta = {"broker_fill_evidence": {
        "status": "FILLED", "order_type": "NET_DEBIT", "requested_quantity": 1,
        "filled_quantity": 1, "remaining_quantity": 0,
        "executions": [{"instruction": instruction, "price": price, "quantity": quantity,
                        "time": opened.isoformat()}
                       for instruction, price, quantity in [
                           ("BUY_TO_OPEN", 1, 1), ("SELL_TO_OPEN", 2, 2),
                           ("BUY_TO_OPEN", 6.75, 1),
                       ]],
    }} if with_opening else {}
    meta.update({
        "pending_exit": {"signal_time": signal.isoformat(), "pricing_rule": "mid_walk"},
        "exit_ladder_steps": [], "exit_signal_reason": "cash_settled",
        "settlement_source": ("provisional_final_1m_close" if provisional
                              else "schwab_expiration_transactions"),
        "settlement_spot_time": close.isoformat(),
        "settlement_processing_time": (close + dt.timedelta(hours=10)).isoformat(),
        "settlement_provisional": provisional,
        "broker_cash_settlement_evidence": (
            {"status": "PROVISIONAL", "spot_source": "schwab_final_1m_close",
             "spot_time": (close - dt.timedelta(minutes=1)).isoformat()}
            if provisional else {"status": "SETTLED", "transactions": [
                {"type": "TRADE", "time": opened.isoformat(), "net_amount": -379.79,
                 "items": [{"position_effect": "OPENING"}]},
                {"type": "RECEIVE_AND_DELIVER",
                 "time": (close + dt.timedelta(hours=10)).isoformat(),
                 "net_amount": 0, "items": [{"position_effect": "CLOSING"}]},
            ]}
        ),
    })
    return _trade(exit_price=0.0, exit_time=close, exit_reason="cash_settled", metadata=meta)


@pytest.mark.parametrize("with_opening", [True, False])
@pytest.mark.parametrize("provisional", [True, False])
def test_settlement_latency_uses_expiration_not_opening_or_posting(with_opening, provisional):
    row = REPORT["exit_row"](_cash_row(with_opening=with_opening, provisional=provisional))
    assert row["signal_to_resolution_s"] == 90
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVERT")


@pytest.mark.parametrize("wrong", ["ledger", "spot_time", "final_bar"])
def test_inconsistent_settlement_timing_is_indeterminate(wrong):
    trade = _cash_row(with_opening=False, provisional=True)
    if wrong == "ledger":
        trade["exit_time"] += dt.timedelta(minutes=1)
    elif wrong == "spot_time":
        trade["metadata"]["settlement_spot_time"] = (
            trade["exit_time"] - dt.timedelta(minutes=3)
        ).isoformat()
    else:
        trade["metadata"]["broker_cash_settlement_evidence"]["spot_time"] = (
            trade["exit_time"] - dt.timedelta(minutes=3)
        ).isoformat()
    row = REPORT["exit_row"](trade)
    assert row["signal_to_resolution_s"] is None
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


@pytest.mark.parametrize("malformed", [
    "null_step", "step_rule_list", "pending_rule_list", "string_filled",
    "canceled_intents", "invalid_quote", "malformed_execution",
])
def test_malformed_exit_evidence_requires_review_and_does_not_mask_adverse_record(malformed):
    trade = _exit_trade(4)
    meta = trade["metadata"]
    intents = []
    if malformed == "null_step":
        meta["exit_ladder_steps"] = [None]
    elif malformed == "step_rule_list":
        meta["exit_ladder_steps"][0]["rule"] = ["mid_walk"]
    elif malformed == "pending_rule_list":
        meta["pending_exit"]["pricing_rule"] = ["mid_walk"]
    elif malformed == "string_filled":
        meta["exit_ladder_steps"][0]["filled"] = "false"
    elif malformed == "canceled_intents":
        intents = [{"status": "CANCELED", "created_at": trade["exit_time"]}]
    elif malformed == "invalid_quote":
        meta["exit_ladder_steps"][0]["bid"] = ["bad quote"]
    elif malformed == "malformed_execution":
        meta["broker_fill_evidence"] = {"executions": [None]}

    malformed_row = REPORT["exit_row"](trade, intents=intents)
    assert malformed_row["evidence_issues"]
    assert REPORT["verdicts"]([], [], [malformed_row])["exit"].startswith("REVIEW")

    adverse = REPORT["exit_row"](_exit_trade(90))
    assert REPORT["verdicts"]([], [], [malformed_row, adverse])["exit"].startswith("REVERT")


def test_historical_ladder_without_intents_and_confirmed_fill_with_intents():
    trade = _exit_trade(5)
    historical = REPORT["exit_row"](trade)
    intents = [{"status": "CANCELED"}, {"status": "FILLED"}]
    current = REPORT["exit_row"](trade, intents=intents)
    assert REPORT["verdicts"]([], [], [historical, current])["exit"] == "CONTINUE"


def _closing_fill_trade(seconds=4):
    from butterfly_guy.execution.order_manager import parse_broker_fill

    trade = _exit_trade(seconds)
    time = trade["exit_time"].isoformat()
    legs = [("SELL_TO_CLOSE", 1, 1.05), ("BUY_TO_CLOSE", 2, 2), ("SELL_TO_CLOSE", 1, 5)]
    fill = parse_broker_fill({
        "status": "FILLED", "orderType": "NET_CREDIT",
        "quantity": 1, "filledQuantity": 1, "remainingQuantity": 0,
        "orderLegCollection": [
            {"legId": i, "instruction": instruction, "quantity": quantity}
            for i, (instruction, quantity, _) in enumerate(legs)
        ],
        "orderActivityCollection": [{"executionLegs": [
            {"legId": i, "quantity": quantity, "price": price, "time": time}
            for i, (_, quantity, price) in enumerate(legs)
        ]}],
    }, 1)
    trade["exit_price"] = fill.net_fill_price
    trade["metadata"]["broker_fill_evidence"] = fill.evidence
    return trade


@pytest.mark.parametrize("mutation", [
    {"status": "CANCELED"},
    {"status": "PARTIAL", "remaining_quantity": 0.5},
    {"executions": []},
    {"executions": None},
    {"requested_quantity": 2},
    {"filled_quantity": 0.5},
    {"remaining_quantity": 0.5},
    {"requested_quantity": 0, "filled_quantity": 0},
    {"filled_quantity": True},
    {"remaining_quantity": float("nan")},
    {"requested_quantity": None},
])
def test_supplied_closing_execution_fields_must_be_consistent(mutation):
    trade = _closing_fill_trade()
    trade["metadata"]["broker_fill_evidence"].update(mutation)
    row = REPORT["exit_row"](trade)

    assert row["evidence_issues"]
    assert not row["completed_ladder"]
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")
    adverse = REPORT["exit_row"](_closing_fill_trade(90))
    assert REPORT["verdicts"]([], [], [row, adverse])["exit"].startswith("REVERT")


def test_closing_execution_quantities_must_match_reported_full_fill():
    trade = _closing_fill_trade()
    trade["metadata"]["broker_fill_evidence"]["executions"][1]["quantity"] = 1
    row = REPORT["exit_row"](trade)
    assert row["evidence_issues"]
    assert REPORT["verdicts"]([], [], [row])["exit"].startswith("REVIEW")


@pytest.mark.parametrize("evidence", ["present", "absent", "null"])
def test_consistent_closing_evidence_and_historical_absence_remain_compatible(evidence):
    trade = _closing_fill_trade()
    if evidence == "absent":
        trade["metadata"].pop("broker_fill_evidence")
    elif evidence == "null":
        trade["metadata"]["broker_fill_evidence"] = None
    row = REPORT["exit_row"](trade)
    assert row["completed_ladder"]
    assert row["evidence_issues"] == []
    assert REPORT["verdicts"]([], [], [row])["exit"] == "CONTINUE"


async def _run_report(monkeypatch, capsys, trades, events):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    conn = MagicMock(close=AsyncMock())
    conn.fetch = AsyncMock(side_effect=[trades, events, [], []])
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock()
    globals_ = REPORT["main"].__globals__
    monkeypatch.setitem(globals_, "connect_read_only", AsyncMock(return_value=conn))
    monkeypatch.setitem(globals_, "load_config", lambda _path: SimpleNamespace(database=object()))

    await REPORT["main"]()

    conn.transaction.assert_called_once_with(isolation="repeatable_read", readonly=True)
    conn.close.assert_awaited_once()
    return json.loads(capsys.readouterr().out.splitlines()[-1])


@pytest.mark.parametrize("attempts", [
    [None],
    [_attempt(0), None],
    [{}],
    [{"step": 0}],
    {"step": 0},
    None,
    [_attempt(0, cap=None)],
    [_attempt(0, ask="invalid")],
    [_attempt(0, ask=float("nan"))],
    [_attempt(0, rule=["mid_walk"])],
    [_attempt(1)],
    [_attempt(0), _attempt(1, rule="ask")],
])
@pytest.mark.parametrize("source", ["trade", "exhausted"])
async def test_malformed_entry_attempts_cannot_mask_late_exit(
    monkeypatch, capsys, attempts, source,
):
    late = _exit_trade(90)
    trades, events = [late], []
    if source == "trade":
        trades.insert(0, _trade(metadata={"entry_attempts": attempts}))
    else:
        events.append({"ts": late["exit_time"], "data": {"entry_attempts": attempts}})

    result = await _run_report(monkeypatch, capsys, trades, events)

    assert result["verdicts"]["entry"].startswith("REVIEW")
    assert result["verdicts"]["exit"].startswith("REVERT")
    assert result["entry_evidence_issues"]
    assert result["entries"] == result["missed"] == []


@pytest.mark.parametrize("data", ["invalid json", "null", "[]", 42, {}])
async def test_malformed_entry_exhausted_data_cannot_mask_late_exit(monkeypatch, capsys, data):
    late = _exit_trade(90)
    result = await _run_report(
        monkeypatch, capsys, [late], [{"ts": late["exit_time"], "data": data}],
    )
    assert result["verdicts"]["entry"].startswith("REVIEW")
    assert result["verdicts"]["exit"].startswith("REVERT")
    assert result["entry_evidence_issues"]


@pytest.mark.parametrize("adverse", ["miss", "mean"])
async def test_malformed_entry_records_cannot_mask_valid_entry_revert(monkeypatch, capsys, adverse):
    late = _exit_trade(90)
    trades = [_trade(metadata={"entry_attempts": [None]}), late]
    events = [{"ts": late["exit_time"], "data": "invalid json"}]
    if adverse == "miss":
        events.append({"ts": late["exit_time"], "data": {"entry_attempts": [_attempt(0)]}})
    else:
        trades.extend(
            _trade(id=200000 + i, entry_price=3.95, metadata={"entry_attempts": [_attempt(0)]})
            for i in range(5)
        )

    result = await _run_report(monkeypatch, capsys, trades, events)

    assert result["verdicts"]["entry"].startswith("REVERT")
    assert result["verdicts"]["exit"].startswith("REVERT")
    assert len(result["entry_evidence_issues"]) == 2
    assert len(result["missed"]) == (1 if adverse == "miss" else 0)
    assert len(result["entries"]) == (5 if adverse == "mean" else 0)


@pytest.mark.parametrize("fill", [None, "invalid", float("inf"), True])
def test_invalid_walk_entry_fill_requires_review(fill):
    row = REPORT["entry_row"](_trade(entry_price=fill, metadata={"entry_attempts": [_attempt(0)]}))
    assert row["evidence_issues"]
    assert REPORT["verdicts"]([row], [], [])["entry"].startswith("REVIEW")


async def test_historical_entry_data_remains_compatible(monkeypatch, capsys):
    timely = _exit_trade(4)
    trades = [
        _trade(metadata=None, exit_reason="manual_close"),
        _trade(metadata={"entry_attempts": [_attempt(0, rule="ask")]}, exit_reason="manual_close"),
        timely,
    ]
    events = [
        {"ts": timely["exit_time"], "data": '{"direction": "PUT"}'},
        {"ts": timely["exit_time"], "data": {"entry_attempts": []}},
        {"ts": timely["exit_time"], "data": {"entry_attempts": [_attempt(0, rule="ask")]}},
    ]
    result = await _run_report(monkeypatch, capsys, trades, events)
    assert result["verdicts"]["entry"] == result["verdicts"]["exit"] == "CONTINUE"
    assert result["entry_evidence_issues"] == []
