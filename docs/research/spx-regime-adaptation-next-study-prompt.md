# Research task prompt — adaptive SPX 0-DTE butterfly settings

Prepared December 21, 2026 for a fresh research session in `/mnt/Repos/Trading/Butterflyguy`. Read `AGENTS.md`, the trading-strategy-research skill, and the current research-core documentation before working.

## Objective

Continue the SPX regime-adaptation research begun on December 21. Determine whether we can recognize economically meaningful market conditions in time to change how we select and manage our 0-DTE butterflies, reduce periods of sustained poor performance such as H2 of 2026, and retain the outsized winners that drive returns during favorable periods such as H1 and H3.

We want actual evidence of **which settings should change, under what observable conditions, and when to return to the standard settings**. The goal is improved net expectancy and drawdown over a good fixed strategy across market conditions, with consistent treatment of debit risk, fees, spreads, and execution uncertainty.

This task is exploratory offline strategy research. Preserve the current runtime strategy, configuration, risk limits, credentials, services, prospective cohort definitions, and historical evidence. Use new research artifacts and isolated research-only implementations where appropriate. Any live or paper activation would be a separate owner decision.

## Required reading and existing evidence

Start with these files so the new study builds on the work already completed.

- `reports/spx_realized_vs_implied_9mo_2026-12-21.html` — the original nine-month market and recorded-performance diagnostic.
- `reports/research/spx-regime-adaptation-20261221/report.html` and `report.md` — the complete follow-up study, including every tested policy, paired comparisons, figures and interpretation.
- `reports/research/spx-regime-adaptation-20261221/plan.md` and `study-manifest.json` — hypotheses, data hashes, study design and documented follow-ups.
- `docs/research/strategy-discovery-journal.md`, especially the September 25 low-VIX and H2 diagnosis, prior placement and exit experiments, and later research.
- `docs/research/spx-activation-study-2026-10-18.md` — the earlier activation-filter study and its failed generalization checks.
- `docs/research/research-core.md` and `docs/research/spx-fill-aware-replay.md` — canonical replay architecture and execution limitations.
- `docs/research/monitor-cadence-exit-design-results.md` and `docs/research/exit-ladder-pricing-results.md` — relevant monitoring and execution evidence.
- `reports/research/spx-placement-20261123/run-01/plan.json`, plus that study's `report.html` and `summary.json` for the earlier placement comparisons.
- `docs/research/svi-smile-study-prompt.md` and the SVI study's resulting evidence, if completed and available. Use verified quote-quality results where relevant to explaining noisy excursions and exit triggers.

The following are the main machine-readable artifacts in `reports/research/spx-regime-adaptation-20261221/`.

| Artifact | Purpose |
|---|---|
| `report-data.json`, `recorded-entries.json` | Source market observations and 174 booked trades, including actual entry/exit times, prices and strikes |
| `recorded-daily.csv`, `historical-daily.csv`, `diagnostic.json` | Causal rolling regime state, recorded P&L, earlier historical baseline P&L and veto results |
| `actual-entry-exit-replay.csv`, `actual-entry-session-vectors.csv`, `actual-entry-exit-summary.json` | Same-entry exit comparisons |
| `recorded-replay-sessions.csv`, `recorded-replay-summary.json`, `recorded/trades.jsonl` | Uniform recorded-chain strategy replay |
| `older-replay-sessions.csv`, `older-replay-summary.json`, `development/`, `older-validation/` | Uniform older vendor-history replays |
| `diagnostic.py`, `replay.py`, `replay-original.py`, `actual_entries.py`, `summarize_replay.py`, `summarize_actual.py` | Reproducible implementations of the preceding study |

Reuse these files and the canonical market, session-loading, entry-selection, monitoring and accounting logic. Verify dataset and artifact hashes before trusting results. If recalculating existing tables, follow the reproduction commands in the prior report.

## What we already discovered

### H2 was a deterioration in payout quality

The period definitions are specific to the December 21 report.

| Phase | Date range | Usable market observations | Recorded trades | Recorded P&L | Approximate landing rate | Average profitable trade |
|---|---|---:|---:|---:|---:|---:|
| H1 | Mar 13–Jun 18 | 61 | 55 | +$3,285 | 23% | $899 |
| H2 | Jun 19–Sep 21 | 60 | 59 | −$2,254 | 12% | $452 |
| H3 | Sep 22–Dec 18 | 63 | 60 | +$12,009 | 22% | $1,094 |

