# Preregistration — SPX regime adaptation prospective v3

**Protocol:** `spx-regime-adaptation-prospective-v3`  
**Status:** frozen offline research; no order submission, no deployment change.  
**Authority:** the machine-readable `reports/research/spx-regime-adaptation-prospective-v3/protocol.json` records the actual UTC freeze timestamp, cohort start date, and frozen hashes in `manifest.json`. Only US trading sessions whose 09:30 ET open is strictly after the freeze timestamp enter the prospective cohort. The 2026-12-21 `spx_subminute_v1` archive and all earlier evidence are development fixtures only.

**Revision record (before scoring):** v1 and v2 are preserved and unmodified. v3 fixes three residual issues found before any prospective session: (1) a revised RMS observation for an existing date replaces the prior record and writes an attribution entry to `state-observation-revisions.jsonl` instead of being ignored; (2) the top-three robustness check removes only the three largest positive (favorable) paired contributions; (3) every non-fixture run and report enforces the frozen manifest hashes for protocol, preregistration, config, calendar, and recorded source files, failing closed on mismatch. Trial arms, economics, entry/exit rules, stopping thresholds, and v2 state/metric fixes are unchanged.

## Hypothesis and prior evidence

The retrospective studies found that H2 offered moderate intraday exits more often but deep central-tent visits less often, and that prior-session RMS switches did not generalize across older and recorded history. The prospective question is whether a causal prior-state exit switch or a closer-anchor placement switch improves paired net results on fresh five-second quote paths without sacrificing baseline winners. The prior verdict remains **insufficient evidence for promotion**; this study can demonstrate either benefit or failure.

## Data and causal state

- Entry, monitoring, and settlement decisions use `spx_subminute_v1` archives loaded through `load_subminute_session` and the canonical quote/timing validators.
- Archive eligibility requires: valid manifest and compressed SHA-256; matching session key/schema `spx_subminute_v1`; five-second cadence; receipt timestamps covering the entry window and scheduled close (including 13:00 ET early closes from the repository event calendar); daily open and prior close; zero truncated lines; and gap-direction leg coverage. Receipt-time cadence tolerance is 15 seconds and edge tolerance is 10 seconds.
- Every decision uses only market data received at or before that decision. The common monitoring clock is the archived receipt-time five-second stream. Missing quotes, stale quotes, unlisted legs, gaps, and uncertainty are preserved; unknown outcomes are unresolved, never zero.
- Official SPX close: manifest `official_close` or the study `official-closes.json`. A missing official close remains pending/unresolved and is never replaced by final intraday spot.
- State definition: `sigma = 1.25 * ATM straddle midpoint` at the first valid 10:00–10:15 ET snapshot; `z = (official SPX close - snapshot spot) / sigma`. RMS10/RMS20 use the preceding 10/20 usable completed observations with full warmup. A gap exceeding 14 calendar days between any adjacent valid observations, or between the last observation and the session, clears the history run; old observations cannot bridge the gap. A close whose recorded availability is on or after the decision date, or whose availability timestamp is after the decision, is excluded. Every contribution must be available strictly before the evaluated entry.
- The canonical source for prospective state observations is two-sided minute Schwab chain evidence (`Dataset`/`SessionLoader` style). The verified 2026 recorded observation journal is reused as pre-cohort warmup where chronologically applicable. A five-second gap-side archive that omits the ATM call/put pair cannot supply the state input. Missing state is logged as unknown and uses E0; it is not imputed.

## Frozen families (entire trial budget)

### Exit family — same independently chosen, filled one-lot E0 entry

- `E0`: peak-trailer drawdown thresholds 60% morning / 90% late morning / 75% afternoon.
- `TIGHT`: 60% / 60% / 60%, otherwise identical.
- `RMS10_TIGHT`: TIGHT for the entire position if causal prior-ten-observation RMS is below 0.85 at entry; otherwise E0. Unknown state uses E0 and is logged. No intra-session retuning.

All three arms share the same entry decision, strikes, fill timestamp, debit, initial peak basis, and monitor clock. The peak starts at filled debit + opening fee (0.0488 points) and updates only on complete causal observations. The canonical monitor is applied on the receipt-time clock; a development-fixture parity test against the December 22 monitor semantics must pass before freeze.

### Placement family — all with E0 exit management

- `E0`: existing gap-direction VIX placement and real-VIX width bucket.
- `CLOSER`: 0.8 times the VIX-implied center anchor with real-VIX width bucket, width caps, RR floor, entry window, and actual selector preserved.
- `RMS20_CLOSER`: CLOSER only when prior-twenty-observation RMS is below 0.85; otherwise E0, including unknown state.

