import pytest

from butterfly_guy.research.entry import load_spx_config
from tools.spx_vix_shadow import evaluate_path, quote_path


def test_collector_composite_preserves_missing_legs():
    rows = [
        {"snapshot_time": "2026-12-10T15:01:00+00:00", "strike": strike,
         "bid": bid, "ask": ask, "mark": (bid + ask) / 2}
        for strike, bid, ask in [(7130, 0.8, 1.0), (7160, 1.8, 2.0), (7190, 5.4, 5.6)]
    ]
    rows.append({**rows[0], "snapshot_time": "2026-12-10T15:02:00+00:00"})

    quoted, missing = quote_path(rows, [7130, 7160, 7190])

    assert quoted == {"timestamp": "2026-12-10T15:01:00+00:00",
                      "bid": 2.2, "ask": 3.0, "mark": 2.6}
    assert missing["bid"] is None and missing["ask"] is None and missing["mark"] is None
    with pytest.raises(ValueError, match="Duplicate strike"):
        quote_path([rows[0], *rows], [7130, 7160, 7190])


def test_shadow_does_not_book_a_debit_to_close_at_a_negative_natural_bid():
    cfg = load_spx_config()
    evidence = {
        "date": "2026-12-10", "scan_time": "2026-12-10T15:00:17+00:00",
        "market_close": "2026-12-10T16:00:00-05:00",
        "fee_per_contract": cfg.execution.paper_commission_per_contract,
        "profit_management": cfg.profit_management.model_dump(mode="json"),
    }
    path = [
        {"timestamp": "2026-12-10T15:01:00+00:00", "bid": 2.2, "ask": 3.0, "mark": 2.6},
        {"timestamp": "2026-12-10T15:02:00+00:00", "bid": 3.0, "ask": 3.8, "mark": 3.4},
        {"timestamp": "2026-12-10T15:03:00+00:00", "bid": -1.3, "ask": 2.3, "mark": 0.5},
    ]

    result = evaluate_path(path, evidence, 3.0)

    assert result["status"] == "natural_bid_below_minimum_credit"
    assert result["exit_reason"] == "drawdown_morning"
    assert "modeled_net_usd" not in result
    assert evaluate_path(path, evidence, 2.95)["status"] == "first_natural_ask_outside_cap"
