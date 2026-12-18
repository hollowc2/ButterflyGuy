"""Multi-day DB backtest across all dates with full chain data.

LEGACY: this path has its own defaults and is not live-parity evidence. Use
`run_backtest_db.py` for live parity and `python -m butterfly_guy.research` for
SPX rule research.

Runs multiple wing widths + direction modes across every day that has
complete chain data in the DB (entry window 10:00–10:30 ET covered).

Focus: ENTRY ANALYSIS — why, when, and at what price entries happen.

Usage:
    uv run python -m butterfly_guy.scripts.run_entry_analysis
"""

import argparse
import asyncio
import datetime as dt
from collections import defaultdict
from zoneinfo import ZoneInfo

import asyncpg
import yfinance as yf

from butterfly_guy.backtest.data_loader import DayData, MinuteBar
from butterfly_guy.backtest.simulation_engine import SimulationEngine, SimulationParams
from butterfly_guy.core.config import load_config
from butterfly_guy.core.logging import get_logger, setup_logging
from butterfly_guy.data.chain_utils import select_pm_settled_rows
from butterfly_guy.data.schemas import OptionQuote
from butterfly_guy.strategy.butterfly_builder import (
    vix_expected_move,
    vix_target_center,
)

VALID_ASSETS = ["SPX", "NDX", "XSP"]
ALL_WING_WIDTHS = [10, 20, 30, 50, 75]

ASSET_CONFIGS: dict[str, dict] = {
    "SPX": {
        "wing_widths": [10, 20, 30],
        "spot_range": 100,
        "center_tolerance": 50,
        "yfinance_index": "^GSPC",
    },
    "NDX": {
        "wing_widths": [80, 100, 150],
        "spot_range": 250,
        "center_tolerance": 100,
        "yfinance_index": "^NDX",
    },
    "XSP": {
        "wing_widths": [10, 20, 30],
        "spot_range": 100,
        "center_tolerance": 50,
        "yfinance_index": "SPX",
    },
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="LEGACY entry analysis backtest (not live-parity evidence)"
    )
    parser.add_argument(
        "--asset", "-a",
        nargs="+",
        choices=VALID_ASSETS,
        default=VALID_ASSETS,
        help="Asset symbols to analyze (default: all)",
    )
    parser.add_argument(
        "date",
        nargs="?",
        default=None,
        metavar="DATE",
        help="Single date (YYYY-MM-DD) or start of range",
    )
    parser.add_argument(
        "date_end",
        nargs="?",
        default=None,
        metavar="DATE_END",
        help=(
            "End date for range (YYYY-MM-DD). If omitted and DATE is given, "
            "treats DATE as a single day."
        ),
    )
    parser.add_argument(
        "--width", "-w",
        nargs="+",
        type=int,
        default=None,
        help="Wing width(s) to analyze. Defaults to the configured widths for each asset.",
    )
    parser.add_argument(
        "--use-db-dates",
        action="store_true",
        help="Ignore date args and use FULL_DATA_DATES from the script.",
    )
    return parser.parse_args()


def parse_date(s: str | None) -> dt.date | None:
    if not s:
        return None
    return dt.datetime.strptime(s, "%Y-%m-%d").date()


def resolve_dates(args: argparse.Namespace) -> list[dt.date]:
    if args.use_db_dates:
        return list(FULL_DATA_DATES)

    if args.date is None:
        return list(FULL_DATA_DATES)

    start = parse_date(args.date)
    end = parse_date(args.date_end) if args.date_end else start

    if end < start:
        start, end = end, start

    result = []
    current = start
    while current <= end:
        result.append(current)
        current += dt.timedelta(days=1)
    return result


def resolve_widths(asset: str, cli_widths: list[int] | None) -> list[int]:
    if cli_widths:
        return cli_widths
    return ASSET_CONFIGS[asset]["wing_widths"]

setup_logging(log_level="WARNING", json_output=False)
log = get_logger("run_entry_analysis")

