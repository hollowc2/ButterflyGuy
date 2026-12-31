"""Unit tests for the SPX Butterfly Fly-Surface calculation engine."""

from __future__ import annotations

import datetime as dt
import json
import math
import time
from unittest.mock import patch

import pytest

from butterfly_guy.core.config import (
    AppConfig,
    EntrySettings,
    StrategySettings,
    VixWidthBucket,
)
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.data.schemas import OptionQuote
from butterfly_guy.heatmap.models import DEFAULT_WIDTHS, ChainSnapshot
from butterfly_guy.heatmap.surface import (
    MIN_T_YEARS,
    _extract_occ_root,
    _time_to_expiry_years,
    compute_fly_surface,
    format_tos_order,
)
from butterfly_guy.quant_engine.black_scholes import (
    bs_call_price,
    bs_delta,
    bs_gamma,
    bs_put_price,
    bs_theta,
    bs_vega,
)
from butterfly_guy.strategy.butterfly_builder import vix_expected_move


def _make_quote(
    strike: float,
    option_type: str,
    bid: float,
    ask: float,
    *,
    mark: float | None = None,
    iv: float = 0.0,
    delta: float = 0.0,
    gamma: float = 0.0,
    theta: float = 0.0,
    vega: float = 0.0,
    expiration: dt.date = dt.date(2026, 12, 30),
    underlying: str = "SPX",
) -> OptionQuote:
    computed_mark = (bid + ask) / 2.0 if mark is None else mark
    return OptionQuote(
        symbol=f"{underlying}_{expiration:%y%m%d}{'C' if option_type == 'CALL' else 'P'}{strike:g}",
        underlying=underlying,
        expiration=expiration,
        strike=strike,
        option_type=option_type,  # type: ignore[arg-type]
        bid=bid,
        ask=ask,
        mark=computed_mark,
        iv=iv,
        delta=delta,
        gamma=gamma,
        theta=theta,
        vega=vega,
    )


def _bs_chain_quotes(
    spot: float,
    strikes: list[float],
    sigma: float,
    t_years: float,
    r: float = 0.045,
    *,
    iv_value: float | None = None,
    spread_width: float = 0.20,
    expiration: dt.date = dt.date(2026, 12, 30),
) -> list[OptionQuote]:
    quotes: list[OptionQuote] = []
    iv_out = sigma if iv_value is None else iv_value
    for k in strikes:
        c_mid = bs_call_price(spot, k, t_years, r, sigma)
        p_mid = bs_put_price(spot, k, t_years, r, sigma)
        c_bid = max(0.0, c_mid - spread_width / 2.0)
        c_ask = c_bid + spread_width
        p_bid = max(0.0, p_mid - spread_width / 2.0)
        p_ask = p_bid + spread_width
        quotes.append(
            _make_quote(
                k,
                "CALL",
                c_bid,
                c_ask,
                mark=c_mid,
                iv=iv_out,
                expiration=expiration,
            )
        )
        quotes.append(
            _make_quote(
                k,
                "PUT",
                p_bid,
                p_ask,
                mark=p_mid,
                iv=iv_out,
                expiration=expiration,
            )
        )
    return quotes


def _snapshot(
    quotes: list[OptionQuote],
    *,
    spot: float = 6000.0,
    vix: float | None = 16.0,
    open_spot: float | None = 5990.0,
    expiration: dt.date = dt.date(2026, 12, 30),
    ts_et: dt.datetime | None = None,
) -> ChainSnapshot:
    if ts_et is None:
        ts_et = dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN)
    return ChainSnapshot(
        source="test",
        underlying="SPX",
        session_date=expiration,
        expiration=expiration,
        timestamp=ts_et,
        spot=spot,
        vix=vix,
        open_spot=open_spot,
        quotes=quotes,
    )


def test_format_tos_order() -> None:
    order = format_tos_order(
        "SPX",
        dt.date(2026, 12, 30),
        7380.0,
        7415.0,
        7450.0,
        "CALL",
        8.03,
    )
    assert order == "BUY +1 BUTTERFLY SPX 100 30 DEC 26 7380/7415/7450 CALL @8.03 LMT"

    frac = format_tos_order(
        "xsp",
        dt.date(2026, 1, 5),
        598.5,
        600.0,
        601.5,
        "PUT",
        0.15,
        qty=2,
    )
    assert frac == "BUY +2 BUTTERFLY XSP 100 5 JAN 26 598.5/600/601.5 PUT @0.15 LMT"