Average losing trades were approximately $150–153 throughout. H2 and H1 had 11 winners each. The size and frequency of large winners drove the major performance difference.

The original measure is

```
sigma_10 = 1.25 × ATM straddle midpoint at the report's first 10:00–10:15 ET snapshot
z = (official SPX close − spot at that snapshot) / sigma_10
directional_z = sign(opening gap) × z
```

The broad proxy target zone is 0.9 ≤ directional_z ≤ 2.3. H2 closed in the gap direction on 38 of 60 observed sessions, and 29 had a favorable directional move smaller than 0.9σ, compared with 19 in H1 and 22 in H3. RMS z was 1.03, 0.93 and 1.22 respectively. October still made $4,717 of recorded profit at RMS z of 0.93.

Comparing official closes against **actual traded strike geometry** was particularly informative.

| Phase | Trades matched to close observations | Inside actual wings | Settlement worth at least half the wing width | Mean settlement / width | Mean booked debit / width |
|---|---:|---:|---:|---:|---:|
| H1 | 54 | 11 | 8 | 12.5% | 9.3% |
| H2 | 59 | 13 | 3 | 6.7% | 9.2% |
| H3 | 60 | 15 | 7 | 11.6% | 9.2% |

H2 produced a similar proportion of closes inside the purchased flies' wings, with fewer valuable central landings. Test whether the same phenomenon explains the intraday peak-value distribution and realistic exit opportunities.

### When a regime warning would have fired

The original warnings used prior completed observations only. Each had a full-window warmup; gaps of more than 14 calendar days reset the history.

| Signal | First H2 action | H2 observations completed before action | H2 P&L before action | H2 change from vetoing trades | H3 change |
|---|---|---:|---:|---:|---:|
| RMS10 < 0.85 | Jul 8 | 11 | +$134 | +$854 | +$402 |
| Prior 20-observation P&L < $0 | Jul 17 | 18 | −$459 | +$26 | −$2,034 |
| RMS20 < 0.85 | Jul 20 | 19 | −$862 | −$201 | $0 |
| LAND20 ≤ 10% | Jul 29 | 26 | −$1,658 | −$64 | −$3,955 |

Key dates to investigate:

- June 10 made $1,252 even though the low-landing-rate signal was active.
- August 3 made $2,241 during H2 while all five tested warnings were active.
- September 21's favorable 2.803σ displacement caused the next morning's RMS10 to jump from 0.66 to 1.10. This cleared the RMS alarms before the recovery winners on September 23 (+$1,196) and October 5 (+$1,693).
- Low-landing-rate and trailing-P&L vetoes lagged the recovery and missed those two winners.
- RMS10 vetoing improved recorded 2026 P&L by $2,644 across 48 skipped trades. In the older baseline journal it improved net by only $371 while skipping 266 trades. Randomly skipping the same number of opportunities from that losing older baseline had an expected improvement of approximately $12,708.

Conditional next-session outcomes also undermine the simple forecast that a recently quiet period stays quiet. For recorded 2026, prior RMS10 warning days subsequently had RMS z 1.11 versus 1.07 on clear days. In the older journal the corresponding values were 1.10 versus 1.03, and landing rates were 20.3% versus 15.8%. Treat these thresholds as retrospective exploratory comparators, and investigate whether the conditional distribution of strategy payouts is predictable.

### A promising 2026 adaptive exit, with a failed older-history check

The strongest targeted test held the original 174 booked trade entries fixed, including times, geometry and debits, and replayed exits under consistent costs. E0 uses the standard 60% / 90% / 75% morning, late-morning and afternoon peak drawdown thresholds. TIGHT uses 60% in all three time regimes. TP2 adds a profit-taking exit at twice entry value before E0's trailer. X1 holds to cash settlement. RMS10_TIGHT switches to TIGHT only when the previous 10 usable observations' RMS z was below 0.85.