EASTERN = ZoneInfo("America/New_York")


def resolve_db_dsn() -> str:
    return load_config().database.dsn

# Days confirmed to have full data covering the 10:00-10:30 ET entry window
FULL_DATA_DATES = [
    dt.date(2026, 3, 16),
    dt.date(2026, 3, 17),
    dt.date(2026, 3, 19),
    dt.date(2026, 3, 20),
    dt.date(2026, 3, 23),
    dt.date(2026, 3, 24),
]

# Strategies to run (label, params)
STRATEGIES = [
    (
        "gap-auto",
        dict(
            direction_override=None,
            use_bias_filter=False,
            use_vix_center=False,
            use_absolute_loss_stop=False,
        ),
    ),
]

BASE_PARAMS = dict(
    rr_min=8.0,
    morning_drawdown=0.60,
    late_morning_drawdown=0.60,
    afternoon_drawdown=0.40,
    slippage=0.05,
)


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

async def load_chains_from_db(
    conn: asyncpg.Connection, date: dt.date, asset: str
) -> dict[dt.datetime, list[OptionQuote]]:
    rows = await conn.fetch(
        """
        SELECT snapshot_time, strike, option_type, bid, ask, mark, last,
               volume, open_interest, iv, delta, gamma, theta, vega, symbol, spot_price
        FROM option_chain_snapshots
        WHERE underlying = $2
          AND expiration = $1
          AND snapshot_time::date = $1
        ORDER BY snapshot_time, strike, option_type
        """,
        date, asset,
    )
    chains: dict[dt.datetime, list[OptionQuote]] = defaultdict(list)
    for r in select_pm_settled_rows(rows, expiration=date):
        ts = r["snapshot_time"]
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.timezone.utc)
        chains[ts].append(
            OptionQuote(
                symbol=r["symbol"] or f"DB_{r['option_type'][0]}{int(r['strike'])}",
                underlying=asset,
                expiration=date,
                strike=float(r["strike"]),
                option_type=r["option_type"],
                bid=float(r["bid"] or 0),
                ask=float(r["ask"] or 0),
                mark=float(r["mark"] or 0),
                last=float(r["last"] or 0),
                volume=int(r["volume"] or 0),
                open_interest=int(r["open_interest"] or 0),
                iv=float(r["iv"] or 0),
                delta=float(r["delta"] or 0),
                gamma=float(r["gamma"] or 0),
                theta=float(r["theta"] or 0),
                vega=float(r["vega"] or 0),
            )
        )
    return dict(chains)


async def load_bars_from_db(
    conn: asyncpg.Connection, date: dt.date, asset: str
) -> list[MinuteBar]:
    rows = await conn.fetch(
        """
        SELECT DISTINCT ON (snapshot_time)
            snapshot_time, spot_price
        FROM option_chain_snapshots
        WHERE underlying = $2
          AND snapshot_time::date = $1
          AND spot_price IS NOT NULL AND spot_price > 0
        ORDER BY snapshot_time
        """,
        date, asset,
    )
    bars = []
    for r in rows:
        ts = r["snapshot_time"]
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.timezone.utc)
        price = float(r["spot_price"])
        bars.append(MinuteBar(ts=ts, open=price, high=price, low=price, close=price, volume=0))
    return bars


def get_prev_close(date: dt.date, index_symbol: str) -> float:
    start = date - dt.timedelta(days=7)
    hist = yf.Ticker(index_symbol).history(start=start, end=date, interval="1d")
    defaults = {"SPX": 5500.0, "NDX": 4000.0, "XSP": 550.0}
    return float(hist["Close"].iloc[-1]) if not hist.empty else defaults.get(index_symbol, 5500.0)


def get_vix(date: dt.date) -> float:
    end = date + dt.timedelta(days=1)
    hist = yf.Ticker("^VIX").history(start=date, end=end, interval="1d")
    return float(hist["Close"].iloc[0]) if not hist.empty else 18.0