def test_exact_cell_metrics_and_greeks_signs() -> None:
    # Hand-constructed CALL fly: 5990 / 6000 / 6010 (width=10)
    # lower: bid=15.0, ask=15.4, mark=15.2
    # center: bid=9.0, ask=9.4, mark=9.2
    # upper: bid=4.0, ask=4.4, mark=4.2
    # debit = 15.2 - 2*9.2 + 4.2 = 1.0
    # ask = 15.4 + 4.4 - 2*9.0 = 1.8
    # bid = 15.0 + 4.0 - 2*9.4 = 0.2
    # spread = 1.6
    # max_profit = (10 - 1) * 100 = 900.0
    # risk = 100.0
    # rr = 9.0
    quotes = [
        _make_quote(5990.0, "CALL", 15.0, 15.4, mark=15.2, iv=0.18),
        _make_quote(6000.0, "CALL", 9.0, 9.4, mark=9.2, iv=0.18),
        _make_quote(6010.0, "CALL", 4.0, 4.4, mark=4.2, iv=0.18),
    ]
    snap = _snapshot(quotes, spot=6000.0, vix=16.0)
    payload = compute_fly_surface(
        snap,
        widths=(10,),
        strike_range=20.0,
        include_bg_overlay=False,
    )

    cell = payload.calls["10"]["6000"]
    assert cell["lower"] == 5990.0
    assert cell["center"] == 6000.0
    assert cell["upper"] == 6010.0
    assert cell["debit"] == pytest.approx(1.0, abs=1e-4)
    assert cell["ask"] == pytest.approx(1.8, abs=1e-4)
    assert cell["bid"] == pytest.approx(0.2, abs=1e-4)
    assert cell["spread"] == pytest.approx(1.6, abs=1e-4)
    assert cell["pct_width"] == pytest.approx(10.0, abs=1e-2)
    assert cell["max_profit"] == pytest.approx(900.0, abs=1e-2)
    assert cell["risk"] == pytest.approx(100.0, abs=1e-2)
    assert cell["rr"] == pytest.approx(9.0, abs=1e-2)
    assert cell["lower_be"] == pytest.approx(5991.0, abs=1e-2)
    assert cell["upper_be"] == pytest.approx(6009.0, abs=1e-2)
    assert cell["is_ten_pct_rule"] is True
    assert cell["iv"] == pytest.approx(18.0, abs=1e-2)
    assert cell["tos_order"] == "BUY +1 BUTTERFLY SPX 100 30 DEC 26 5990/6000/6010 CALL @1.00 LMT"

    # ATM butterfly: short 2x center option -> negative gamma, positive theta.
    assert cell["gamma"] < 0.0
    assert cell["theta"] > 0.0

    # Payload metadata checks.
    assert payload.atm_strike == 6000.0
    assert payload.spot_change == pytest.approx(10.0)
    assert payload.xsp_approx == pytest.approx(600.0)
    expected_em = vix_expected_move(16.0, 6000.0)
    assert payload.expected_move_1s == pytest.approx(expected_em, abs=0.01)
    assert payload.sigma_low == pytest.approx(6000.0 - expected_em, abs=0.02)
    assert payload.sigma_high == pytest.approx(6000.0 + expected_em, abs=0.02)

    json.dumps(payload.to_dict(), allow_nan=False)


def test_reuses_quote_greeks_when_present() -> None:
    quotes = [
        _make_quote(
            5990.0, "CALL", 12.0, 12.2, iv=0.15, delta=0.6, gamma=0.01, theta=-2.0, vega=0.5
        ),
        _make_quote(
            6000.0, "CALL", 7.0, 7.2, iv=0.15, delta=0.5, gamma=0.03, theta=-4.0, vega=0.9
        ),
        _make_quote(
            6010.0, "CALL", 3.0, 3.2, iv=0.15, delta=0.35, gamma=0.015, theta=-2.5, vega=0.6
        ),
    ]
    payload = compute_fly_surface(
        _snapshot(quotes),
        widths=(10,),
        strike_range=20.0,
        include_bg_overlay=False,
    )
    cell = payload.calls["10"]["6000"]
    assert cell["delta"] == pytest.approx(0.6 - 1.0 + 0.35, abs=1e-6)
    assert cell["gamma"] == pytest.approx(0.01 - 0.06 + 0.015, abs=1e-6)
    assert cell["theta"] == pytest.approx(-2.0 + 8.0 - 2.5, abs=1e-6)
    assert cell["vega"] == pytest.approx(0.5 - 1.8 + 0.6, abs=1e-6)


def test_iv_unit_normalization_percent_vs_decimal() -> None:
    strikes = [5990.0, 6000.0, 6010.0]
    snap_pct = _snapshot(_bs_chain_quotes(6000.0, strikes, 0.6034, 0.01, iv_value=60.34))
    snap_dec = _snapshot(_bs_chain_quotes(6000.0, strikes, 0.6034, 0.01, iv_value=0.6034))

    p_pct = compute_fly_surface(snap_pct, widths=(10,), strike_range=20.0, include_bg_overlay=False)
    p_dec = compute_fly_surface(snap_dec, widths=(10,), strike_range=20.0, include_bg_overlay=False)

    c_pct = p_pct.calls["10"]["6000"]
    c_dec = p_dec.calls["10"]["6000"]
    assert c_pct["iv"] == pytest.approx(60.34, abs=0.01)
    assert c_dec["iv"] == pytest.approx(60.34, abs=0.01)
    assert c_pct["gamma"] == pytest.approx(c_dec["gamma"], abs=1e-6)
    assert c_pct["theta"] == pytest.approx(c_dec["theta"], abs=1e-6)
    assert c_pct["delta"] == pytest.approx(c_dec["delta"], abs=1e-6)
    assert c_pct["vega"] == pytest.approx(c_dec["vega"], abs=1e-6)


