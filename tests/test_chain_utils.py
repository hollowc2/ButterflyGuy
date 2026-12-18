"""Live parsing and DB replay pick the PM-settled contract when a strike lists several."""

from __future__ import annotations

import datetime as dt
from typing import Any
from unittest.mock import MagicMock

import pytest

from butterfly_guy.core.config import AppConfig
from butterfly_guy.data.chain_utils import iter_chain_options, select_pm_settled_rows
from butterfly_guy.data.collector import OptionChainCollector
from butterfly_guy.data.db_chain_quotes import rows_to_option_quotes

EXPIRATION = dt.date(2026, 9, 18)
SNAP_1 = dt.datetime(2026, 9, 18, 14, 0, tzinfo=dt.timezone.utc)
SNAP_2 = dt.datetime(2026, 9, 18, 14, 1, tzinfo=dt.timezone.utc)


def _chain(call_options: list[dict[str, Any]]) -> dict[str, Any]:
    return {"callExpDateMap": {"2026-09-18:0": {"6600.0": call_options}}}


def _symbols(chain: dict[str, Any]) -> list[str]:
    return [opt["symbol"] for _, _, opt in iter_chain_options(chain, EXPIRATION)]


def test_single_pm_contract_is_yielded_unchanged() -> None:
    assert _symbols(_chain([{"symbol": "SPXW  260918C06600000"}])) == [
        "SPXW  260918C06600000"
    ]


def test_single_am_contract_is_rejected() -> None:
    assert _symbols(_chain([{"symbol": "SPX   260918C06600000"}])) == []


def test_spx_and_spxw_at_one_strike_yields_spxw() -> None:
    chain = _chain(
        [{"symbol": "SPX   260918C06600000"}, {"symbol": "SPXW  260918C06600000"}]
    )
    assert _symbols(chain) == ["SPXW  260918C06600000"]


def test_ndx_and_ndxp_at_one_strike_yields_ndxp() -> None:
    chain = _chain(
        [{"symbol": "NDXP  260918C06600000"}, {"symbol": "NDX   260918C06600000"}]
    )
    assert _symbols(chain) == ["NDXP  260918C06600000"]


def test_settlement_type_is_used_when_symbol_is_missing() -> None:
    chain = _chain(
        [
            {"settlementType": "A", "bid": 1.0},
            {"settlementType": "P", "bid": 2.0},
        ]
    )
    opts = [opt for _, _, opt in iter_chain_options(chain, EXPIRATION)]
    assert opts == [{"settlementType": "P", "bid": 2.0}]


def test_duplicates_with_no_pm_settled_contract_are_skipped() -> None:
    chain = _chain(
        [{"symbol": "SPX   260918C06600000"}, {"symbol": "SPX   260918C06600000"}]
    )
    assert _symbols(chain) == []


def test_duplicates_with_two_pm_settled_contracts_are_skipped() -> None:
    chain = _chain(
        [{"symbol": "SPXW  260918C06600000"}, {"symbol": "SPXW  260918C06600000"}]
    )
    assert _symbols(chain) == []


def _row(symbol: str, *, strike: float = 6600.0, option_type: str = "CALL",
         snapshot_time: dt.datetime = SNAP_1, bid: float = 1.0) -> dict[str, Any]:
    return {
        "snapshot_time": snapshot_time,
        "strike": strike,
        "option_type": option_type,
        "symbol": symbol,
        "bid": bid,
        "ask": bid + 0.2,
        "mark": bid + 0.1,
    }


def test_snapshot_rows_keep_only_the_pm_settled_contract_per_strike() -> None:
    rows = [
        _row("SPX   260918C06600000", bid=9.0),
        _row("SPXW  260918C06600000"),
        _row("SPX   260918P06600000", option_type="PUT", bid=9.0),
        _row("SPXW  260918P06600000", option_type="PUT"),
        _row("SPXW  260918C06605000", strike=6605.0),
    ]
    assert [row["symbol"] for row in select_pm_settled_rows(rows)] == [
        "SPXW  260918C06600000",
        "SPXW  260918P06600000",
        "SPXW  260918C06605000",
    ]


def test_snapshot_rows_are_grouped_per_snapshot_time() -> None:
    rows = [
        _row("SPXW  260918C06600000", snapshot_time=SNAP_1),
        _row("SPXW  260918C06600000", snapshot_time=SNAP_2),
    ]
    assert select_pm_settled_rows(rows) == rows