def nearest_snapshot(
    chains: dict[dt.datetime, list[OptionQuote]], bar_ts: dt.datetime
) -> list[OptionQuote] | None:
    candidates = [ts for ts in chains if ts <= bar_ts]
    return chains[max(candidates)] if candidates else None


# ---------------------------------------------------------------------------
# Entry scanner — captures all entry signals for a day
# ---------------------------------------------------------------------------

def scan_entry_window(
    bars: list[MinuteBar],
    chains: dict[dt.datetime, list[OptionQuote]],
    day: DayData,
    wing_widths: list[int],
    asset: str,
    cfg: dict,
) -> list[dict]:
    """Walk the 10:00-10:30 ET window and record every bar's entry signals."""
    from butterfly_guy.core.config import StrategySettings
    from butterfly_guy.strategy.bias_filter import BiasScoreFilter
    from butterfly_guy.strategy.butterfly_builder import ButterflyBuilder
    from butterfly_guy.strategy.butterfly_selector import ButterflySelector
    from butterfly_guy.strategy.direction_filter import DirectionFilter

    entry_start = dt.time(10, 0)
    entry_end = dt.time(10, 30)

    direction_filter = DirectionFilter()
    bias_filter = BiasScoreFilter()

    records = []

    for bar in bars:
        bar_et = bar.ts.astimezone(EASTERN)
        if not (entry_start <= bar_et.time() <= entry_end):
            continue

        bars_so_far = [b for b in bars if b.ts <= bar.ts]
        quotes = nearest_snapshot(chains, bar.ts)
        if not quotes:
            continue

        gap_dir = direction_filter.get_direction(bar.close, day.prev_close)
        bias_dir = bias_filter.get_direction(
            bars=bars_so_far, prev_close=day.prev_close, entry_close=bar.close
        )
        gap_pct = (bar.close - day.prev_close) / day.prev_close * 100

        # Compute VWAP for context
        if bars_so_far:
            tv = sum(b.close * b.volume for b in bars_so_far if b.volume > 0)
            vol = sum(b.volume for b in bars_so_far if b.volume > 0)
            vwap = tv / vol if vol > 0 else bar.close
        else:
            vwap = bar.close

        em = vix_expected_move(day.vix, bar.close)

        per_bar = {
            "time_et": bar_et.strftime("%H:%M"),
            "spx": bar.close,
            "gap_pct": gap_pct,
            "gap_dir": gap_dir,
            "bias_dir": bias_dir,
            "vwap": vwap,
            "above_vwap": bar.close > vwap,
            "expected_move_1sd": em,
            "candidates_by_width": {},
        }

        for w in wing_widths:
            settings = StrategySettings(wing_widths=[w], rr_min=8.0, spot_range=cfg["spot_range"])
            builder = ButterflyBuilder(settings)
            selector = ButterflySelector(settings)

            # --- gap direction ---
            cands = builder.build_candidates(quotes, bar.close, gap_dir)
            best_gap = selector.select_best(cands)

            # --- VIX-centered gap direction ---
            vix_center = vix_target_center(day.vix, bar.close, gap_dir, wing_width=w)
            best_vix = selector.select_best(cands, target_center=vix_center)

            # --- bias direction (if signal) ---
            best_bias = None
            if bias_dir:
                bias_cands = builder.build_candidates(quotes, bar.close, bias_dir)
                best_bias = selector.select_best(bias_cands)

            per_bar["candidates_by_width"][w] = {
                "gap": best_gap,
                "vix": best_vix,
                "bias": best_bias,
                "vix_center_target": vix_center,
                "n_candidates_gap": len(cands),
            }

        records.append(per_bar)

    return records


# ---------------------------------------------------------------------------
# Print helpers
# ---------------------------------------------------------------------------

