# Backtesting and Research Reference

Detailed backtest, research-core, and report commands moved out of the top-level README. See the [README](../README.md) for the overview.

## Backtesting and research

For historical-data inventory and the offline SPXW session quality ledger, see
[Historical data management](data-management.md).

Local ThetaData Parquet import, input audits, offline replay and explicit 1-DTE
lifecycles are documented in [Offline ThetaData research](research/thetadata-local-backtesting.md).

The [2026-10-01 completion record](research/thetadata-backtesting-completion-2026-10-01.md)
records the durable 585-session SPXW development baseline, quality checks, and
reproduction commands.

Before proposing new XSP butterfly experiments, read the
[completed XSP research record](research/xsp-independent-research-2026-11-12.md)
for tested ideas, rejected results, and remaining evidence gaps.

There are two tools, with separate jobs:

- **The research core** (`python -m butterfly_guy.research`) is where SPX rule research happens: comparing variants, testing hypotheses, and the holdout protocol.
- **`run_backtest_db.py`** is the live-parity reference. It replays TimescaleDB history through the same strategy components the live system uses.

Stored SPX chains start on 2026-03-13. Earlier dates have no recorded chains to replay.

### Research core

The research core lives in `src/butterfly_guy/research/`. It replays a read-only Parquet export of the recorded chains (or vendor history) with the live entry selection and profit policy.

Every variant is scored against a baseline on the same sessions, with:
- stressed accounting and zero P&L on no-trade days;
- a paired day-block bootstrap and H1/H2 splits;
- top-3-removed P&L;
- near-tied-fly robustness.

Variants are named catalog entries with stable hashes, and each evaluation is recorded in an append-only registry under `reports/research/registry/`.

```bash
uv run python -m butterfly_guy.research export --start 2026-03-13 --end 2026-09-25
uv run python -m butterfly_guy.research catalog
uv run python -m butterfly_guy.research run --variants E0,X1,R1 --baseline E0
```

See [docs/research/research-core.md](research/research-core.md) for profiles, parity with the frozen replay, vendor history, the sealed holdout, and reproduction hashes.

### Live-parity replay

```bash
# One day, or a date range
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-06-03 2026-06-03 --asset SPX
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-03-13 2026-09-18 --asset SPX

# Compare midpoint, executable bid/ask, and bid/ask plus $0.05 slippage
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-03-13 2026-09-18 \
  --asset SPX --execution-accounting-report

# Same backtest inside the running container
docker exec butterfly_spx_app python -m butterfly_guy.scripts.run_backtest_db 2026-05-05 2026-05-05 --asset SPX
```

`--asset NDX` and `--asset XSP` also work, but treat them as experimental.

The DB replay shares runtime candidate selection and models the configured exit rules.
Its baseline books the entry at the selection mark plus modeled fees and optional
slippage. The SPX paper service fills at the observed ask subject to its submitted
limit and the debit ceiling configured in Compose. The execution accounting report
reprices a fixed set of replay trades. Its results measure fill-price sensitivity
with entry eligibility held constant.

**Legacy parameter sweep (NDX and XSP only).** `--sweep` grids comma-separated parameters, prices fills at the midpoint, and ranks combos by per-trade Sharpe on the same sample it evaluates. Treat its winners as hypotheses only. It is refused for SPX, which uses the research core instead:

```bash
uv run python src/butterfly_guy/scripts/run_backtest_db.py --asset NDX --sweep --wing 25,50,75
```

> These are legacy paths with their own defaults, and are not live-parity evidence:
> - `run_entry_analysis.py`;
> - `run_classifier_sweep.py` (synthetic Black–Scholes chains over CSV history);
> - `discover_options_strategy.py` (the July 2026 discovery pass, superseded for SPX by the research core's holdout protocol);
> - `SimulationEngine.simulate_day()`.

### Safeguards against misleading results

- **No lookahead.** VIX inputs are limited to values known at the simulated decision time.
- **Asset identity.** Chain caches are partitioned by asset, so SPX, NDX, and XSP data never mix.
- **Incomplete sessions.** Sessions that end before 15:00 ET are excluded rather than given a made-up exit.
- **Cash settlement.** Positions held to the close settle at intrinsic value against the official index close, using the same function as the paper runtime. Settlement has no exit fill, slippage, or closing commission.
- **Missing settlement.** A held position with no same-session close is excluded. `--legacy-end-of-day-mark` restores the old final-mark fallback, for diagnostic comparison only.
- **Execution accounting.** `--execution-accounting-report` keeps decisions on the midpoint model, then:
  - prices entries at the outer-leg asks and twice the center bid,
  - prices exits at the outer-leg bids and twice the center ask,
  - charges the asset's configured paper fee per contract per side.

  The stress case applies 0.05 option points of adverse slippage to each contract fill.
  Missing or crossed entry markets are reported and excluded. For intraday exits the
  report looks for the next executable snapshot.
- **Reproducibility.** Research-core runs record the dataset hash, variant definition hashes, Git SHA and config hash. Legacy sweep CSVs record the Git SHA, command, config, data coverage, exposure, expectancy, average win and loss, and cost drag.

### Inspection and reports

```bash
uv run python src/butterfly_guy/scripts/inspect_entry.py 2026-06-03
uv run python src/butterfly_guy/scripts/inspect_entry.py 2026-06-03 --method VIX
uv run python src/butterfly_guy/scripts/report_trade_ladders.py 2026-05-20 --underlying SPX
uv run python src/butterfly_guy/scripts/report_selection_parity.py 2026-05-15 2026-05-29 --asset SPX
uv run python src/butterfly_guy/scripts/report_exit_mark_parity.py --trade-id 87
uv run python src/butterfly_guy/scripts/generate_live_performance.py
```

SPX live-pilot reports (all read-only):

```bash
# Mid-walk entry/exit pricing against its stop rules; reads the live DB
docker exec -i butterfly_spx_app python - < tools/spx_live_pricing_report.py

# Live entry vs. the VIX-scenario pick from the same first candidate scan
PYTHONPATH=src:. .venv/bin/python -m tools.spx_vix_shadow run YYYY-MM-DD --out DIR
```

`tools/report_spx_live_test.py` is the redacted evidence export that `closeout.sh` runs
inside the live container.