| Same-entry exit policy | H1 | H2 | H3 | All |
|---|---:|---:|---:|---:|
| E0 | +$5,781 | −$4,523 | +$9,133 | +$10,390 |
| TIGHT | +$1,683 | −$2,007 | +$8,332 | +$8,008 |
| TP2 | −$902 | −$918 | +$2,208 | +$389 |
| X1 | +$4,820 | −$4,570 | +$5,273 | +$5,523 |
| RMS20_TIGHT | +$5,781 | −$3,383 | +$9,133 | +$11,530 |
| RMS10_TIGHT | +$5,781 | −$2,927 | +$9,178 | +$12,032 |
| RMS10_TP2 | +$4,413 | −$2,209 | +$10,378 | +$12,582 |

RMS10_TIGHT reduced simulated H2 losses by $1,596 (35%) and increased H3 profit by $45. Its full-sample improvement was $1,641, $1,911 under delayed exit stress, and $961 after excluding its three largest positive paired session contributions. The descriptive paired five-session-block bootstrap 90% interval was +$512 to +$2,991.

On October 30, unconditional TIGHT cut the simulated $2,212 settlement winner to approximately $104. The RMS10 signal was clear, so the adaptive policy retained the baseline winner. TP2 markedly reduced H2 losses while giving up many outsized H1 and H3 gains.

The separate uniform current-config replay also supported the H2 exit hypothesis. RMS10_TIGHT improved H2 by $1,811 and full-period net by $1,910, with essentially unchanged H3 P&L. However, in the older 942-session 2022–2025 uniform replay, RMS10_TIGHT worsened E0 by $6,009 and RMS20_TIGHT worsened it by $5,339. LAND20_TIGHT worsened it by $8,419. The 2026 rule therefore remains a research hypothesis.

The older E0 baseline itself lost $43,427 under stressed fills; holding every trade reduced that loss to $10,464. Static X1 reduced 2026 same-entry profits by $4,867. Investigate the difference between execution-cost savings and conditional strategy behavior, including the different quote sources and monitoring resolution.

### Entry placement is a second promising mechanism

The uniform replay tested CLOSER, a 20% reduction in VIX-anchored center distance with the real-VIX width bucket, minimum reward/risk, debit caps and entry window preserved. It took 161 trades compared with E0's 181. Static CLOSER improved H2 by $4,216 and H3 by $6,734 while reducing H1 by $7,808. RMS20_CLOSER improved H2 by $1,542, had zero H3 change, and improved older net by $753. Its older evidence was weak and sensitive to individual paired contributions.

Entry qualification and achievable debit are particularly important here. Moving closer changes both the probability and magnitude of payouts, along with the cost of acquiring that exposure. A closer mark-selected candidate may be unavailable at the permitted executable debit.

### Important replay limitations we need to resolve

The recorded journal and uniform backtest represent different historical entry decisions, monitoring clocks, configurations and fills. In H3, uniform E0 matched the actual trade's direction, center and width on just 27 of 60 trades. Uniform E0 earned approximately $480 stressed, $1,600 marketable and $6,534 midpoint in H3, versus $12,009 recorded. Several large winners, particularly November 17 and December 18, had different strike geometry or exits.

Use same-entry replay as the primary method for isolating exit changes on recorded 2026 opportunities. Use uniform replay for causal entry-setting experiments and cross-period comparisons. Compare an adaptive variant to its appropriate paired baseline within each replay and keep differences between models visible.

The prior study treated marks as decision prices and crossed NBBO plus adverse slippage as a stress model; executable entry debit could exceed the selection cap. The historical market observations include missing sessions and earlier vendor expiration schedules are irregular. All prior history has been inspected. Historical time splits provide retrospective validation and stability checks. Fresh prospective observations are needed for a promotion decision.

## Research workstreams

Proceed through the following stages. Start with the failure analysis and feature evidence, use those results to choose a small, frozen set of tests, and continue through controlled replay and cross-period evaluation. Preserve intermediate and unfavorable results.

### 1. Diagnose why tighter exits work in H2 and fail in older periods

Reproduce the important previous comparisons using the preserved journals. Investigate why adaptive TIGHT gained in 2026 yet lost in the earlier history, including the particular trades that drive the differences.

Build a per-opportunity path analysis using the actual fly where available and uniform E0 entries for the older datasets. For each fly, calculate the following when the required evidence exists.