def test_zero_and_negative_debit_safety_and_strict_json() -> None:
    quotes = [
        # Zero debit: 10 - 2*6 + 2 = 0
        _make_quote(5990.0, "CALL", 9.9, 10.1, mark=10.0, iv=0.15),
        _make_quote(6000.0, "CALL", 5.9, 6.1, mark=6.0, iv=0.15),
        _make_quote(6010.0, "CALL", 1.9, 2.1, mark=2.0, iv=0.15),
        # Negative debit at 6005: 8 - 2*6 + 3 = -1
        _make_quote(5995.0, "CALL", 7.9, 8.1, mark=8.0, iv=0.15),
        _make_quote(6005.0, "CALL", 5.9, 6.1, mark=6.0, iv=0.15),
        _make_quote(6015.0, "CALL", 2.9, 3.1, mark=3.0, iv=0.15),
        # Invalid quotes that must be skipped
        _make_quote(6020.0, "CALL", -1.0, 2.0, mark=0.5),
        _make_quote(6025.0, "CALL", 3.0, 2.0, mark=2.5),
        _make_quote(6030.0, "CALL", float("nan"), 2.0, mark=1.0),
        # Zero mark fallback to midpoint (bid+ask)/2
        _make_quote(5985.0, "PUT", 1.0, 2.0, mark=0.0, iv=0.15),
        _make_quote(5995.0, "PUT", 3.0, 4.0, mark=0.0, iv=0.15),
        _make_quote(6005.0, "PUT", 7.0, 8.0, mark=0.0, iv=0.15),
    ]
    payload = compute_fly_surface(
        _snapshot(quotes, vix=None),
        widths=(10,),
        strike_range=30.0,
        include_bg_overlay=False,
    )

    c_zero = payload.calls["10"]["6000"]
    assert c_zero["debit"] == 0.0
    assert c_zero["rr"] is None
    assert c_zero["is_ten_pct_rule"] is False
    assert 1 <= c_zero["score"] <= 10

    c_neg = payload.calls["10"]["6005"]
    assert c_neg["debit"] == -1.0
    assert c_neg["rr"] is None
    assert c_neg["is_ten_pct_rule"] is False
    assert 1 <= c_neg["score"] <= 10

    # Put midpoint fallback: 1.5 - 2*3.5 + 7.5 = 2.0
    p_mid = payload.puts["10"]["5995"]
    assert p_mid["debit"] == pytest.approx(2.0, abs=1e-4)

    # Skipped invalid strikes should not appear.
    assert 6020.0 not in payload.strikes
    assert 6025.0 not in payload.strikes
    assert 6030.0 not in payload.strikes

    # Strict JSON check with allow_nan=False.
    serialized = json.dumps(payload.to_dict(), allow_nan=False)
    assert "NaN" not in serialized
    assert "Infinity" not in serialized


def test_mispricing_z_detects_cheapened_strike() -> None:
    # Build smooth quadratic call prices so interior flies have nearly equal debit,
    # then inflate the mark at 6010 to make the fly centered at 6010 much cheaper.
    strikes = [float(k) for k in range(5960, 6065, 5)]
    quotes: list[OptionQuote] = []
    for k in strikes:
        # Convex function of strike -> constant positive butterfly debit.
        mark = 0.004 * (k - 6060.0) ** 2 + 1.0
        if k == 6010.0:
            mark += 0.80  # center richer => butterfly debit drops by 1.60
        quotes.append(
            _make_quote(k, "CALL", max(0.0, mark - 0.05), mark + 0.05, mark=mark, iv=0.16)
        )

    payload = compute_fly_surface(
        _snapshot(quotes, spot=6000.0),
        widths=(10,),
        strike_range=40.0,
        include_bg_overlay=False,
    )
    row = payload.calls["10"]
    assert row["5970"]["mispricing_z"] is None  # left boundary
    assert row["6040"]["mispricing_z"] is None  # right boundary
    assert row["6010"]["mispricing_z"] is not None
    assert row["6010"]["mispricing_z"] < -2.0
    assert row["6005"]["mispricing_z"] > 0.5
    assert row["6015"]["mispricing_z"] > 0.5


def test_ten_pct_rule_and_expected_move_fallback() -> None:
    quotes = [
        _make_quote(5990.0, "CALL", 10.9, 11.1, mark=11.0, iv=0.20),
        _make_quote(6000.0, "CALL", 6.0, 6.2, mark=6.0, iv=0.20),
        _make_quote(6010.0, "CALL", 1.9, 2.1, mark=2.0, iv=0.20),  # debit=1.0 == 10%
        _make_quote(6005.0, "CALL", 4.9, 5.1, mark=5.0, iv=0.20),
        _make_quote(5995.0, "CALL", 8.0, 8.2, mark=8.1, iv=0.20),
        _make_quote(6015.0, "CALL", 2.9, 3.1, mark=3.0, iv=0.20),  # debit=1.1 > 10%
    ]
    payload = compute_fly_surface(
        _snapshot(quotes, spot=6000.0, vix=None),
        widths=(10,),
        strike_range=20.0,
        include_bg_overlay=False,
    )
    assert payload.calls["10"]["6000"]["is_ten_pct_rule"] is True
    assert payload.calls["10"]["6005"]["is_ten_pct_rule"] is False
    expected_em = 6000.0 * 0.20 / math.sqrt(252.0)
    assert payload.expected_move_1s == pytest.approx(expected_em, abs=0.01)


def test_implied_vol_backsolve_only_in_range() -> None:
    ts = dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN)
    t_years = _time_to_expiry_years(ts, dt.date(2026, 12, 30))
    in_range_quotes = _bs_chain_quotes(
        6000.0, [5990.0, 6000.0, 6010.0], 0.22, t_years, iv_value=0.0
    )
    far_quote = _make_quote(6500.0, "CALL", 0.05, 0.15, mark=0.10, iv=0.0)

    with patch(
        "butterfly_guy.heatmap.surface.implied_vol",
        wraps=__import__(
            "butterfly_guy.quant_engine.black_scholes", fromlist=["implied_vol"]
        ).implied_vol,
    ) as mock_iv:
        payload = compute_fly_surface(
            _snapshot(in_range_quotes + [far_quote], spot=6000.0, ts_et=ts),
            widths=(10,),
            strike_range=20.0,
            include_bg_overlay=False,
        )

    called_strikes = {call.args[2] for call in mock_iv.call_args_list}
    assert 6500.0 not in called_strikes
    assert 6000.0 in called_strikes
    assert payload.calls["10"]["6000"]["iv"] == pytest.approx(22.0, abs=0.5)


