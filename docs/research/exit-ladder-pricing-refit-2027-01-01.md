# Live Exit Order Pricing: 10-Exit Mid-Walk Refit Study

**Date:** 2027-01-01 (triggered 2026-12-28 on live exit 10; evidence current through 2026-12-31)  
**Plan & Pre-registration:** [`docs/research/exit-ladder-pricing-plan.md`](exit-ladder-pricing-plan.md) (§2, §4–§5, Amendments 1 & 2)  
**Prior Step 1 Results:** [`docs/research/exit-ladder-pricing-results.md`](exit-ladder-pricing-results.md)  
**Machine-Readable Output:** [`reports/research/exit-ladder-pricing/refit_10exits_20270101.json`](../../reports/research/exit-ladder-pricing/refit_10exits_20270101.json)

---

## Executive Summary & Owner Recommendation

1. **Trigger & Live Safety Scorecard.** Live SPX mid-walk exits (`R3`, `EXIT_PRICING=mid_walk`) reached the pre-registered 10-exit refit threshold on **2026-12-28** (Trade `100014`), with no additional exit signals on 2026-12-29 through 2026-12-31. Across all **10 completed live mid-walk exits** (`2026-12-03` to `2026-12-28`), **0 triggered the `> 60 s` stop rule** (max `43.2 s`, median `2.8 s`, mean `11.55 s`), **0 had evidence issues**, and realized fills averaged **`+$19.00/exit`** above the step-0 fly bid (`+$190.00` total; worst `$0.00`).
2. **Exact Baseline Reproduction.** Re-running the original Set A Step 1 study (`349` stand-in signals, `69` sessions, `90 s` horizon) through `src/butterfly_guy/research/exit_pricing.py` reproduces [`results_A.json`](../../reports/research/exit-ladder-pricing/results_A.json) to **`0.000e+00`** max absolute error across all candidates (`R2`, `R3`, `R1`), fill models (`touch`, `mid50`, `mid100`), and bootstrap intervals, selecting **`R3`**.
3. **Empirical `p` Estimates by Spread Bucket (9 narrow, 1 wide; 2 narrow steps ambiguous).**
   - **Narrow spreads (`<= $0.60`, `n = 9` exits, `11` logged steps — 2 ambiguous):** conditional on classifying both post-fill-ambiguous narrow steps (`100009` step 0 and `100014` step 1) as eligible `FM-mid` fills and assuming a common conditional hazard across step 0 and step 1, per-step `FM-mid` MLE is **`p_narrow = 9/11 = 0.818`** (exact Clopper-Pearson 95% CI `[0.482, 0.977]`; Wilson `[0.523, 0.949]`), and first-attempt step-0 at-mid rate is **`7/9 = 0.778`** (CP `[0.400, 0.972]`; Wilson `[0.453, 0.937]`). Under the **joint unambiguous-only sensitivity** excluding *both* ambiguous steps (`100009` step 0 and `100014` step 1), per-step narrow MLE is **`7/9 = 0.778`** (CP `[0.400, 0.972]`; Wilson `[0.453, 0.937]`) and unambiguous step-0 narrow rate is **`6/8 = 0.750`** (CP `[0.349, 0.968]`; Wilson `[0.409, 0.929]`). Ordinary binomial intervals assume independent trials with a common hazard and therefore understate uncertainty if step-0 and step-1 hazards differ or are correlated within multi-step trades (`100007`, `100008`, `100014`).
   - **Wide spreads (`> $0.60`, `n = 1` exit — Trade `100007` on `2026-12-10`, `2` eligible `FM-mid` steps):** per-step `FM-mid` MLE **`p_wide = 1/2 = 0.500`** (CP `[0.013, 0.987]`; Wilson `[0.095, 0.906]`); first-attempt step-0 at-mid rate **`0/1 = 0.000`** (CP `[0.000, 0.975]`; Wilson `[0.000, 0.793]`). Trade `100007` demonstrates a fill above the submitted bid (`$1.75` vs `$0.90` submit bid, with `+$0.20` price improvement over its `$1.55` limit, `+$75` above step-0 bid, `+$45` above `R0`'s `$1.30` first limit), while post-fill samples cannot establish the execution-time NBBO bid or strictly rule out a brief touch fill; `n = 1` leaves `p_wide` statistically unconstrained.
4. **Step 1 Refit Outcome.**
   - Under the **primary refit** (conditional on the `9/11` narrow / `1/2` wide trial classifications and a common step-0/step-1 hazard; `p_narrow = 0.818`, `p_wide = 0.500`), **`R3` (`mid_walk`) remains selected**: mean **`+$3.00/exit`** (up from `+$2.84` at `mid50`), `lower90 = +$0.64`, `95% CI = [-$0.37, +$6.71]`, worst expected difference over historical paths `-$20.00`, passing all 5 pre-registered criteria. Narrow-spread gain increases from `+$0.09` to `+$0.53/exit`, and simulated expected fill time drops from `24.65 s` (`R0`) to `3.66 s` (`R3`).
   - Under the **joint unambiguous-only per-step sensitivity** excluding both `100009` step 0 and `100014` step 1 (`p_narrow = 7/9 = 0.778`, `p_wide = 0.500`), **`R3` remains selected** with nearly identical metrics: mean **`+$3.00/exit`**, `lower90 = +$0.68`, `95% CI = [-$0.31, +$6.68]`, worst expected path diff `-$20.00`, `R3` narrow/wide `+$0.49 / +$28.76`, simulated fill time `4.38 s`. Pairing unambiguous step-0 narrow (`6/8 = 0.750`) with `p_wide = 0.500` likewise selects **`R3`** (`+$3.00/exit`, `lower90 = +$0.72`).
   - **Prominent `p_wide = 0` sensitivity:** under the step-0-only estimate (`p_narrow = 0.778`, `p_wide = 0.000`), the unambiguous step-0 estimate (`p_narrow = 0.750`, `p_wide = 0.000`), or any scenario with **`p_wide < 0.20`** (`0.1996`, including the wide 95% CP lower bound `0.013`), `R3` still outperforms `R2` on mean (`+$1.73` vs `+$1.33` at `p_narrow = 7/9, p_wide = 0`; `+$1.73` vs `+$1.35` at `p_narrow = 6/8, p_wide = 0`) and passes Criteria 1, 2, 3, and 5, but fails **Criterion 4 (worst expected difference over historical paths `>= -$50`)** solely because of **one single Set A signal** (Trade `381`, `2026-10-30`, `-$140.00` at `p_wide = 0`; the second-worst expected path difference across all 349 is `-$40.00`), shifting formal selection to `R2` (or `R1` for `p_wide ∈ [0.10, 0.1995]`). For all `p_wide >= 0.20`, `R3` passes all 5 criteria and is selected across the full narrow CI (`[0.400, 0.977]`).
5. **Mid-Walk Entry Status.** Across **14 live mid-walk entries** (`2026-12-07` to `2026-12-31`), mean saving is **`+$11.43/entry`** (`+$160.00` total, median `+$15.00`), with **0 missed entries** and **11/14 (78.6%)** filling at step 0. One more live entry reaches the **15-entry owner review checkpoint** set on 2026-12-23.

> **Recommendation for Owner Approval:**  
> 1. **Continue supervised `R3` (`EXIT_PRICING=mid_walk`) under the existing owner-approved Amendment 2 policy.** The 10-exit refit shows higher empirical narrow-spread fill rates (`p ≈ 0.75–0.82`, including `7/9 = 0.778` unambiguous-only), preserves `R3` selection whenever `p_wide >= 0.20` (`+$3.00/exit`), and shows clean live operational execution (0/10 late exits, `+$19.00/exit` mean credit above initial bid), with the existing `> 60 s` unfilled stop rule active on every live session.  
> 2. **Do not promote `mid_walk` to the repo-wide image default (`configs/config.yaml` / `ExecutionSettings` remains `bid_ladder`) on current evidence.** With only **`n = 1` wide-spread exit**, wide-spread fill probability `p_wide` remains statistically unconstrained (including `p_wide = 0`, where Criterion 4 flips selection to `R2`), so the single wide-spread observation does not support promoting `mid_walk` to the repo-wide image default. Re-check once **≥ 5 live wide-spread (`> $0.60`) exits** have accumulated.

---

## 1. Baseline Reproduction Check (Set A)

Before applying refit probabilities, we re-ran Set A using the exact machinery in `src/butterfly_guy/research/exit_pricing.py` and `tools/research_studies/exit_ladder_pricing_study.py` on `reports/research/exit-ladder-pricing/A_polls.csv.gz` and `A_trades.csv.gz`:

- **Dataset:** 349 stand-in signals (30% drawdown-from-peak crossings) across 69 SPX paper sessions (`2026-08-03` to `2026-11-13`), 90 s horizon, 0 dropped (`gap: 0, short: 0`). Spread split: **324 narrow (`<= $0.60`)** and **25 wide (`> $0.60`)**.
- **Bootstrap:** session-level block bootstrap (`block = 5`, `reps = 5,000`, `seed = 20261117`).
- **Verification vs `results_A.json`:**

| Check | Original (`results_A.json`) | Reproduced | Max Abs Error |
|---|---|---|---|
| `R2` (`touch` / `mid50` / `mid100` mean) | `-$0.67` / `+$1.35` / `+$1.03` | `-$0.67` / `+$1.35` / `+$1.03` | `0.000e+00` |
| `R3` (`touch` / `mid50` / `mid100` mean) | `-$0.10` / `+$2.84` / `+$3.34` | `-$0.10` / `+$2.84` / `+$3.34` | `0.000e+00` |
| `R1` (`touch` / `mid50` / `mid100` mean) | `+$0.50` / `+$3.31` / `+$3.34` | `+$0.50` / `+$3.31` / `+$3.34` | `0.000e+00` |
| All `lower90`, `ci95[0..1]`, `worst` (9 cells) | exact match | exact match | **`0.000e+00`** |
| Selected candidate | **`R3`** | **`R3`** | identical |

---

## 2. Live Mid-Walk Exit Evidence (10 Exits, 2026-12-03 – 2026-12-28)

Source: [`reports/research/spx-fill-aware-prereg-v1/2026-12-31-evidence/pricing-report.txt`](../../reports/research/spx-fill-aware-prereg-v1/2026-12-31-evidence/pricing-report.txt), cross-referenced with archived `exit_ladder_steps` and broker `execution_observations` from `helios_core_20261218.json.gz` (trades `100003`–`100009`) and `2026-12-21..28-evidence/evidence.redacted.json` (trades `100011`–`100014`). All 10 exits were `urgency = high` drawdown exits; no applicable exit signals occurred on `2026-12-29` through `2026-12-31`.

| Trade | Date | Reason | Step-0 Bid / Ask (Spr) | Bucket | Step-0 Limit → Outcome | Step-1 Bid / Ask (Spr), Limit → Outcome | Classification | Realized Fill | Sig→Fill | vs Step-0 Bid |
|---|---|---|---|---|---|---|---|---|---|---|
| `100003` | 2026-12-03 | `drawdown_morning` | `1.85 / 2.20` (`0.35`) | Narrow | `2.05` → **FILLED** | — | Unambiguous | `2.05` | `2.8 s` | `+$20.00` |
| `100004` | 2026-12-07 | `drawdown_afternoon` | `1.60 / 1.85` (`0.25`) | Narrow | `1.75` → **FILLED** | — | Unambiguous | `1.75` | `0.9 s` | `+$15.00` |
| `100005` | 2026-12-08 | `drawdown_morning` | `1.45 / 1.65` (`0.20`) | Narrow | `1.55` → **FILLED** | — | Unambiguous | `1.55` | `2.2 s` | `+$10.00` |
| **`100007`** | **2026-12-10** | **`drawdown_morning`** | **`1.00 / 3.00` (`2.00`)** | **Wide** | **`2.00` → CANCELED** | **`0.90 / 2.50` (`1.60`), `1.55` → FILLED at `1.75`** | Unambiguous (NBBO unobs.)† | **`1.75`** | **`31.7 s`** | **`+$75.00`** |
| `100008` | 2026-12-11 | `drawdown_morning` | `1.30 / 1.75` (`0.45`) | Narrow | `1.55` → CANCELED | `1.35 / 1.60` (`0.25`), `1.45` → **FILLED** | Unambiguous | `1.45` | `25.5 s` | `+$15.00` |
| `100009` | 2026-12-14 | `drawdown_morning` | `2.55 / 2.80` (`0.25`) | Narrow | `2.70` → **FILLED**\* | — | **Ambiguous (st-0)**\* | `2.70` | `2.8 s` | `+$15.00` |
| `100011` | 2026-12-21 | `drawdown_morning` | `3.75 / 4.00` (`0.25`) | Narrow | `3.90` → **FILLED** | — | Unambiguous | `3.90` | `2.8 s` | `+$15.00` |
| `100012` | 2026-12-22 | `drawdown_morning` | `2.10 / 2.35` (`0.25`) | Narrow | `2.25` → **FILLED** | — | Unambiguous | `2.25` | `2.6 s` | `+$15.00` |
| `100013` | 2026-12-23 | `drawdown_late_morning` | `0.55 / 0.75` (`0.20`) | Narrow | `0.65` → **FILLED** | — | Unambiguous | `0.65` | `1.0 s` | `+$10.00` |
| `100014` | 2026-12-28 | `drawdown_morning` | `1.30 / 1.50` (`0.20`) | Narrow | `1.40` → CANCELED | `1.10 / 1.30` (`0.20`), `1.30` → **FILLED**\*\* | **st-0 Unambig. / st-1 Ambig.**\*\* | `1.30` | `43.2 s` | `$0.00` |

**Key execution details and trial-classification notes from broker observations:**
- **†Trade `100007` (sole wide-spread exit, `2026-12-10`):** At step 0 (`bid = 1.00`, `ask = 3.00`, spread `$2.00`), the mid limit `$2.00` rested 20 s without filling. At step 1 (`bid = 0.90`, `ask = 2.50`, spread `$1.60`, `mid = 1.70`), `mid_walk` submitted `$1.55` (`$0.65` above bid, `$0.15` below mid). It filled in ~4 s (`31.7 s` after signal) at **`$1.75`** (`+$0.20` = `$20` price improvement above the `$1.55` limit, `+$0.85` above the `$0.90` submit bid; post-fill `fill_detected` quote was `bid = 0.00, ask = 3.30, mid = 1.65`). By contrast, `R0` (`bid_ladder`) would have offered `bid + 0.30 = $1.30` immediately at step 0 (`$45` below the realized fill). While `100007` demonstrates a fill above the submitted bid with `+$0.20` price improvement, post-fill samples cannot establish the execution-time NBBO bid or strictly rule out a brief touch fill.
- **\*Trade `100009` step 0 (`2026-12-14`, classified `ambiguous` / `ambiguous_post_fill_quote`):** Submitted at `bid = 2.55, ask = 2.80, limit = 2.70` (`submit bid < $2.70`), filled at `15:37:27 UTC` (`2.8 s` after signal), with a post-fill quote sample of `bid = 2.75, ask = 3.00` (`post-fill bid >= $2.70`) recorded at `15:37:30.816 UTC`. Because a submit quote plus post-fill samples cannot prove that the execution-time bid stayed below `$2.70`—and `exit_pricing.py:simulate()` assigns fill probability `1` whenever a bid touch occurs anywhere in the step window—this step is explicitly classified as **ambiguous** and excluded in the joint unambiguous-only sensitivity below.
- **\*\*Trade `100014` step 1 (`2026-12-28`, classified `ambiguous` / `ambiguous_post_fill_quote`):** Step 0 (`L = 1.40`) went unambiguously unfilled as the fly fell to `1.15 / 1.35`. Step 1 (`L = 1.30`) was submitted at `bid = 1.10, ask = 1.30` (submit midpoint `$1.20 < $1.30` limit due to 2-quote median anchoring) and filled at `$1.30` (`post_cancel_fill_detected`, `43.2 s`) at `15:12:42 UTC`. The broker `$1.25 / $1.45` (`rmid = $1.35`) sample was recorded *after* the fill, and the 5-second archive's first eligible rounded midpoint (`15:12:42.317 UTC`) falls within the same 1-second broker timestamp bucket (`15:12:42 UTC`), so quote-before-fill ordering cannot be established. Step 1 is therefore explicitly classified as **ambiguous** and excluded alongside `100009` step 0 in the joint unambiguous-only sensitivity below.

---

## 3. Re-Estimated Mid-Fill Probabilities `p` by Spread Bucket

In `src/butterfly_guy/research/exit_pricing.py`, `FM-mid(p)` applies fill probability `p` **once per ladder step** whenever `bid < limit` across the step's window and at least one observed quote has `round_credit_limit(mid, "SPX") >= limit` (and assigns probability `1` whenever a bid touch occurs anywhere in the step window). Because live exits can produce multiple steps per trade (steps 0 and 1 on `100007`, `100008`, `100014`), we report:
1. **Per-step `FM-mid` MLE (primary, conditional on trial classifications):** counts all 11 narrow steps (`9/11`) and 2 wide steps (`1/2`), conditional on classifying the two post-fill-ambiguous steps (`100009` step 0 and `100014` step 1) as eligible `FM-mid` fills and assuming a **common conditional hazard across step 0 and step 1**.
2. **Joint unambiguous-only per-step & step-0 sensitivities (excluding *both* `100009` step 0 and `100014` step 1):** narrow per-step **`7/9 = 0.7778`** and narrow step-0 **`6/8 = 0.7500`** (note `100014` step 0 was an unambiguous unfilled attempt, so only `100009` step 0 is ambiguous at step 0).
3. **All-exit first-attempt (step-0 at mid) rates and single-step leave-one-out checks.**

> **Statistical-model note:** Multi-step exits (`100007`, `100008`, `100014`) enter step 1 only conditional on step-0 failure at changed limits and quotes. Pooling step-0 and step-1 trials under a single binomial parameter assumes a common conditional hazard and independent trials; ordinary Clopper-Pearson and Wilson intervals therefore **understate uncertainty** if step-0 and step-1 hazards differ or are correlated within-trade.

| Estimator / Bucket | Sample Size | Fills / Trials | Point Estimate `p̂` | Exact Clopper-Pearson 95% CI | Wilson 95% CI |
|---|---|---|---|---|---|
| **Per-step `FM-mid`, Narrow (`<= $0.60`)** *(primary, conditional)* | **9 exits (11 steps)** | **9 / 11** | **0.8182** | **[0.4822, 0.9772]** | **[0.5230, 0.9486]** |
| **Per-step `FM-mid`, Narrow — Unambiguous only** *(excl. `100009` st-0 & `100014` st-1)* | **8 exits (9 steps)** | **7 / 9** | **0.7778** | **[0.3999, 0.9719]** | **[0.4526, 0.9368]** |
| **Per-step `FM-mid`, Wide (`> $0.60`)** *(primary, conditional)* | **1 exit (2 steps)** | **1 / 2** | **0.5000** | **[0.0126, 0.9874]** | **[0.0945, 0.9055]** |
| Per-step `FM-mid`, Pooled | 10 exits (13 steps) | 10 / 13 | 0.7692 | [0.4619, 0.9496] | [0.4974, 0.9182] |
| **First-attempt (step 0), Narrow (`<= $0.60`)** | **9 exits** | **7 / 9** | **0.7778** | **[0.3999, 0.9719]** | **[0.4526, 0.9368]** |
| **First-attempt (step 0), Narrow — Unambiguous only** *(excl. `100009` st-0)* | **8 exits** | **6 / 8** | **0.7500** | **[0.3491, 0.9681]** | **[0.4093, 0.9285]** |
| **First-attempt (step 0), Wide (`> $0.60`)** | **1 exit** | **0 / 1** | **0.0000** | **[0.0000, 0.9750]** | **[0.0000, 0.7935]** |
| First-attempt (step 0), Pooled | 10 exits | 7 / 10 | 0.7000 | [0.3475, 0.9333] | [0.3968, 0.8922] |
| *Leave-one-out:* Per-step Narrow excl. `100009` st-0 | 8 exits (10 steps) | 8 / 10 | 0.8000 | [0.4439, 0.9748] | [0.4902, 0.9433] |
| *Leave-one-out:* Per-step Narrow excl. `100014` st-1 | 9 exits (10 steps) | 8 / 10 | 0.8000 | [0.4439, 0.9748] | [0.4902, 0.9433] |

**Interpretation:**
- **Narrow spreads (`n = 9` exits; 8 exits / 9 unambiguous steps):** Point estimates cluster tightly around **`0.75–0.82`** (`7/9 = 0.778` unambiguous per-step; `6/8 = 0.750` unambiguous step-0), above the original `0.50` prior, though under unambiguous-only counts both exact Clopper-Pearson (`[0.400, 0.972]`) and Wilson (`[0.453, 0.937]`) 95% intervals still include `0.50`.
- **Wide spreads (`n = 1` exit):** Both 95% intervals span almost `[0, 1]`. Step 0 at exact mid (`$2.00`) did not fill (`0/1`), while step 1 (`$1.55` limit on `$0.90/$2.50`) filled at `$1.75` (`+$0.20` above limit, `+$0.85` above submit bid). While that single observation demonstrates a fill above the submitted bid, post-fill samples cannot establish the execution-time NBBO bid or strictly rule out a brief touch fill; `p_wide` remains statistically unconstrained (making the `p_wide = 0` sensitivity below essential).

---

## 4. Step 1 Re-Run on Set A (`R0`, `R1`, `R2`, `R3`)

We evaluate `ep.simulate(path, cand, p_mid, horizon=90.0)` with `p_mid = p_wide` on the 25 wide-spread Set A signals (`spread > $0.60`) and `p_mid = p_narrow` on the 324 narrow-spread signals, then apply the pre-registered decision rule (`ep.qualifies` + `ep.select`, keeping `FM-touch` for Criterion 3 and `FM-mid(1.0)` for Criterion 2, and replacing `FM-mid(0.5)` with each refit model in Criteria 1 and 4).

### 4.1 Primary Refit, Unambiguous-Only Sensitivity, and 95% CI Table ($ per exit vs `R0`)

*(Column **`R3` Worst** is Criterion 4: the **worst expected difference over historical paths** across the 349 Set A signals, where each path value is an expectation over stochastic step outcomes.)*

| Scenario | `p_narrow` | `p_wide` | `R2` Mean | **`R3` Mean** | `R3` Low90 | `R3` 95% CI | `R3` Worst (Exp. Path Diff) | `R1` Mean | `R3` Narrow / Wide | Selected |
|---|---|---|---|---|---|---|---|---|---|---|
| `FM-touch` (floor) | `0.000` | `0.000` | `-$0.67` | `-$0.10` | `-$1.61` | `[-$2.46, +$3.32]` | `-$140.00` | `+$0.50` | `-$1.62` / `+$12.60` | `None` |
| Baseline `FM-mid(0.5)` | `0.500` | `0.500` | `+$1.35` | `+$2.84` | `+$0.82` | `[-$0.12, +$6.33]` | `-$20.00` | `+$3.31` | `+$0.09` / `+$28.76` | **`R3`** |
| `FM-mid(1.0)` (ceiling) | `1.000` | `1.000` | `+$1.03` | `+$3.34` | `+$0.66` | `[-$0.41, +$7.54]` | `-$20.00` | `+$3.34` | `+$0.69` / `+$33.60` | **`R3`** |
| **Refit: Per-step MLE** *(primary, conditional)* | **`0.818`** | **`0.500`** | **`+$1.29`** | **`+$3.00`** | **`+$0.64`** | **`[-$0.37, +$6.71]`** | **`-$20.00`** | **`+$3.21`** | **`+$0.53` / `+$28.76`** | **`R3`** |
| *Dynamic step-spread check* | `0.818` | `0.500` | `+$1.29` | `+$3.01` | `+$0.65` | `[-$0.35, +$6.72]` | `-$20.00` | `+$3.21` | `+$0.53` / `+$28.92` | **`R3`** |
| **Unambiguous per-step** *(excl. `100009` & `100014` st-1)* | **`0.778`** | **`0.500`** | **`+$1.33`** | **`+$3.00`** | **`+$0.68`** | **`[-$0.31, +$6.68]`** | **`-$20.00`** | **`+$3.25`** | **`+$0.49` / `+$28.76`** | **`R3`** |
| **Unambiguous per-step, `p_wide = 0`** *(and Step-0 MLE)* | **`0.778`** | **`0.000`** | `+$1.33` | `+$1.73` | `-$0.18` | `[-$1.07, +$4.56]` | `-$140.00`\* | `+$2.03` | `+$0.49` / `+$12.60` | `R2`\* |
| **Unambiguous step-0 MLE** *(excl. `100009` st-0)* | **`0.750`** | **`0.000`** | `+$1.35` | `+$1.73` | `-$0.16` | `[-$1.04, +$4.52]` | `-$140.00`\* | `+$2.06` | `+$0.46` / `+$12.60` | `R2`\* |
| Unambiguous step-0 narrow, wide MLE | `0.750` | `0.500` | `+$1.35` | `+$3.00` | `+$0.72` | `[-$0.28, +$6.65]` | `-$20.00` | `+$3.28` | `+$0.46` / `+$28.76` | **`R3`** |
| CI: Unambig. narrow lo (`7/9`), wide MLE | `0.400` | `0.500` | `+$1.22` | `+$2.69` | `+$0.78` | `[-$0.12, +$6.17]` | `-$20.00` | `+$3.20` | `-$0.12` / `+$28.76` | **`R3`** |
| CI: Unambig. narrow lo (`7/9`), wide lo | `0.400` | `0.013` | `+$1.22` | `+$1.47` | `-$0.07` | `[-$0.87, +$3.99]` | `-$132.59`\* | `+$2.03` | `-$0.12` / `+$13.27` | `R2`\* |
| CI: Unambig. narrow MLE (`7/9`), wide lo | `0.778` | `0.013` | `+$1.33` | `+$1.78` | `-$0.13` | `[-$1.03, +$4.64]` | `-$132.59`\* | `+$2.08` | `+$0.49` / `+$13.27` | `R2`\* |
| CI: Unambig. narrow MLE (`7/9`), wide hi | `0.778` | `0.987` | `+$1.33` | `+$3.36` | `+$0.92` | `[-$0.14, +$7.32]` | `-$20.00` | `+$3.63` | `+$0.49` / `+$33.54` | **`R3`** |
| CI: Unambig. both upper (`7/9`, `1/2`) | `0.972` | `0.987` | `+$1.08` | `+$3.34` | `+$0.70` | `[-$0.38, +$7.53]` | `-$20.00` | `+$3.38` | `+$0.67` / `+$33.54` | **`R3`** |
| CI: Primary narrow lo (`9/11`), wide MLE | `0.482` | `0.500` | `+$1.34` | `+$2.82` | `+$0.81` | `[-$0.11, +$6.29]` | `-$20.00` | `+$3.29` | `+$0.06` / `+$28.76` | **`R3`** |
| CI: Primary narrow MLE (`9/11`), wide hi | `0.818` | `0.987` | `+$1.29` | `+$3.37` | `+$0.87` | `[-$0.19, +$7.35]` | `-$20.00` | `+$3.59` | `+$0.53` / `+$33.54` | **`R3`** |
| CI: Primary both upper (`9/11`, `1/2`) | `0.977` | `0.987` | `+$1.07` | `+$3.34` | `+$0.69` | `[-$0.39, +$7.53]` | `-$20.00` | `+$3.37` | `+$0.68` / `+$33.54` | **`R3`** |
| CI: Primary narrow MLE (`9/11`), wide lo | `0.818` | `0.013` | `+$1.29` | `+$1.78` | `-$0.17` | `[-$1.07, +$4.68]` | `-$132.59`\* | `+$2.04` | `+$0.53` / `+$13.27` | `R2`\* |
| CI: Primary both lower (`9/11`, `1/2`) | `0.482` | `0.013` | `+$1.34` | `+$1.60` | `-$0.01` | `[-$0.84, +$4.19]` | `-$132.59`\* | `+$2.13` | `+$0.06` / `+$13.27` | `R2`\* |
| CI: Step-0 both lower | `0.400` | `0.000` | `+$1.22` | `+$1.42` | `-$0.12` | `[-$0.89, +$3.92]` | `-$140.00`\* | `+$1.98` | `-$0.12` / `+$12.60` | `R2`\* |
| CI: Step-0 narrow lo, wide hi | `0.400` | `0.975` | `+$1.22` | `+$3.05` | `+$1.00` | `[+$0.03, +$6.87]` | `-$20.00` | `+$3.58` | `-$0.12` / `+$33.48` | **`R3`** |
| Pooled per-step MLE | `0.769` | `0.769` | `+$1.34` | `+$3.26` | `+$0.85` | `[-$0.17, +$7.12]` | `-$20.00` | `+$3.52` | `+$0.48` / `+$32.12` | **`R3`** |
| Pooled step-0 MLE | `0.700` | `0.700` | `+$1.38` | `+$3.19` | `+$0.89` | `[-$0.12, +$6.97]` | `-$20.00` | `+$3.52` | `+$0.40` / `+$31.46` | **`R3`** |

*Note on negative-bid sensitivity (reported only):* Removing the single Set A signal with a negative fly bid (Trade `291`, `2026-09-16`, `bid0 = -$0.10`), `R3` under the primary per-step MLE is **`+$2.76/exit`** (`lower90 = +$0.39`), and under the unambiguous per-step sensitivity (`7/9, 1/2`) is **`+$2.76/exit`** (`lower90 = +$0.42`), compared to `+$2.60` (`lower90 = +$0.57`) under the original `mid50` baseline. Only 16/349 Set A signals cross the `$0.60` spread boundary during the 90 s horizon, and dynamic per-step spread bucketing shifts `R3` by just `+$0.01` (`+$3.01` vs `+$3.00`).

### 4.2 Why Selection Flips Below `p_wide = 0.20` (Single-Signal Criterion 4 Mechanism)

\*In every `p_wide ≈ 0` scenario where selection flips from `R3` to `R2`, **`R3` still has a higher mean than `R2`** (`+$1.73` vs `+$1.33` at `p_narrow = 7/9, p_wide = 0.00`, and `+$12.60/exit` on wide spreads even under pure touch) and **still passes Criteria 1, 2, 3, and 5** (`lower90 = -$0.18 > -$5.00`). The *sole* failure is **Criterion 4 (worst expected difference over historical paths `>= -$50`)**, driven by **one Set A stand-in signal**:

- **Trade `381` (`2026-10-30`, spread `$1.20`, `bid0 = 7.50`, `mid0 = 8.10`):** Under `p_wide = 0`, `R0` offered `7.80` (`bid + 0.30`) at step 0 and caught a brief bid touch, while `R3` offered `8.10` (mid) and went unfilled until crossing at `6.40` (`-$140.00`). The second-worst expected path difference across all 349 Set A signals at `p_wide = 0` is only `-$40.00` (Trade `393`), which already passes Criterion 4.

Sweeping `p_wide` at the empirical narrow rate (`p_narrow = 9/11 = 0.818`; the Criterion 4 threshold `p_wide >= 0.1996` is identical under unambiguous `p_narrow = 7/9 = 0.778` because Trade `381` is a wide-spread signal):

| `p_wide` | `R2` Mean | `R3` Mean | `R3` Low90 | `R3` Worst (Exp. Path Diff) | `R3` Wide Mean | `R1` Mean | Selected |
|---|---|---|---|---|---|---|---|
| `0.00` | `+$1.29` | `+$1.73` | `-$0.22` | `-$140.00` | `+$12.60` | `+$1.99` | `R2` (R3 & R1 fail C4) |
| `0.05` | `+$1.29` | `+$1.93` | `-$0.07` | `-$112.09` | `+$15.14` | `+$2.18` | `R2` (R3 & R1 fail C4) |
| `0.10` | `+$1.29` | `+$2.10` | `+$0.06` | `-$88.06` | `+$17.42` | `+$2.35` | `R1` (R3 fails C4) |
| `0.15` | `+$1.29` | `+$2.26` | `+$0.16` | `-$67.45` | `+$19.46` | `+$2.50` | `R1` (R3 fails C4) |
| **`0.20`** | `+$1.29` | **`+$2.41`** | `+$0.25` | **`-$49.87`** | `+$21.29` | `+$2.64` | **`R3`** (exact threshold: `p_wide >= 0.1996`) |
| `0.30` | `+$1.29` | `+$2.65` | `+$0.43` | `-$22.36` | `+$24.37` | `+$2.88` | **`R3`** |
| **`0.50`** | `+$1.29` | **`+$3.00`** | `+$0.64` | **`-$20.00`** | `+$28.76` | `+$3.21` | **`R3`** *(primary refit)* |
| `0.75` | `+$1.29` | `+$3.25` | `+$0.80` | `-$20.00` | `+$31.95` | `+$3.46` | **`R3`** |
| `1.00` | `+$1.29` | `+$3.37` | `+$0.88` | `-$20.00` | `+$33.60` | `+$3.60` | **`R3`** |

Across the entire range **`p_wide >= 0.20`** (and invariant to `p_narrow` across both the primary 95% CI `[0.482, 0.977]` and the unambiguous 95% CI `[0.400, 0.972]`), **`R3` passes all 5 criteria and is selected** (with `R1` always within `$1.00`, resolving to `R3` under the pre-registered smaller-change tie-breaker).

### 4.3 Simulated Speed & Fill Rate Under Primary (`0.818 / 0.500`) & Unambiguous (`0.778 / 0.500`) Refits

| Candidate | Baseline `mid50` Fill Time | Primary (`0.818 / 0.500`) Fill Time | Unambig. (`0.778 / 0.500`) Fill Time | Primary `P(filled by 90 s)` |
|---|---|---|---|---|
| `R0` (`bid_ladder`) | `28.10 s` | `24.65 s` | `25.05 s` | `0.993` |
| `R2` (`mid_capped_ladder`) | `10.97 s` | `3.86 s` | `4.67 s` | `0.999` |
| **`R3` (`mid_walk`, 20 s)** | `10.23 s` | **`3.66 s`** | **`4.38 s`** | **`0.999`** |
| `R1` (`mid_walk`, 10 s) | `6.62 s` | `2.25 s` | `2.71 s` | `1.000` |

*Sanity check vs live fills:* In `exit_pricing.py`, step-0 fills are timestamped at `t = 0.0 s` (no broker round-trip latency). Adding ~2 s live broker round-trip matches the 10 real live exits well (`2.8 s` median, `11.55 s` mean, `7/10` step-0 fills in `0.9–2.8 s` and `3/10` step-1 fills in `25.5–43.2 s`).

---

## 5. Live Mid-Walk Entry Summary (14 Entries Through 2026-12-31)

Under [`docs/research/entry-mid-walk-plan.md`](entry-mid-walk-plan.md), the owner reviewed `mid_walk` entries at 10 entries on `2026-12-23` (mean saving `+$9.50`, 0 misses) and extended the next review checkpoint to **15 entries**. Through `2026-12-31` (`trades 100004–100017`):

- **Completed walk entries:** **14** (**1 entry away** from the 15-entry owner review checkpoint).
- **Missed entries:** **0** (stop rule: revert on any missed trade with step-0 ask within cap).
- **Evidence issues:** **0**.
- **Saving vs `ask` rule:** **`+$11.43/entry` mean** (`+$160.00` total; **`+$15.00` median**; min `-$60.00` on Trade `100011` on `2026-12-21`; max `+$30.00` on Trades `100004` & `100005`). Since the 10-entry review (`+$9.50` mean), the 4 subsequent entries (`100014`–`100017`) all filled at step 0, saving `+$20`, `+$15`, `+$15`, `+$15`.
- **Fill step breakdown:** **11/14 (78.6%) at step 0** (mid), 1/14 at step 1 (`100009`, `$0.00` saving), 2/14 at step 2 (`100010` `$0.00`, `100011` `-$60.00`).
- **Stop-rule status:** Clean pass (`+$11.43 >> $0`, `0` misses). *(Note: `tools/spx_live_pricing_report.py` still prints `REVIEW: 14 walk entries` because its static `REVIEW_AFTER = 10` constant predates the 15-entry checkpoint extension.)*

---

## 6. Caveats & Open Risks

1. **Wide-spread sample size is `n = 1` exit (2 steps).** Wide spreads (`> $0.60`) represent ~7–8% of SPX exits historically (10% in the first 10 live exits). With `n = 1`, the 95% CI on `p_wide` spans `[0.013, 0.987]` (per-step) or `[0.000, 0.975]` (step-0), and `100007`'s post-fill quote sample cannot establish the execution-time NBBO bid or strictly rule out a brief touch fill. Re-estimating `p_wide` reliably will take roughly 50–65 live exits (~5 wide-spread exits).
2. **Model structure, conditional hazards, and post-fill quote ambiguity.** `FM-mid(p)` uses a single parameter `p` for both step 0 (exact mid) and step 1 (`1/3` of the half-spread below mid), assumes zero price improvement, and treats step-0 and step-1 trials as sharing a common conditional hazard; multi-step exits (`100007`, `100008`, `100014`) enter step 1 only after step-0 failure at changed limits/quotes, so ordinary binomial CIs understate uncertainty if hazards differ or are correlated within-trade. In addition, 2 of 11 narrow steps (`100009` step 0 and `100014` step 1) have ambiguous post-fill quote timing (explicitly handled via the joint unambiguous-only `7/9` sensitivity).
3. **Set A remains exploratory.** Set A uses 30% drawdown stand-in signals on 2026-08..11 paper holds rather than real post-exit paths. Set B confirmation continues independently under Amendment 1.
4. **Live stop-rule guardrails remain essential.** Keeping the existing `> 60 s` unfilled revert rule active on every live session protects against adverse wide-spread stalls under the standing Amendment 2 supervised live policy.