- Entry debit, width, center distance, near and far wing distances, and current distance to the tent, both in index points and normalized by contemporaneous implied movement.
- Maximum favorable excursion and adverse excursion in SPX price and fly value, with timestamps. Distinguish mark-based and realistically executable favorable excursions.
- Times when the fly first reaches breakeven, 1.5× and 2× entry debit, the inner wing, central half of the tent and center. Record durations and subsequent givebacks.
- Late-morning and afternoon peak-to-current drawdown events; how long a peak persists; how far the underlying moves toward or away from the center after those events.
- Official terminal settlement, actual closed-session P&L, modeled exits, fees, spread, and the counterfactual difference between E0 and alternative exits.
- Quote completeness, leg spreads, stale/crossed markets, suspicious value spikes, entry cost versus executable debit, and how these affect apparent peaks and exit fills.

The aim is to identify which opportunities TIGHT saves, which valuable eventual winners it truncates, and whether those two populations can be distinguished with information available before the exit. Explain the result by year, phase, volatility level, actual fly geometry, entry spread, and monitoring quality. Cross-source comparisons should use matched dates where possible. If the SVI measurement study has established a valid smoothed mark, use it as a diagnostic of quote noise and evaluate any exit rule using realistic executable prices.

Examine August 3 and the major H3 recovery winners, especially September 23, October 5, October 30, November 17 and December 18, alongside representative H2 losers and the largest older winner sacrifices. Include losers and all other opportunities in aggregate conclusions. Report trade counts, top-winner concentration and event timing.

### 2. Improve the definition and detection of the regime

The current regime hypothesis concerns the **conditional distribution of favorable excursions and valuable tent visits relative to the price of the fly**. Volatility level alone is too coarse. Assess whether any simple causal features better identify the conditions in which aggressive exits or different placement help.

Evaluate a small, motivated set of features, which may include:

- Prior-session RMS and robust alternative summaries of gap-aligned displacement, directional favorable excursion, tail exceedance, landing depth and realized/implied movement. Compare short and longer windows; analyze outlier sensitivity (especially September 21).
- At-entry implied movement, the VIX-based expected-move relative to the same-day ATM straddle, available prior-close VIX-family volatility structure, the opening gap, and the direction/range of the completed 09:30–10:00 ET opening session.
- Geometry and price of the actual eligible baseline fly: normalized inner-wing and center distances, debit/width, reward/risk and executable entry spread. Estimate the movement required to reach meaningful value.
- During the position, completed observations of movement toward the tent, peak-value persistence, progress since entry, time remaining and favorable excursion relative to the remaining implied movement and actual strike distances.

Use the first available snapshot at or before each actual decision. The original report allowed 10:00–10:15 ET snapshots; using one of those as a pre-entry feature requires it to have arrived before the trade. Use previous official closes only when available at the decision. Treat future close, future intraday peak, subsequent tent visits, current session realized displacement, and eventual P&L as outcome labels until they become observable. Every online feature should have an explicit availability timestamp; preserve unknowns, early closes and missing observations.

Evaluate the prediction of economically relevant outcomes, including the probability of meaningful favorable excursions, central-tent payoff, large winner and the conditional paired dollar improvement of an alternative exit. Inspect forward calibration, stability across time, false alarms, regime persistence and recovery detection. Compare the information added by state features to simple fixed rules and to entry-time volatility and geometry alone.

Consider simple threshold rules, continuous interpolation or a small interpretable model only when the feature evidence supports it. An adaptive controller may use a slow prior-market state for context and update during the session based on observable path evidence. Test whether a faster release condition can preserve the first winners of a recovery. Before choosing a policy, record the exact signal, activation/deactivation thresholds, warmup, missing-data behavior and decision timestamp.

### 3. Refine exit policies first

The leading hypothesis is that the existing late-morning 90% and afternoon 75% drawdown thresholds give back too much achievable value in low-excursion conditions, while the looser trailer protects the strategy's rare big winners when the fly can approach the center.

Compare, at a minimum, the prior E0, TIGHT, RMS10_TIGHT and RMS20_TIGHT as already-tested benchmarks. Include the existing 2×-take-profit and settlement-only diagnostics where useful. Use the previous results as fixed reference comparisons.