def test_butterfly_guy_overlay_marks_pick_and_survives_missing_vix() -> None:
    cfg = AppConfig(
        strategy=StrategySettings(
            underlying="SPX",
            wing_widths=[10],
            vix_width_buckets=[
                VixWidthBucket(vix_max=20.0, widths=[10]),
                VixWidthBucket(vix_max=9999.0, widths=[20]),
            ],
            spot_range=100,
            min_debit=0.10,
            rr_min=5.0,
            rr_max=15.0,
            rr_target=9.0,
            max_cost_per_width={10: 1.50, 20: 3.00},
        ),
        entry=EntrySettings(
            strike_selection_method="VIX",
            center_tolerance=25.0,
        ),
    )

    quotes = [
        _make_quote(6000.0, "CALL", 10.9, 11.1, mark=11.0, iv=0.16),
        _make_quote(6010.0, "CALL", 5.9, 6.1, mark=6.0, iv=0.16),
        _make_quote(6020.0, "CALL", 1.9, 2.1, mark=2.0, iv=0.16),  # debit=1.0, rr=9.0
    ]
    payload = compute_fly_surface(
        _snapshot(quotes, spot=6000.0, vix=16.0),
        widths=(10,),
        strike_range=30.0,
        include_bg_overlay=True,
        bg_config=cfg,
    )

    overlay = payload.butterfly_guy_overlay
    assert overlay["enabled"] is True
    assert overlay["available"] is True
    assert overlay["vix_regime"] == "VIX < 20"
    assert overlay["active_vix_widths"] == [10]
    call_pick = overlay["picks"]["CALL"]
    assert call_pick is not None
    assert call_pick["width"] == 10
    assert call_pick["center"] == 6010.0
    assert call_pick["debit"] == pytest.approx(1.0)
    assert call_pick["rr"] == pytest.approx(9.0)
    assert call_pick["score"] == payload.calls["10"]["6010"]["score"]
    assert payload.calls["10"]["6010"]["is_bg_pick"] is True

    # Missing VIX should not crash.
    no_vix_payload = compute_fly_surface(
        _snapshot(quotes, spot=6000.0, vix=None),
        widths=(10,),
        strike_range=30.0,
        include_bg_overlay=True,
        bg_config=cfg,
    )
    assert no_vix_payload.butterfly_guy_overlay["picks"]["CALL"] is None
    assert no_vix_payload.butterfly_guy_overlay["picks"]["PUT"] is None


def test_eod_time_clamp_and_datetime_close_compat() -> None:
    after_close = dt.datetime(2026, 12, 30, 16, 15, tzinfo=EASTERN)
    assert _time_to_expiry_years(after_close, dt.date(2026, 12, 30)) == MIN_T_YEARS

    with patch(
        "butterfly_guy.heatmap.surface.market_close_time",
        return_value=dt.datetime(2026, 12, 30, 16, 0, tzinfo=EASTERN),
    ):
        before_close = dt.datetime(2026, 12, 30, 15, 0, tzinfo=EASTERN)
        t_years = _time_to_expiry_years(before_close, dt.date(2026, 12, 30))
        assert t_years == pytest.approx(1.0 / (365.0 * 24.0), rel=1e-6)


def test_surface_performance_60_strikes_9_widths() -> None:
    strikes = [6000.0 + 5.0 * i for i in range(-30, 30)]  # 60 strikes
    ts = dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN)
    t_years = _time_to_expiry_years(ts, dt.date(2026, 12, 30))
    quotes = _bs_chain_quotes(6000.0, strikes, 0.16, t_years)
    snap = _snapshot(quotes, spot=6000.0, vix=16.0, ts_et=ts)

    start = time.perf_counter()
    payload = compute_fly_surface(
        snap,
        widths=DEFAULT_WIDTHS,
        strike_range=150.0,
        include_bg_overlay=False,
    )
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert len(payload.strikes) == 60
    assert len(payload.widths) == 9
    assert elapsed_ms < 250.0, f"compute_fly_surface took {elapsed_ms:.1f} ms (limit 250 ms)"
    json.dumps(payload.to_dict(), allow_nan=False)