def fmt_candidate(c, direction: str = "") -> str:
    if c is None:
        return "  NO TRADE (no candidate)"
    rr = (c.wing_width - c.cost) / c.cost if c.cost > 0 else 0
    lo_delta = c.lower_quote.delta if c.lower_quote else float("nan")
    ctr_delta = c.center_quote.delta if c.center_quote else float("nan")
    return (
        f"  {direction or c.direction:>4}  "
        f"{c.lower_strike:.0f}/{c.center_strike:.0f}/{c.upper_strike:.0f}"
        f"  cost=${c.cost:.2f}  R/R={rr:.1f}x  BE=[{c.lower_be:.1f},{c.upper_be:.1f}]"
        f"  δlo={lo_delta:.3f} δctr={ctr_delta:.3f}"
    )


def print_day_header(
    date: dt.date, vix: float, prev_close: float, bars: list[MinuteBar], asset: str = "SPX"
) -> None:
    open_bar = next((b for b in bars if b.ts.astimezone(EASTERN).time() >= dt.time(9, 30)), None)
    first_entry_bar = next(
        (b for b in bars if b.ts.astimezone(EASTERN).time() >= dt.time(10, 0)),
        None,
    )

    open_spx = open_bar.close if open_bar else 0
    entry_spx = first_entry_bar.close if first_entry_bar else 0
    gap = entry_spx - prev_close
    gap_pct = gap / prev_close * 100 if prev_close else 0
    day_range = f"{min(b.close for b in bars):.2f} – {max(b.close for b in bars):.2f}"
    em = vix_expected_move(vix, entry_spx)

    print(f"\n{'='*72}")
    print(f"  {date}  {asset}  ({date.strftime('%A')})")
    print(f"{'='*72}")
    print(f"  VIX          : {vix:.2f}")
    print(f"  Prev close   : {prev_close:.2f}")
    print(f"  Open (9:30)  : {open_spx:.2f}  gap {gap:+.2f} ({gap_pct:+.2f}%)")
    print(f"  Day range    : {day_range}")
    print(f"  1σ daily mv  : ±{em:.0f} pts  (VIX/100/√252 × spot)")
    print()


def print_entry_scan(records: list[dict], wing_widths: list[int], asset: str = "SPX") -> None:
    if not records:
        print("  No bars in entry window (10:00–10:30 ET).")
        return

    print(f"  Entry window scan (10:00–10:30 ET)  —  {len(records)} bars")
    print()

    for rec in records:
        gap_arrow = "▲" if rec["gap_dir"] == "CALL" else "▼"
        bias_str = rec["bias_dir"] if rec["bias_dir"] else "NONE"
        bias_arrow = "▲" if bias_str == "CALL" else ("▼" if bias_str == "PUT" else " ")
        vwap_str = f"VWAP={rec['vwap']:.2f}  {'ABOVE' if rec['above_vwap'] else 'BELOW'}"

        print(
            f"  ── {rec['time_et']} ET  {asset}={rec['spx']:.2f}  "
            f"gap={rec['gap_pct']:+.3f}% {gap_arrow}  "
            f"bias={bias_str} {bias_arrow}  {vwap_str}"
        )

        for w in wing_widths:
            cw = rec["candidates_by_width"].get(w, {})
            n = cw.get("n_candidates_gap", 0)
            g = cw.get("gap")
            v = cw.get("vix")
            b = cw.get("bias")
            vix_t = cw.get("vix_center_target", 0)

            print(f"     {w:>2}w  [{n} candidates]  vix_target={vix_t:.0f}")
            print(f"          gap-dir  :{fmt_candidate(g)}")
            if v and g and v.center_strike != g.center_strike:
                print(f"          vix-ctr  :{fmt_candidate(v, rec['gap_dir'])}")
            elif v:
                print("          vix-ctr  : (same as gap-dir)")
            if b:
                print(f"          bias-dir :{fmt_candidate(b)}")
            elif rec["bias_dir"] is None:
                print("          bias-dir : NO SIGNAL (score between -1 and +1)")
        print()