Each selection locks the first qualifying fly and uses the December 22 capped touch-entry protocol: 120 seconds or the end of the entry window if earlier; no reselect; valid 0.05-point net limit; width cap; width/9 RR limit; common $500 all-in one-lot risk ceiling reserving the 0.20-point adverse entry charge and $4.88 opening fee. A modeled fill pays the limit when a complete, uncrossed, causal quote touches it. A complete observed non-touch is a confirmed no-trade. Inadequate evidence remains unresolved. Mark-qualified but unfillable candidates remain in the journal. The cap is a research assumption only.

The E0 entry used by the exit family is the exact filled E0 entry from the placement family, so duplicate simulations agree exactly.

No narrower widths, SVI, alternative state thresholds, optimizers, combined adaptive entry-and-exit arms, or new hypotheses are permitted during the cohort.

## Execution and measurement

- One SPX fly, $100 multiplier, four contracts per side, $1.22 per contract ($4.88 opening fee, 0.0488 option points), $0.05 adverse per contract per executed side (0.20 points per side), no closing fee at cash settlement.
- One cash ledger per arm with exact entry debit and exit credit, applying each cost once.
- Primary positive-credit sensitivity: after a fixed signal, first complete executable closing bid covering the 0.20-point stress, 0.0488-point closing fee, and at least 0.05 points net within 120 seconds or scheduled close. If that window is fully observed and no touch occurs, keep the position to settlement. Inadequate coverage is `unresolved_exit`.
- Delayed positive-credit sensitivity starts one completed observation later with the same deadline.
- Historical midpoint, marketable, stressed, and stressed-delayed comparators use the same decision prices and cash flows. Modeled deterministic touches are distinguished from actual broker fills.

## Eligibility, journals, and stop rule

- Eligibility is determined from objective archive/source coverage independently of eventual payoff. Unresolved outcomes remain in the denominator and unresolved journal. Priced and common-paired subsets are reported separately.
- Per-session results are keyed by date, protocol version, and evidence hash, stored atomically and append-only. Identical inputs are idempotent. Revised closes, late archives, or revised prior-state evidence create a new evidence hash and a new attributable revision while retaining the original. Revised RMS observations replace the dated state row and are retained in a separate revision log. The frozen stopping rule halts automatic and explicit processing of subsequent sessions once the checkpoint or 120-session stop is reached. Before evaluation or reporting, the evaluator verifies the frozen manifest hashes and fails closed if any frozen source, config, calendar, preregistration, or protocol hash differs.
- The coverage ledger covers every trading session since the frozen start and distinguishes absent archive, incomplete manifest, incomplete leg coverage, missing RMS state, confirmed no-entry, unresolved entry/exit, cash settlement, and closed priced trade.
- Checkpoint is the first session with all of: at least 60 eligible sessions, at least 20 RMS10-active eligible opportunities, and at least 10 baseline large winners (E0 primary modeled net >= $500). Stop at 120 eligible sessions if unmet or the comparison cannot be resolved adequately and report insufficient evidence. Interim runs cannot select settings, change thresholds, choose a verdict horizon, or activate trading.

## Comparison metrics and provisional promotion criteria

Score each exit switch against both E0 and fixed TIGHT, and each placement switch against both capped E0 and fixed CLOSER. Report paired dollars per eligible opportunity, per completed trade, and per initial-risk debit; gross win/loss; mean winners and losers; profit factor; closed-session realized drawdown; exposure; entry eligibility and fill counts; fees/spread/stress drag; activation counts and dates; top-winner concentration; and retained baseline winning dollars. Report active and clear-state results separately. Retention is capped at each baseline winner's positive dollars so new wins cannot hide sacrificed baseline winners. Use a five-session moving-block bootstrap (5,000 draws, fixed seed 20261223, 90% interval), remove the three largest favorable paired contributions, and report random same-action-count and exposure/risk-reduction expectations.

Promotion requires all of: positive incremental net under primary positive-credit, stressed, and delayed models; improvement over the equivalent fixed-setting arm; improved net and closed-session drawdown in the causally defined weak state; retention of at least 90% of materially positive baseline clear-state net; retention of at least 90% of baseline large-winner dollars for both exit-policy and placement-policy arms; positive incremental net after removing the three largest favorable paired contributions; credible capped risk/fill evidence; and a paired interval supporting the claimed advantage. Required reporting includes paired dollars per eligible opportunity, per completed trade, and per initial-risk debit; gross win/loss, mean winners/losers, profit factor, closed-session realized drawdown, exposure, entry eligibility/fill counts, fees/spread/stress drag, activation counts and dates, top-winner concentration, retained baseline winning dollars, active and clear-state subsets, random same-action-count expectations, and exposure/risk-reduction expectations. A failing or unstable result supports reject, refine, or insufficient evidence. Promotion is at most a proposed separately authorized paper-trade candidate. Any verdict must discuss the prior older-history failure.