def test_occ_root_and_leg_symbols_preserved_on_cell_and_tos_order() -> None:
    assert _extract_occ_root("SPXW  261230C07415000", "SPX") == "SPXW"
    assert _extract_occ_root("SPX   261218C06050000", "SPXW") == "SPX"
    assert _extract_occ_root("   ", "spx") == "SPX"
    assert _extract_occ_root("12345", "spx") == "SPX"

    exp = dt.date(2026, 12, 30)
    quotes = [
        OptionQuote(
            symbol="SPXW  261230C05990000",
            underlying="SPX",
            expiration=exp,
            strike=5990.0,
            option_type="CALL",
            bid=15.0,
            ask=15.4,
            mark=15.2,
            iv=0.18,
        ),
        OptionQuote(
            symbol="SPXW  261230C06000000",
            underlying="SPX",
            expiration=exp,
            strike=6000.0,
            option_type="CALL",
            bid=9.0,
            ask=9.4,
            mark=9.2,
            iv=0.18,
        ),
        OptionQuote(
            symbol="SPXW  261230C06010000",
            underlying="SPX",
            expiration=exp,
            strike=6010.0,
            option_type="CALL",
            bid=4.0,
            ask=4.4,
            mark=4.2,
            iv=0.18,
        ),
    ]
    payload = compute_fly_surface(
        _snapshot(quotes, spot=6000.0, vix=16.0),
        widths=(10,),
        strike_range=20.0,
        include_bg_overlay=False,
    )
    cell = payload.calls["10"]["6000"]
    assert cell["root"] == "SPXW"
    assert cell["lower_symbol"] == "SPXW  261230C05990000"
    assert cell["center_symbol"] == "SPXW  261230C06000000"
    assert cell["upper_symbol"] == "SPXW  261230C06010000"
    assert cell["tos_order"] == "BUY +1 BUTTERFLY SPXW 100 30 DEC 26 5990/6000/6010 CALL @1.00 LMT"


def test_mixed_occ_roots_fall_back_to_center_leg() -> None:
    exp = dt.date(2026, 12, 30)
    quotes = [
        OptionQuote(
            symbol="SPXW  261230C05990000",
            underlying="SPX",
            expiration=exp,
            strike=5990.0,
            option_type="CALL",
            bid=15.0,
            ask=15.4,
            mark=15.2,
            iv=0.18,
        ),
        OptionQuote(
            symbol="SPX   261230C06000000",
            underlying="SPX",
            expiration=exp,
            strike=6000.0,
            option_type="CALL",
            bid=9.0,
            ask=9.4,
            mark=9.2,
            iv=0.18,
        ),
        OptionQuote(
            symbol="SPXW  261230C06010000",
            underlying="SPX",
            expiration=exp,
            strike=6010.0,
            option_type="CALL",
            bid=4.0,
            ask=4.4,
            mark=4.2,
            iv=0.18,
        ),
    ]
    payload = compute_fly_surface(
        _snapshot(quotes, spot=6000.0, vix=16.0),
        widths=(10,),
        strike_range=20.0,
        include_bg_overlay=False,
    )
    cell = payload.calls["10"]["6000"]
    assert cell["root"] == "SPX"
    assert cell["tos_order"].startswith("BUY +1 BUTTERFLY SPX 100 ")


def test_explicit_iv_units_percent_and_decimal() -> None:
    ts = dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN)
    t_years = _time_to_expiry_years(ts, dt.date(2026, 12, 30))
    strikes = [5990.0, 6000.0, 6010.0]

    # iv_unit="percent": 2.5 -> 2.5% (0.025), 350.0 -> 350% (3.50)
    quotes_low = _bs_chain_quotes(6000.0, strikes, 0.025, t_years, iv_value=2.5)
    snap_low = ChainSnapshot(
        source="test",
        underlying="SPX",
        session_date=dt.date(2026, 12, 30),
        expiration=dt.date(2026, 12, 30),
        timestamp=ts,
        spot=6000.0,
        vix=16.0,
        quotes=quotes_low,
        iv_unit="percent",
    )
    p_low = compute_fly_surface(snap_low, widths=(10,), strike_range=20.0, include_bg_overlay=False)
    assert p_low.calls["10"]["6000"]["iv"] == pytest.approx(2.5, abs=0.01)

    quotes_high = _bs_chain_quotes(6000.0, strikes, 3.5, t_years, iv_value=350.0)
    snap_high = ChainSnapshot(
        source="test",
        underlying="SPX",
        session_date=dt.date(2026, 12, 30),
        expiration=dt.date(2026, 12, 30),
        timestamp=ts,
        spot=6000.0,
        vix=16.0,
        quotes=quotes_high,
        iv_unit="percent",
    )
    p_high = compute_fly_surface(
        snap_high, widths=(10,), strike_range=20.0, include_bg_overlay=False
    )
    assert p_high.calls["10"]["6000"]["iv"] == pytest.approx(350.0, abs=0.01)

    # iv_unit="decimal": 3.5 stays 3.5 (350%)
    quotes_dec_high = _bs_chain_quotes(6000.0, strikes, 3.5, t_years, iv_value=3.5)
    snap_dec_high = ChainSnapshot(
        source="test",
        underlying="SPX",
        session_date=dt.date(2026, 12, 30),
        expiration=dt.date(2026, 12, 30),
        timestamp=ts,
        spot=6000.0,
        vix=16.0,
        quotes=quotes_dec_high,
        iv_unit="decimal",
    )
    p_dec_high = compute_fly_surface(
        snap_dec_high, widths=(10,), strike_range=20.0, include_bg_overlay=False
    )
    assert p_dec_high.calls["10"]["6000"]["iv"] == pytest.approx(350.0, abs=0.01)
    assert p_dec_high.calls["10"]["6000"]["gamma"] == pytest.approx(
        p_high.calls["10"]["6000"]["gamma"], abs=1e-6
    )


def test_implied_vol_skips_low_mark_quotes() -> None:
    ts = dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN)
    quotes = [
        _make_quote(5990.0, "CALL", 0.02, 0.04, mark=0.03, iv=0.0),
        _make_quote(6000.0, "CALL", 0.04, 0.06, mark=0.05, iv=0.0),
        _make_quote(6010.0, "CALL", 0.01, 0.03, mark=0.02, iv=0.0),
    ]
    with patch(
        "butterfly_guy.heatmap.surface.implied_vol",
        wraps=__import__(
            "butterfly_guy.quant_engine.black_scholes", fromlist=["implied_vol"]
        ).implied_vol,
    ) as mock_iv:
        compute_fly_surface(
            _snapshot(quotes, spot=6000.0, ts_et=ts),
            widths=(10,),
            strike_range=20.0,
            include_bg_overlay=False,
        )
    called_strikes = {call.args[2] for call in mock_iv.call_args_list}
    assert 5990.0 not in called_strikes
    assert 6010.0 not in called_strikes
    assert 6000.0 in called_strikes


