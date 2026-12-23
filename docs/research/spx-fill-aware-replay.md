# SPX 0-DTE Fill-Aware Offline Replay

`src/butterfly_guy/research/fill_aware/` implements a separate offline, causal,
fill-aware replay engine for SPX 0-DTE butterflies. It leaves `run_backtest_db.py`,
`SimulationEngine`, `research/simulate.py` (`E0`), `research/accounting.py`, the
research registry, and sealed holdout data (`data/thetadata_sealed/`) untouched.

## Architecture & Two Replay Modes

1. **Recorded reconstruction (`reconstruct`)**
   - Takes the recorded `FlySpec`, broker entry fill debit & timestamp, broker
     orders/intents/transactions, and observed quote stream (`monitoring_leg_quotes`
     or `minute_db_stream`).
   - Independently evaluates `ProfitStateMachine` without feeding recorded exit
     signals into decision logic, then compares computed signals against recorded
     signals strictly post-evaluation.
   - Reconciles posted Schwab `transferItems` cash, fees, and signed leg inventory
     separately via `posted_trade_accounting` and raw leg verification.
   - Explicitly isolates operator `manual_close` interventions, monitor halts
     (`cash_settled`), `confirmed_no_entry`, and missing coverage windows.

2. **Independent simulation (`simulate`)**
   - Consumes `SimulationInput` containing **only** pre-open configuration
     (`SessionProfile`) and causal market observations (`ChainSnapshot`,
     `daily_open`, `prev_close_bars`, `official_close` used only at settlement).
   - Zero live trade IDs, live selected symbols, live fills, or recorded exit
     signals are present in `SimulationInput`.
   - Supports causal availability (`wait_for_complete`, `fixed_clock_causal`) and the
     recorded-time comparison (`recorded_snapshot_ts`), ET session & early-close calendars,
     previous-trading-day filtering, live debit caps on **submitted limits**
     (never blanket-filtering quoted asks during `mid_walk`), locked vs reselected
     retries, deterministic quote-based fills (`touch_only` vs
     `mid_cross_deterministic`), fill-initialized `ProfitStateMachine` management,
     exit order ladders with residual exposure if unfilled, and single-booked cash
     accounting (`fee_status="estimated"`).

## Modules

| Module | Ownership |
|---|---|
| `models.py` | Shared contracts, `FlySpec`, `ScenarioConfig`, `SimulationInput`, `RecordedSessionEvidence`, `ReplayEvent`, `assert_redacted` |
| `timing.py` | UTC/ET calendar & early closes, snapshot availability (`receipt_ts`), quote validation, causal downsampling, `prev_close` policies |
| `evidence.py` | Audit manifest SHA-256 verification, Dec 1 fixture loader, standalone JSON / `mini_spx` Parquet loaders, deduplicated pilot bundle loader |
| `selection.py` | Gap/VIX direction & width selection, locked-fly repricing, shortlist reranking, limit-cap enforcement |
| `execution.py` | Entry/exit order-walk lifecycle, deterministic fill policies, coverage separation (`inadequate_coverage` vs `unfilled_observed_no_cross`), negative-bid non-fill guard |
| `position.py` | Causal monitoring, `ProfitStateMachine` arming policies (Finding 13), Finding 11 delay ablation, exit execution callback, EOD settlement |
| `accounting.py` | Single-booked posted cash reconciliation & simulated cash ledger |
| `engine.py` | `run_recorded_reconstruction` and `run_independent_simulation` orchestrators |
| `comparison.py` | 12-session pilot comparison, event-defined cohorts, single-axis ablations, CSV/JSONL/JSON/Markdown writer |
| `cli.py` | CLI entry points (`butterfly_guy.research fill-aware` and `butterfly_guy.research.fill_aware`) |

## CLI Commands

```bash
# Mode 1: Recorded reconstruction on portable Dec 1 fixture
uv run python -m butterfly_guy.research fill-aware reconstruct \
  --fixture-evidence tests/fixtures/execution/spx_live_20261201.json \
  --fixture-paths tests/fixtures/execution/spx_live_20261201_paths.json \
  --out /tmp/fill_aware_dec01

# Mode 2: Independent simulation on standalone mini_spx session (no audit row)
uv run python -m butterfly_guy.research fill-aware simulate \
  --dataset-dir tests/fixtures/research/mini_spx \
  --date 2026-04-16 \
  --out /tmp/fill_aware_sim

# Mode 2: Independent simulation on 5s unconditional spx_subminute_v1 archive
uv run python -m butterfly_guy.research fill-aware simulate \
  --subminute-dir data/spx-subminute \
  --date 2026-12-21 \
  --profile-overrides docs/research/prereg/spx-fill-aware-v1-profile.json \
  --fill-policy touch_only \
  --out /tmp/fill_aware_sim_5s

# Full 12-session pilot comparison (opt-in local audit directory)
uv run python -m butterfly_guy.research fill-aware compare \
  --audit-root /mnt/Repos/Trading/Butterflyguy/reports/research/spx-live-replay-audit/20261218T0500Z \
  --out reports/research/spx-fill-aware-replay \
  --run-id 20261218T0915Z
```