Based on the mechanism and feature analysis, pre-specify a bounded set of new alternatives. Candidate directions include:

- Tighten only the late-morning or only the afternoon drawdown threshold. Separate the effect of each setting before trying their interaction.
- Apply a tighter trail only when a fly has shown a modest favorable excursion but has made limited underlying progress toward the tent. Allow the standard looser trail when the position reaches a meaningful favorable location or value.
- Use one causal state at entry to select the exit settings, or update the policy intra-session using completed observations and explicit state-transition rules. Compare these forms of adaptation and keep the decision clock and peak-state semantics consistent.

Freeze the selected thresholds and physical interpretation before running evaluation windows. Give each adaptive exit a corresponding fixed-setting baseline so gains from the setting itself can be distinguished from gains from state-dependent switching. Use the existing profit policy and monitor semantics where possible. If the alternative uses a different mark source, ensure both the candidate and its appropriate baseline receive the same measurement improvement.

Reconstruct realistic exit signal times and fill windows. Compare booked-entry replays first, then repeat the justified alternatives using the uniform replay. Include spread and delayed-fill stress and verify whether noisy peaks or incomplete legs explain apparent performance.

### 4. Refine entry placement and widths under matched economic risk

Once the exit mechanism has been investigated, study how to make a suitable fly for the quiet-day distribution of favorable displacement. Start with E0, the previous 20%-closer arm and its RMS20 switching policy.

The next placement hypothesis is that adjusting center distance and wing width together can increase the likelihood of a meaningful payoff from smaller favorable moves at a comparable affordable debit.

Use the live selector and existing configuration representations where possible. Consider a small number of economically explained variants, such as closer placement with the original bucket, one narrower width tier with comparable debit limits, or a jointly closer/narrower target. Normalize by the same-day implied move and maintain explicit treatment of strike increments, listing availability, price limits, quantity and reward/risk. Freeze the proposed changes before evaluating them.

For each entry alternative report:

- Actual distance and wing width achieved versus the requested anchors.
- Entry eligibility, no-trade days, time of entry, mark versus executable debit, entry cap and risk distribution.
- Whether the change improves paired opportunities, adds opportunities or merely suppresses a subset of trades. Compare outcomes conditional on tradability and across all eligible sessions.
- The payoff distribution, probability of valuable landings, realized expectancy per dollar of initial-risk debit, winner retention and costs.

Use a fixed one-fly comparison and match comparable risk budgets. Evaluate marks and a fill-aware executable-debit approach using documented limits and quote freshness. Quantify the behavior when a mark-qualified fly cannot fill under the cap. Reuse the fill-aware research tools and available execution evidence. Preserve realistic modeling of unavailable entries, missed fills and early closes.

Test the state-dependent placement only after examining a small number of fixed alternatives. Compare each switch with both E0 and its corresponding always-on placement arm. Evaluate any combined entry-and-exit policy only after the separate contributions have been established.

### 5. Validate chronologically, investigate failures and decide whether adaptation generalizes

Use the existing chronological data:

| Dataset / source | Available coverage |
|---|---|
| `data/research_cache/spx_0dte_local_durable_development_20261001` | 585 eligible vendor sessions, Jan 2022–Jun 2024 |
| `data/research_cache/spx_0dte_local_durable_spent_holdout_20261003` | 357 eligible vendor sessions, Jul 2024–Dec 2025 (previously inspected) |
| `data/research_cache/spx_0dte_local_durable_validation_20261001` | 128 vendor sessions, Mar–Sep 2026 |
| `reports/research/spx-regime-adaptation-20261221/cache/spx_0dte` | 192 recorded Schwab sessions, Mar 13–Dec 18 2026, 190 uniform-replay eligible |
| `reports/research/spx-regime-adaptation-20261221/recorded-entries.json` | 174 actual recorded entries, all matched to usable market-path data |

Study other available SPX history and newer local subminute evidence when it materially addresses quote quality or chronological stability. Check provenance and coverage beforehand. Use the existing local sources first. Any additional data acquisition should follow the project data operations rules and preserve original datasets. Observe early-close schedules, quote intervals, actual availability dates, missing periods and the fact that older SPX 0DTE expiration coverage is sparse.