def test_partial_greeks_individual_backfill_explicit_and_auto() -> None:
    ts = dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN)
    t_years = _time_to_expiry_years(ts, dt.date(2026, 12, 30))
    sigma = 0.20
    r = 0.045
    spot = 6000.0

    quotes = [
        _make_quote(5990.0, "CALL", 15.0, 15.4, mark=15.2, iv=sigma, delta=0.70),
        _make_quote(6000.0, "CALL", 9.0, 9.4, mark=9.2, iv=sigma, delta=0.52),
        _make_quote(6010.0, "CALL", 4.0, 4.4, mark=4.2, iv=sigma, delta=0.31),
    ]

    expected_gamma = (
        bs_gamma(spot, 5990.0, t_years, r, sigma)
        - 2.0 * bs_gamma(spot, 6000.0, t_years, r, sigma)
        + bs_gamma(spot, 6010.0, t_years, r, sigma)
    )
    expected_theta = (
        bs_theta(spot, 5990.0, t_years, r, sigma, "CALL")
        - 2.0 * bs_theta(spot, 6000.0, t_years, r, sigma, "CALL")
        + bs_theta(spot, 6010.0, t_years, r, sigma, "CALL")
    )
    expected_vega = (
        bs_vega(spot, 5990.0, t_years, r, sigma)
        - 2.0 * bs_vega(spot, 6000.0, t_years, r, sigma)
        + bs_vega(spot, 6010.0, t_years, r, sigma)
    )
    expected_delta = 0.70 - 2.0 * 0.52 + 0.31

    # Explicit available_greeks={"delta"}
    snap_explicit = ChainSnapshot(
        source="test",
        underlying="SPX",
        session_date=dt.date(2026, 12, 30),
        expiration=dt.date(2026, 12, 30),
        timestamp=ts,
        spot=spot,
        vix=16.0,
        quotes=quotes,
        available_greeks=frozenset({"delta"}),
    )
    c_exp = compute_fly_surface(
        snap_explicit, widths=(10,), strike_range=20.0, include_bg_overlay=False, risk_free_rate=r
    ).calls["10"]["6000"]
    assert c_exp["delta"] == pytest.approx(expected_delta, abs=1e-6)
    assert c_exp["gamma"] == pytest.approx(expected_gamma, abs=1e-6)
    assert c_exp["gamma"] < 0.0
    assert c_exp["theta"] == pytest.approx(expected_theta, abs=1e-6)
    assert c_exp["theta"] > 0.0
    assert c_exp["vega"] == pytest.approx(expected_vega, abs=1e-6)

    # Auto-detect partial delta-only quotes (available_greeks=None)
    snap_auto = ChainSnapshot(
        source="test",
        underlying="SPX",
        session_date=dt.date(2026, 12, 30),
        expiration=dt.date(2026, 12, 30),
        timestamp=ts,
        spot=spot,
        vix=16.0,
        quotes=quotes,
        available_greeks=None,
    )
    c_auto = compute_fly_surface(
        snap_auto, widths=(10,), strike_range=20.0, include_bg_overlay=False, risk_free_rate=r
    ).calls["10"]["6000"]
    assert c_auto["delta"] == pytest.approx(expected_delta, abs=1e-6)
    assert c_auto["gamma"] == pytest.approx(expected_gamma, abs=1e-6)
    assert c_auto["theta"] == pytest.approx(expected_theta, abs=1e-6)
    assert c_auto["vega"] == pytest.approx(expected_vega, abs=1e-6)

    # Ensure bs_delta isn't silently replacing explicitly provided delta
    assert c_exp["delta"] != pytest.approx(
        bs_delta(spot, 5990.0, t_years, r, sigma, "CALL")
        - 2.0 * bs_delta(spot, 6000.0, t_years, r, sigma, "CALL")
        + bs_delta(spot, 6010.0, t_years, r, sigma, "CALL"),
        abs=1e-4,
    )