def print_results_table(results_by_strat: dict, wing_widths: list[int]) -> None:
    print(f"\n{'─'*80}")
    print("  SIMULATION RESULTS")
    print(f"{'─'*80}")
    hdr = (
        f"  {'Strategy':<12}  {'W':>3}  {'Direction':>9}  {'Entry':>6}  "
        f"{'Exit':>6}  {'Peak':>6}  {'PnL':>8}  {'Reason'}"
    )
    print(hdr)
    print(f"  {'─'*12}  {'─'*3}  {'─'*9}  {'─'*6}  {'─'*6}  {'─'*6}  {'─'*8}  {'─'*22}")

    for strat_label, by_width in results_by_strat.items():
        for w in wing_widths:
            r = by_width.get(w)
            if r is None:
                print(
                    f"  {strat_label:<12}  {w:>3}  {'N/A':>9}  "
                    f"{'--':>6}  {'--':>6}  {'--':>6}  {'--':>8}  --"
                )
            elif not r.traded:
                print(f"  {strat_label:<12}  {w:>3}  {'NO TRADE':>9}")
            else:
                entry_et = r.entry_time.astimezone(EASTERN) if r.entry_time else None
                exit_et = r.exit_time.astimezone(EASTERN) if r.exit_time else None
                t_entry = entry_et.strftime("%H:%M") if entry_et else "--"
                t_exit = exit_et.strftime("%H:%M") if exit_et else "--"
                print(
                    f"  {strat_label:<12}  {w:>3}  {r.direction:>9}  "
                    f"{t_entry:>6}@{r.entry_price:>.2f}  "
                    f"{t_exit:>6}@{r.exit_price:>.2f}  "
                    f"${r.peak_value:>5.2f}  "
                    f"{r.pnl*100:>+7.2f}$  "
                    f"{r.exit_reason}"
                )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main() -> None:
    args = parse_args()
    dates = resolve_dates(args)

    print(f"\n{'#'*72}")
    print("  ENTRY ANALYSIS BACKTEST")
    print(f"  Assets: {args.asset}")
    print(f"  Dates: {dates[0]} to {dates[-1]}  ({len(dates)} days)")
    print(f"  Width override: {args.width if args.width else '(per-asset defaults)'}")
    print(f"  Strategies: {[s[0] for s in STRATEGIES]}")
    print(f"{'#'*72}")

    conn = await asyncpg.connect(resolve_db_dsn())

    # Aggregate tracking
    all_trade_results = []

    for asset in args.asset:
        cfg = ASSET_CONFIGS[asset]
        widths = resolve_widths(asset, args.width)

        for date in dates:
            chains = await load_chains_from_db(conn, date, asset)
            bars = await load_bars_from_db(conn, date, asset)

            if not chains or not bars:
                print(f"\n  {date} {asset}: No data, skipping.")
                continue

            prev_close = await asyncio.to_thread(get_prev_close, date, cfg["yfinance_index"])
            vix = await asyncio.to_thread(get_vix, date)

            day = DayData(date=date, bars=bars, vix=vix, prev_close=prev_close)

            print_day_header(date, vix, prev_close, bars, asset)

            # Detailed entry window scan
            entry_records = scan_entry_window(bars, chains, day, widths, asset, cfg)
            print_entry_scan(entry_records, widths, asset)

            # Patch chain cache for simulation
            import butterfly_guy.backtest.chain_cache as _cc
            _cc._DB_CHAINS = chains  # type: ignore[attr-defined]
            _original_load = _cc.load_chain_day

            def _patched(d, cache_dir=None, _date=date, _chains=chains):
                if d == _date:
                    return _chains
                return _original_load(d, cache_dir) if cache_dir else _original_load(d)

            _cc.load_chain_day = _patched  # type: ignore[assignment]

            engine = SimulationEngine()
            results_by_strat: dict[str, dict] = {}

            for strat_label, strat_kw in STRATEGIES:
                results_by_strat[strat_label] = {}
                for w in widths:
                    params = SimulationParams(wing_width=w, **BASE_PARAMS, **strat_kw)
                    result = engine.simulate_day(day, params)
                    results_by_strat[strat_label][w] = result
                    if result.traded:
                        all_trade_results.append((date, strat_label, w, asset, result))

            _cc.load_chain_day = _original_load  # type: ignore[assignment]

            print_results_table(results_by_strat, widths)

    await conn.close()

    # ---------------------------------------------------------------------------
    # Grand summary across all days
    # ---------------------------------------------------------------------------
    print(f"\n\n{'#'*72}")
    print("  AGGREGATE SUMMARY — ALL DAYS × ALL ASSETS × ALL STRATEGIES × ALL WIDTHS")
    print(f"{'#'*72}")

    from collections import defaultdict as ddict
    grouped: dict[tuple, list] = ddict(list)
    for date, strat, w, asst, r in all_trade_results:
        grouped[(asst, strat, w)].append((date, r))

    print(f"\n  {'Asset':<5} {'Strategy':<12}  {'W':>3}  {'Trades':>6}  {'WinRate':>8}  "
          f"{'TotalPnL':>10}  {'AvgPnL':>8}  {'PF':>6}  {'MaxDD':>8}")
    print(f"  {'─'*5} {'─'*12}  {'─'*3}  {'─'*6}  {'─'*8}  {'─'*10}  {'─'*8}  {'─'*6}  {'─'*8}")

    for asset in args.asset:
        cfg = ASSET_CONFIGS[asset]
        widths = resolve_widths(asset, args.width)
        for strat_label, _ in STRATEGIES:
            for w in widths:
                trades = grouped.get((asset, strat_label, w), [])
                if not trades:
                    print(f"  {asset:<5} {strat_label:<12}  {w:>3}  {'0':>6}")
                    continue
                pnls = [r.pnl for _, r in trades]
                wins = [p for p in pnls if p > 0]
                losses = [p for p in pnls if p <= 0]
                total = sum(pnls)
                wr = len(wins) / len(pnls) * 100
                avg = total / len(pnls)
                pf = sum(wins) / abs(sum(losses)) if losses and sum(losses) != 0 else float("inf")

                eq = peak = dd = 0.0
                for p in pnls:
                    eq += p
                    peak = max(peak, eq)
                    dd = max(dd, peak - eq)

                print(
                    f"  {asset:<5} {strat_label:<12}  {w:>3}  {len(pnls):>6}  {wr:>7.0f}%  "
                    f"{total*100:>+9.2f}$  {avg*100:>+7.2f}$  {pf:>6.2f}  {dd*100:>7.2f}$"
                )

    # Exit reason breakdown
    print("\n  Exit reasons across all trades:")
    from collections import Counter
    reason_counts: Counter = Counter()
    for _, _, _, _, r in all_trade_results:
        reason_counts[r.exit_reason] += 1
    for reason, cnt in reason_counts.most_common():
        print(f"    {reason:<28} {cnt:>3}  ({cnt/len(all_trade_results)*100:.0f}%)")

    # Per-day direction summary
    print("\n  Per-day direction and entry time:")
    print(
        f"  {'Asset':<5} {'Date':>12}  {'VIX':>5}  {'Gap%':>7}  "
        f"{'Dir':>4}  {'Entry':>5}  {'Struct':>18}  {'PnL':>8}"
    )
    print(f"  {'─'*5} {'─'*12}  {'─'*5}  {'─'*7}  {'─'*4}  {'─'*5}  {'─'*18}  {'─'*8}")
    for date, strat, w, asst, r in all_trade_results:
        et = r.entry_time.astimezone(EASTERN).strftime("%H:%M") if r.entry_time else "--"
        struct = f"{r.center_strike-w:.0f}/{r.center_strike:.0f}/{r.center_strike+w:.0f}"
        print(
            f"  {asst:<5} {str(date):>12}  {'?':>5}  {'?':>7}  "
            f"{r.direction:>4}  {et:>5}  {struct:>18}  {r.pnl*100:>+7.2f}$"
        )

    print()


if __name__ == "__main__":
    asyncio.run(main())