## Polling, execution and coverage

In `downsample_1m_le`, the minute boundary is the decision time. The original
receipt time stays on the quote. Every leg must still be fresh at the poll.
The last incomplete minute is excluded. Execution retains the original quote
stream so an order can fill between polls.

Conflicting quotes for one contract, or conflicting chains with the same
snapshot and receipt times, cannot establish an entry fill. If invalid data
prevents selection or any submitted entry step lacks valid observations and
no fill is established, the outcome stays unresolved. A confirmed debit-cap
block or fully observed non-cross can book zero. Reports separate resolved
subtotals from full-session totals and label incomplete scenarios.

At equal timestamps the ledger orders the signal, execution or settlement,
and accounting in causal order. Open positions retain unknown cash at the
session cutoff.

## Availability-time evidence

The collector's pass-start stamp remains the join key for historical data and
frozen reproductions. For receipt-time scenarios, the replay uses the maximum
of chain, spot and VIX fetch completion times. The audit loader also waits for
the actual fetch completion of the selected VIX observation, including when it
comes from an earlier collection pass. Missing or inconsistent completion
metadata makes the observation a timing proxy; the resulting replay is a
sensitivity estimate with unverified availability. The recorded-time scenario
continues to use the original pass labels.

The December 22 correction applies to exploratory replay from the working
source. Registered prospective fill-aware v1 runs use the original
`prereg/spx-fill-aware-v1` tag and its fixed inputs.

## Coverage & Uncertainty Notes

- Unconditional market chains in `chains_full_pilot.json.gz` are 1-minute snapshots,
  so sub-minute `mid_walk` entry/exit steps often span zero fresh snapshots
  (`inadequate_coverage` under `touch_only` when the submit quote does not cross).
- `tests/fixtures/execution/spx_live_20261201.json` stores `per_width_bests`
  shortlists rather than the full live entry chain.
- `post_exit_leg_quotes` is unavailable on `2026-11-16` and `2026-11-19`, and on
  `2026-11-19` `monitoring_leg_quotes` ended at poll 410 (`15:19:50Z`) prior to the
  `15:19:53.958Z` `pending_exit` trigger.
- Modeled fills (`hypothetical=True`) are never treated as observed broker fills
  and never inherit live realized cash.

## Unseen-Session Validation Protocol (Pre-Registered / Offline)

1. Freeze `SessionProfile`, `ScenarioConfig`, and deterministic fill policy before
   the session open (no post-hoc tuning).
2. Record full `chain_snapshot_meta` availability timestamps and post-exit quotes
   through scheduled close (`16:00 ET`, or `13:00 ET` on early closes).
3. Evaluate prospectively across `N >= 15` non-manual automated pilot sessions on:
   - Entry eligibility / trade-action agreement,
   - Entry fill rate and signed entry adverse cost (`fill - selection_mark`),
   - Exit signal reason & timestamp agreement on matched flies,
   - Net cash P&L calibration error after confirmed Schwab fees.

Frozen v1 (2026-12-20): `docs/research/prereg/spx-fill-aware-v1.md`.

## Live entry-selection parity

`python -m butterfly_guy.research.entry_parity` re-runs the engine's selection on the chain
the live bot captured at each entry step and compares it with the bot's `entry_attempts`
(fly, limit, per-width shortlist). It is read-only and sits outside the frozen v1 engine.
Each step is evaluated twice:

- `engine` applies the engine's 180 s quote-age rule.
- `live_filter` keeps only the legs live accepts (`valid_pilot_leg`, 10 s quote age).

A step that matches only under `live_filter` points at a quote-filter difference, not at
ranking logic. Inputs after a session (needs release ≥ 4c013ba; the capture requires
`record_live_execution`):

```bash
D=2026-12-21; S=/opt/butterflyguy-releases/spx-live-$D-<sha7>
scp helios:/opt/butterflyguy/data/chains-live/SPX/entry/$D.jsonl /tmp/entry-$D.jsonl
scp "helios:$S/evidence-*/evidence.redacted.json" /tmp/evidence-$D.json
uv run python -m butterfly_guy.research.entry_parity \
  --entry-journal /tmp/entry-$D.jsonl --evidence /tmp/evidence-$D.json \
  --out reports/research/spx-entry-parity/$D.json
```