def test_ambiguous_snapshot_rows_are_dropped() -> None:
    rows = [_row("SPX   260918C06600000"), _row("SPX   260918C06600000")]
    assert select_pm_settled_rows(rows) == []


def test_custom_key_fields_group_rows() -> None:
    rows = [
        {**_row("SPX   260918C06600000"), "label": "entry"},
        {**_row("SPXW  260918C06600000"), "label": "entry"},
        {**_row("SPXW  260918C06600000"), "label": "exit"},
    ]
    selected = select_pm_settled_rows(rows, ("label", "strike", "option_type"))
    assert [(row["label"], row["symbol"]) for row in selected] == [
        ("entry", "SPXW  260918C06600000"),
        ("exit", "SPXW  260918C06600000"),
    ]


def test_rows_to_option_quotes_uses_the_pm_settled_contract() -> None:
    rows = [
        {k: v for k, v in _row("SPX   260918C06600000", bid=9.0).items() if k != "snapshot_time"},
        {k: v for k, v in _row("SPXW  260918C06600000").items() if k != "snapshot_time"},
    ]
    quotes = rows_to_option_quotes(rows, underlying="SPX", expiration=EXPIRATION)
    assert [(q.symbol, q.bid) for q in quotes] == [("SPXW  260918C06600000", 1.0)]


@pytest.mark.parametrize(
    ("symbol", "expected_symbols"),
    [
        pytest.param("SPXW  261218C07180000", ["SPXW  261218C07180000"], id="matching_occ"),
        pytest.param("SPXW  261221C07180000", [], id="wrong_occ_expiration"),
        pytest.param("SPXW  261218P07180000", [], id="wrong_occ_side"),
    ],
)
@pytest.mark.parametrize("strip_row_expiration", [False, True], ids=["with_row_exp", "query_exp"])
def test_live_parser_and_db_replay_agree_on_occ_expiration_and_side(
    symbol: str,
    expected_symbols: list[str],
    strip_row_expiration: bool,
) -> None:
    """Raw collection keeps the row; live parsing and DB replay agree on keeping/rejecting it."""
    expiration = dt.date(2026, 12, 18)
    snapshot_time = dt.datetime(2026, 12, 18, 15, 0, tzinfo=dt.timezone.utc)
    chain = {
        "callExpDateMap": {
            "2026-12-18:0": {
                "7180.0": [{"symbol": symbol, "bid": 1.00, "ask": 1.20, "mark": 1.10}]
            }
        }
    }
    collector = OptionChainCollector(
        config=AppConfig(),
        schwab=MagicMock(),
        chain_queries=MagicMock(),
        spot_queries=MagicMock(),
    )

    raw_rows = collector._parse_chain_response(chain, snapshot_time, expiration, spot_price=7180.0)
    assert [row["symbol"] for row in raw_rows] == [symbol]

    replay_rows = [
        {k: v for k, v in row.items() if not (strip_row_expiration and k == "expiration")}
        for row in raw_rows
    ]
    live_symbols = [opt["symbol"] for _, _, opt in iter_chain_options(chain, expiration)]
    replayed_quotes = rows_to_option_quotes(replay_rows, underlying="SPX", expiration=expiration)

    assert live_symbols == expected_symbols
    assert [q.symbol for q in replayed_quotes] == expected_symbols
    if expected_symbols:
        assert [(q.expiration, q.option_type) for q in replayed_quotes] == [(expiration, "CALL")]


def test_select_pm_settled_rows_validates_per_row_expiration_and_side() -> None:
    rows = [
        {**_row("SPXW  261218C06600000"), "expiration": dt.date(2026, 12, 18)},
        {**_row("SPXW  261221C06605000", strike=6605.0), "expiration": dt.date(2026, 12, 18)},
        {**_row("SPXW  261218P06610000", strike=6610.0), "expiration": dt.date(2026, 12, 18)},
        {**_row("SPXW  261221C06615000", strike=6615.0), "expiration": dt.date(2026, 12, 21)},
    ]
    selected = select_pm_settled_rows(rows, ("expiration", "strike", "option_type"))
    assert [row["symbol"] for row in selected] == [
        "SPXW  261218C06600000",
        "SPXW  261221C06615000",
    ]


def test_select_pm_settled_rows_rejects_wrong_side_even_without_expiration() -> None:
    rows = [
        _row("SPXW  260918C06600000", strike=6600.0, option_type="CALL"),
        _row("SPXW  260918P06605000", strike=6605.0, option_type="CALL"),
    ]
    assert [row["symbol"] for row in select_pm_settled_rows(rows)] == ["SPXW  260918C06600000"]