def test_non_economic_marks_mark_cell_non_actionable() -> None:
    quotes = [
        # Zero debit: 10 - 2*6 + 2 = 0
        _make_quote(5990.0, "CALL", 9.9, 10.1, mark=10.0, iv=0.15),
        _make_quote(6000.0, "CALL", 5.9, 6.1, mark=6.0, iv=0.15),
        _make_quote(6010.0, "CALL", 1.9, 2.1, mark=2.0, iv=0.15),
        # Negative debit at 6005: 8 - 2*6 + 3 = -1
        _make_quote(5995.0, "CALL", 7.9, 8.1, mark=8.0, iv=0.15),
        _make_quote(6005.0, "CALL", 5.9, 6.1, mark=6.0, iv=0.15),
        _make_quote(6015.0, "CALL", 2.9, 3.1, mark=3.0, iv=0.15),
        # Over-width debit at 6030 (width=10): 12 - 2*2 + 4 = 12 >= 10
        _make_quote(6020.0, "CALL", 11.9, 12.1, mark=12.0, iv=0.15),
        _make_quote(6030.0, "CALL", 1.9, 2.1, mark=2.0, iv=0.15),
        _make_quote(6040.0, "CALL", 3.9, 4.1, mark=4.0, iv=0.15),
    ]
    payload = compute_fly_surface(
        _snapshot(quotes, spot=6000.0, vix=16.0),
        widths=(10,),
        strike_range=50.0,
        include_bg_overlay=False,
    )

    for key, expected_risk, expected_max_profit in (
        ("6000", 0.0, 1000.0),
        ("6005", 0.0, 1100.0),
        ("6030", 1200.0, -200.0),
    ):
        cell = payload.calls["10"][key]
        assert cell["is_actionable"] is False
        assert cell["rr"] is None
        assert cell["lower_be"] is None
        assert cell["upper_be"] is None
        assert cell["tos_order"] is None
        assert cell["is_ten_pct_rule"] is False
        assert cell["score"] == 1
        assert cell["risk"] == pytest.approx(expected_risk, abs=1e-2)
        assert cell["risk"] >= 0.0
        assert cell["max_profit"] == pytest.approx(expected_max_profit, abs=1e-2)

    json.dumps(payload.to_dict(), allow_nan=False)


@pytest.mark.parametrize(
    ("is_live", "snap_et", "now_et", "expected_status", "expect_age"),
    [
        (
            False,
            dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN),
            dt.datetime(2026, 12, 30, 15, 0, tzinfo=EASTERN),
            "replay",
            False,
        ),
        (
            True,
            dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN),
            dt.datetime(2026, 12, 30, 11, 0, 45, tzinfo=EASTERN),
            "live",
            True,
        ),
        (
            True,
            dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN),
            dt.datetime(2026, 12, 30, 11, 3, tzinfo=EASTERN),
            "delayed",
            True,
        ),
        (
            True,
            dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN),
            dt.datetime(2026, 12, 30, 11, 6, tzinfo=EASTERN),
            "stale",
            True,
        ),
        (
            True,
            dt.datetime(2026, 12, 30, 16, 0, tzinfo=EASTERN),
            dt.datetime(2026, 12, 30, 20, 0, tzinfo=EASTERN),
            "closed",
            True,
        ),
        (
            True,
            dt.datetime(2026, 12, 30, 16, 0, tzinfo=EASTERN),
            dt.datetime(2026, 12, 31, 18, 0, tzinfo=EASTERN),
            "stale",
            True,
        ),
    ],
)
def test_freshness_statuses_deterministic(
    is_live: bool,
    snap_et: dt.datetime,
    now_et: dt.datetime,
    expected_status: str,
    expect_age: bool,
) -> None:
    quotes = [
        _make_quote(5990.0, "CALL", 15.0, 15.4, mark=15.2, iv=0.18),
        _make_quote(6000.0, "CALL", 9.0, 9.4, mark=9.2, iv=0.18),
        _make_quote(6010.0, "CALL", 4.0, 4.4, mark=4.2, iv=0.18),
    ]
    vix_ts = snap_et - dt.timedelta(seconds=30)
    snap = ChainSnapshot(
        source="live" if is_live else "test",
        underlying="SPX",
        session_date=snap_et.date(),
        expiration=snap_et.date(),
        timestamp=snap_et,
        vix_timestamp=vix_ts,
        spot=6000.0,
        vix=16.0,
        quotes=quotes,
        is_live=is_live,
    )
    payload = compute_fly_surface(
        snap,
        widths=(10,),
        strike_range=20.0,
        include_bg_overlay=False,
        now_utc=now_et.astimezone(dt.timezone.utc),
    )
    assert payload.freshness_status == expected_status
    assert payload.is_live_mode is is_live
    assert payload.vix_timestamp == vix_ts.astimezone(dt.timezone.utc).isoformat()
    assert payload.vix_age_seconds == pytest.approx(30.0)
    if expect_age:
        assert payload.chain_age_seconds == pytest.approx((now_et - snap_et).total_seconds())
    else:
        assert payload.chain_age_seconds is None