Before running new policy comparisons, write a research plan freezing the candidate list, data hashes, development and evaluation windows, selection objective, costs, feature warmup, missing-data handling, risk assumptions, trial budget and stop criterion. Start with the older development sample for any fitting, then score frozen candidates chronologically on the later years and recorded H1/H2/H3. If a policy needs a fitted state model, use expanding or rolling training windows with the next evaluation window fully withheld from fitting; carry forward only information genuinely available. Document earlier inspection, and identify follow-up analysis separately when results influence a change.

Compare adaptive policies against:

1. The corresponding E0 paired baseline.
2. Each corresponding fixed setting.
3. A simple matched-exposure benchmark (for vetoes, random skips with the same count and relevant opportunity constraints).
4. The existing RMS and landing-rate switches.
5. An optional retrospective perfect-information bound used only to quantify the opportunity size and help prioritize mechanisms.

Measure net dollar P&L, expectancy per opportunity and per trade, initial-risk-unit expectancy, win rate, gross winning and losing dollars, average winners and losers, PF, trade counts, entry fill eligibility, exposure, fees and spread drag, daily realized drawdown, tail risk, rolling performance, and concentration in the top wins. Show paired differences under midpoint, marketable, stressed and delayed-exit models, and use serial-dependence-aware block bootstrap intervals where justified. Include results after removing the three largest favorable paired session differences; check neighboring thresholds and reasonable adverse-cost sensitivity.

For regime-specific decisions, report activation dates and days, H2 warning latency, reactivation around the H2/H3 transition, H3 baseline winner-dollar retention, H1 opportunity cost, and impact on August 3 and October 30. Compare calendar-year results separately, especially the older periods where the first adaptive rule failed.

Use provisional promotion-oriented evaluation criteria informed by the prior study: improved H2 net and drawdown, at least 90% of H3 baseline net when its baseline is materially positive and retention of most large winners, positive incremental net under stressed and delayed models, credible executable risk, and support across older chronological periods without dependence on a few wins. When a baseline H3 net is near zero, measure gross winning-dollar retention and paired absolute dollars as well. Require evidence that adaptation adds value relative to a fixed policy with the same actions. Treat these as research decision criteria; document any revisions before scoring the affected evaluation sample. If historical results remain unstable, identify what explains the failure and whether fresh evidence could resolve it.

## Deliverables

Produce a new reproducible research record under `reports/research/spx-regime-adaptation-next-<date>/` and a concise Markdown research summary under `docs/research/`. Preserve the December 21 artifacts.

The report should answer, in plain terms:

1. How early could we have recognized a weak opportunity environment, and how reliable was that recognition?
2. What distinguishes a day where a tighter exit protects value from a day where it destroys a large winner?
3. Can a better causal state feature improve the adaptive exit result across earlier years as well as the 2026 H2/H3 change?
4. Can closer and/or narrower flies improve the payout distribution at comparable realistically executable risk?
5. Does switching settings beat applying the best fixed setting all year, including after costs and the large-winner checks?
6. Which hypotheses should be rejected, refined, or investigated prospectively?

Include a self-contained HTML report with time-series charts of regime states, fixed versus adaptive equity and drawdown, conditional outcome distributions, paired year/phase results, sample sizes, activation timing and a table of all trials. Provide representative trade-path examples for weak-regime exits and missed recovery winners. Save the complete per-session feature journal, trade and event journal, policy definitions, results, reproducibility commands, source/config/data hashes and exclusions in the private study output; preserve raw market evidence in the existing private locations. Follow repository and vendor-data handling requirements.

Verify causal timestamp alignment, baseline parity, correct one-lot cash accounting, matched session comparisons, entry-price constraints, and representative settlement and early-close cases. Run focused tests for new behavior and the relevant existing tests. Follow the repository's graphify update instructions after code changes.

Conclude with a clear research decision (reject, refine, insufficient evidence, or prospective paper-trade candidate), the evidence supporting it, and the smallest next experiment or fresh observation period that would resolve remaining uncertainty. The research should aim to find genuine incremental value in regime adaptation and establish when the standard butterfly strategy is better suited to the observed conditions.