def test_overlay_suppressed_on_stale_chain_and_stale_vix_and_sanitizes_errors() -> None:
    cfg = AppConfig(
        strategy=StrategySettings(
            underlying="SPX",
            wing_widths=[10],
            vix_width_buckets=[VixWidthBucket(vix_max=9999.0, widths=[10])],
            spot_range=100,
            min_debit=0.10,
            rr_min=5.0,
            rr_max=15.0,
            rr_target=9.0,
            max_cost_per_width={10: 1.50},
        ),
        entry=EntrySettings(strike_selection_method="VIX", center_tolerance=25.0),
    )
    quotes = [
        _make_quote(6000.0, "CALL", 10.9, 11.1, mark=11.0, iv=0.16),
        _make_quote(6010.0, "CALL", 5.9, 6.1, mark=6.0, iv=0.16),
        _make_quote(6020.0, "CALL", 1.9, 2.1, mark=2.0, iv=0.16),
    ]
    ts = dt.datetime(2026, 12, 30, 11, 0, tzinfo=EASTERN)

    # Stale chain suppresses overlay without calling select_entry_candidate.
    stale_snap = ChainSnapshot(
        source="live",
        underlying="SPX",
        session_date=ts.date(),
        expiration=ts.date(),
        timestamp=ts,
        spot=6000.0,
        vix=16.0,
        quotes=quotes,
        is_live=True,
    )
    with patch("butterfly_guy.heatmap.surface.select_entry_candidate") as mock_sel:
        stale_payload = compute_fly_surface(
            stale_snap,
            widths=(10,),
            strike_range=30.0,
            include_bg_overlay=True,
            bg_config=cfg,
            now_utc=(ts + dt.timedelta(minutes=10)).astimezone(dt.timezone.utc),
        )
    mock_sel.assert_not_called()
    assert stale_payload.butterfly_guy_overlay["suppressed_reason"] == "stale_chain"
    assert stale_payload.butterfly_guy_overlay["call_pick"] is None
    assert stale_payload.butterfly_guy_overlay["put_pick"] is None

    # Stale VIX suppresses overlay without calling select_entry_candidate.
    stale_vix_snap = ChainSnapshot(
        source="live",
        underlying="SPX",
        session_date=ts.date(),
        expiration=ts.date(),
        timestamp=ts,
        vix_timestamp=ts - dt.timedelta(seconds=1801),
        spot=6000.0,
        vix=16.0,
        quotes=quotes,
        is_live=True,
    )
    with patch("butterfly_guy.heatmap.surface.select_entry_candidate") as mock_sel:
        stale_vix_payload = compute_fly_surface(
            stale_vix_snap,
            widths=(10,),
            strike_range=30.0,
            include_bg_overlay=True,
            bg_config=cfg,
            now_utc=(ts + dt.timedelta(seconds=10)).astimezone(dt.timezone.utc),
        )
    mock_sel.assert_not_called()
    assert stale_vix_payload.butterfly_guy_overlay["suppressed_reason"] == "stale_vix"
    assert stale_vix_payload.butterfly_guy_overlay["picks"] == {"CALL": None, "PUT": None}

    # Missing VIX suppresses overlay.
    missing_vix_snap = _snapshot(quotes, spot=6000.0, vix=None, ts_et=ts)
    with patch("butterfly_guy.heatmap.surface.select_entry_candidate") as mock_sel:
        missing_vix_payload = compute_fly_surface(
            missing_vix_snap,
            widths=(10,),
            strike_range=30.0,
            include_bg_overlay=True,
            bg_config=cfg,
        )
    mock_sel.assert_not_called()
    assert missing_vix_payload.butterfly_guy_overlay["suppressed_reason"] == "missing_vix"

    # Exception text is sanitized to "selection_unavailable" and logged without leaking.
    fresh_snap = _snapshot(quotes, spot=6000.0, vix=16.0, ts_et=ts)
    with (
        patch(
            "butterfly_guy.heatmap.surface.select_entry_candidate",
            side_effect=RuntimeError("SECRET_TOKEN=super-secret-value"),
        ),
        patch("butterfly_guy.heatmap.surface.log.warning") as mock_warn,
    ):
        err_payload = compute_fly_surface(
            fresh_snap,
            widths=(10,),
            strike_range=30.0,
            include_bg_overlay=True,
            bg_config=cfg,
        )
    errors = err_payload.butterfly_guy_overlay["errors"]
    assert errors == {"CALL": "selection_unavailable", "PUT": "selection_unavailable"}
    assert "super-secret-value" not in json.dumps(err_payload.to_dict())
    assert mock_warn.call_count == 2
    for call in mock_warn.call_args_list:
        assert call.args == ("bg_overlay_selection_failed",)
        assert call.kwargs["error_type"] == "RuntimeError"
        assert "super-secret-value" not in repr(call)


def test_payload_includes_t_years_and_risk_free_rate() -> None:
    quotes = [
        _make_quote(5990.0, "CALL", 15.0, 15.4, mark=15.2, iv=0.18),
        _make_quote(6000.0, "CALL", 9.0, 9.4, mark=9.2, iv=0.18),
        _make_quote(6010.0, "CALL", 4.0, 4.4, mark=4.2, iv=0.18),
    ]
    morning = _snapshot(
        quotes,
        spot=6000.0,
        vix=16.0,
        ts_et=dt.datetime(2026, 12, 30, 10, 0, tzinfo=EASTERN),
    )
    afternoon = _snapshot(
        quotes,
        spot=6000.0,
        vix=16.0,
        ts_et=dt.datetime(2026, 12, 30, 15, 0, tzinfo=EASTERN),
    )
    after_close = _snapshot(
        quotes,
        spot=6000.0,
        vix=16.0,
        ts_et=dt.datetime(2026, 12, 30, 16, 15, tzinfo=EASTERN),
    )

    p_am = compute_fly_surface(
        morning, widths=(10,), strike_range=20.0, include_bg_overlay=False, risk_free_rate=0.05
    )
    p_pm = compute_fly_surface(
        afternoon, widths=(10,), strike_range=20.0, include_bg_overlay=False, risk_free_rate=0.05
    )
    p_eod = compute_fly_surface(
        after_close, widths=(10,), strike_range=20.0, include_bg_overlay=False, risk_free_rate=0.05
    )

    assert p_am.t_years is not None and p_am.t_years > 0.0
    assert p_pm.t_years is not None and p_pm.t_years > 0.0
    assert p_am.t_years > p_pm.t_years
    assert p_eod.t_years == pytest.approx(round(MIN_T_YEARS, 8), abs=1e-9)
    assert p_am.risk_free_rate == pytest.approx(0.05)

    for payload in (p_am, p_pm, p_eod):
        raw = json.dumps(payload.to_dict(), allow_nan=False)
        parsed = json.loads(raw)
        assert "t_years" in parsed and parsed["t_years"] > 0
        assert "risk_free_rate" in parsed and parsed["risk_free_rate"] == pytest.approx(0.05)
