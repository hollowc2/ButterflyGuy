# SVI smile study: is a smile-smoothed fly mark a better measurement? (2026-12-20)

DESCRIPTIVE and post hoc. No registry record, no live change, no Helios access. Every year
used here was used in earlier studies. Test A is a measurement question, so the
development → confirmation split guards the fit settings against overfitting; it does not
make any result a strategy test.

Code: `src/butterfly_guy/research/svi.py` (fitter), `tests/test_svi.py`,
`tools/research_studies/svi_smile_study.py` (study). Branch
`archive/svi-smile-20261220` (original research branch, archived at `1903b9c`).
The fitter and study script remain in that archive. Outputs (untracked): `reports/research/svi-smile-20261220/`.
Fitted parameters are cached outside Git under
`$BUTTERFLY_RESEARCH_CACHE/_svi_fits/<dataset>/<settings tag>/<date>.parquet`.

## 1. Pre-registration (frozen before any confirmation run)

This section was written and committed on 2026-12-20 (evening, PT) after the fitter had run
on development data only, and before any spent-holdout, validation or Schwab session was
fitted. Sections 2 onward are added afterwards; this section is not edited after the
commit except to quote its hash.

### 1.1 Data

| Role | Dataset | Sessions |
|---|---|---|
| Fit and tune | `spx_0dte_local_durable_development_20261001` (ThetaData 1m NBBO) | 585, 2022-01-03 → 2024-06-28 |
| Confirmation 1 | `spx_0dte_local_durable_spent_holdout_20261003` (ThetaData) | 357, 2024-07-01 → 2026-03-12 |
| Confirmation 2 | `spx_0dte_local_durable_validation_20261001` (ThetaData) | 128, 2026-03-17 → 2026-09-25 |
| Cross-source (A4) | `spx_0dte` (Schwab, Helios export) matched to confirmation 2 | 2026-03-17 → 2026-09-25 overlap |

### 1.2 Fit method (fixed)

Per 1-minute snapshot, 09:31 ET to one minute before the scheduled close (every minute; the
speed test and the development run show this is feasible, about 16 s per session on one
core):

- **Forward**: median of `K + C_mid − P_mid` over the 5 strikes, two-sided on both sides
  with bid > 0, where `|C_mid − P_mid|` is smallest; `r·T ≈ 0`. The range of the 5
  estimates is recorded as a quality flag (not a filter).
- **Time**: minutes to the scheduled close (16:00 ET; 13:00 on early closes, from the
  dataset's `session_close_et`) / (365·24·60). Prices depend on total variance only, so
  this convention never changes a price.
- **Points**: OTM only (puts `K < F`, calls `K ≥ F`), `ask ≥ bid`, `bid > 0`,
  `mid ≥ price floor`. Black-76 IV from the mid by vectorised bisection; bid and ask IVs
  give the band.
- **Raw SVI** in total variance against `k = ln(K/F)`, quasi-explicit calibration
  (Zeliade 2009) with `(d, c)` mapped to `u = c + d`, `v = c − d` so the inner problem is
  an exact box-constrained weighted least squares (27-face enumeration). `b ≥ 0`,
  `|ρ| < 1`, `s > 0`, wing slopes `b(1 ± ρ) ≤ 2` (Lee), and minimum total variance
  `a + b·s·sqrt(1 − ρ²) ≥ 0`. Outer search over `(m, log s)`: a 7 × 6 grid plus the
  previous minute's `(m, s)` as a warm start, refined by Nelder–Mead.
- **Weights**: inverse squared total-variance band, `1 / max(band, 0.25 × median band)²`.
- **Rejected fits** (`fit = None`, with a reason, never an exception): no forward, fewer
  than 8 points or fewer than 2 on either side, solver failure, `b ≤ 0`.
- **Arbitrage**: Gatheral & Jacquier's `g(k)` on 51 points across the fitted `k` range;
  violations are counted and reported, never clipped.
- **SVI mark**: Black-76 values off the fitted smile and `F`, fly value
  `V(K_low) + V(K_high) − 2·V(K_center)` in the fly's option type. **No extrapolation**:
  a leg outside the fit's quoted strike range has no SVI value, so that fly-minute has no
  SVI mark and drops out of both arms of every paired comparison. (On development data,
  wings extrapolated beyond the data produced fly values of 100+ points from fits whose
  vertex sat outside the quoted range; the data never constrain that region.)

### 1.3 Frozen settings and how they were chosen

Chosen on development data only: every 15th development session (39 sessions, 2022-01-03
onward; `dev_tuning.json`). Ten-to-three ET A3 inside share, A1 coverage and A1 differences
(SVI minus raw; positive means SVI is worse):

| Candidate | Inside bid/ask 10–15 | SVI coverage grid / E0 | Grid ΔMAE h1 / h5 | E0 ΔMAE h1 / h5 | A2 lift, X = 0.5 |
|---|---:|---:|---:|---:|---:|
| `a ≥ 0` (Zeliade), floor 0.10 | 70.6% | 39% / 18% | +0.038 / +0.021 | +0.066 / +0.044 | −0.08 |
| **`a` checked, floor 0.10 (frozen)** | **76.6%** | **39% / 18%** | **+0.035 / +0.019** | **+0.070 / +0.049** | **−0.08** |
| `a` checked, floor 0.20 | 84.0% | 22% / 10% | +0.039 / +0.024 | +0.098 / +0.069 | −0.08 |
| `a` checked, floor 0.30 | 87.5% | 16% / 8% | +0.042 / +0.026 | +0.107 / +0.078 | −0.10 |
| `a` checked, floor 0.50 (secondary) | 90.4% | 9.5% / 6% | +0.047 / +0.031 | +0.104 / +0.089 | −0.16 |
| floor 0.30, vega weights | 85.9% | 16% / 8% | +0.031 / +0.020 | +0.072 / +0.054 | −0.12 |
| floor 0.30, inverse-band weights | 86.6% | 16% / 8% | +0.044 / +0.027 | +0.113 / +0.082 | −0.14 |

**Frozen (primary)**: `FitSettings(price_floor=0.10, require_bid=True,
weight="inv_band_sq", band_floor_frac=0.25, forward_strikes=5, min_points=8,
min_side_points=2, max_rmse_band=None, max_forward_spread=None,
min_minutes_to_close=1.0, a_bound="checked")`, settings tag `717997d67e58`.
A2 flag threshold **X = 0.5** (the fit price lies outside the quote).

Why:
- The checked `a` bound beats Zeliade's `a ≥ 0` on fit quality (+6 points inside) with
  the same coverage; `a ≥ 0` bound at zero on most snapshots.
- The 0.10 floor (the prompt's starting value) gives the widest SVI coverage of fly legs.
  Higher floors raise the inside share only by dropping cheap wings, which shrinks the
  fitted strike range so that 60–90% of fly-minutes get no SVI mark, and every A1
  difference gets worse.
- No candidate made the SVI mark better than the raw mid on A1 on development data.
- X = 0.5 had the least negative A2 lift on development data (0.75, 1.0 and 1.5 were
  −0.17, −0.24 and −0.30) and has a plain meaning.
- **Known before confirmation**: the frozen setting fails the A3 bar on development data
  (76.6% < 90%), as does every setting with usable coverage. Only floor 0.50 met it
  (90.4%), at 9.5% / 6% coverage.

**Secondary (sensitivity, no verdict)**: the same with `price_floor=0.50`, tag
`c37357a69bfa`, run on both confirmation samples and reported beside the primary, so the
result does not rest on a setting already known to miss A3. It cannot change a verdict.

### 1.4 Fly universes and windows

- **E0**: the fly the frozen baseline entry selects (`BaselineEntry()`, live selector,
  `configs/config.yaml` at the commit below, `vendor_1m` profile, read-only), from its
  entry minute (or 10:00 ET) to 15:30 ET.
- **Grid**: per session at 10:00 ET, with that minute's spot and VIX, centers at spot ±
  {0.5, 0.75, 1.0, 1.25} × the VIX expected move (`vix_expected_move`), rounded to 5;
  every width of the entry VIX's bucket; call flies above and put flies below. 10:00 →
  15:30 ET.
- **VIX bucket**: VIX at 10:00 ET: < 17, 17–25 (inclusive), > 25.

### 1.5 Tests and pass bars

**A1 (primary).** For each fly-minute `t` in the window with an SVI mark and raw mids at
`t` and `t + h`: `e_svi = |SVI(t) − mid(t+h)|`, `e_raw = |mid(t) − mid(t+h)|`, h = 1, 2,
5 minutes. Raw fly mid = sum of leg mids (bid + ask)/2 (equal to the dataset mark on vendor
data); observed as in `market.fly_path`.
- ΔMAE = pooled mean `e_svi` − pooled mean `e_raw` (ratio of session sums).
- ΔMedAE = mean over sessions of (median `e_svi` − median `e_raw`) within the session.
- 95% CIs: moving-block bootstrap over sessions in date order (`evaluate.
  block_bootstrap_indices`, 5-session blocks, 5,000 reps, seed 1), at least 20 sessions.
- **Pass on a sample** when, for **both** universes (E0 and grid) at **both** h = 1 and
  h = 5, ΔMAE < 0 and ΔMedAE < 0 and both CI upper bounds < 0. Also reported: h = 2, the
  executable-target version (target fly executable at `t + h`), coverage, VIX buckets.

**A2.** At `t` (10:00–15:30) an eligible quote is an OTM fit-eligible quote inside the fit's
range, also quoted (bid > 0, ask ≥ bid) and in range at `t + 1` and `t + 2` in the same
option type. Flag when `|mid − fit| > 0.5 × (ask − bid)`. Snap-back: `min(|dev(t+1)|,
|dev(t+2)|) ≤ 0.5 × |dev(t)|`, each `dev` against that minute's fit.
- Matched comparison: strata of `|K − F|` (≤10, 10–25, 25–50, 50–100, >100 points) ×
  spread (≤0.05, 0.10, 0.20, 0.50, >0.50); lift = flagged snap rate minus unflagged snap
  rate in the same stratum, weighted by flagged counts.
- **Pass** when the lift is ≥ 0.15 and its session-block bootstrap 95% CI lower bound is
  > 0. Also reported: precision (flagged snap rate), the 1-minute version, a placebo
  matched on `|dev|` instead of spread, and how often an E0 leg is flagged while held.

**A3 (adequacy gate).** Share of fitted points whose model price lies in `[bid, ask]`,
10:00–15:00 ET, pooled. **Pass ≥ 90%.** Reported by hour and VIX bucket with the
arbitrage-violation counts. If A3 fails on a confirmation sample, that sample's write-up
stops at A; A1, A2 and A4 are still reported (they are already computed) but carry no
claim.

**A4 (descriptive, no bar).** Schwab snapshots matched to the ThetaData minute containing
their quote time (`fidelity.quote_times`, latest snapshot per minute), 10:00–15:30 ET; same
flies; `|raw_S − raw_T|` versus `|SVI_S − SVI_T|`.

**B (descriptive)** runs only if A1 passes on both confirmation samples
(`svi_smile_study.py arming` refuses otherwise).

### 1.6 Conservative readings (assumptions)

- "Both universes" for A1 and "h = 1 and h = 5" are joint requirements.
- An SVI mark is defined only inside the fitted strike range; coverage is reported.
- Fits are cached per settings tag; any change to a setting changes the tag.
- A setting changed after a confirmation result would make that result exploratory; none
  is planned.

Pre-registration commit: **`453a1e1`** (2026-12-20 19:42 PT; the first confirmation run
started at 19:42:57 PT). No spent-holdout,
validation or Schwab session had been fitted when it was made; the fit cache confirms it.

## 2. Verdict

| Confirmation sample | A3 (adequacy, ≥ 90%) | A1 (primary) | A2 | B |
|---|---|---|---|---|
| Spent holdout 2024-07 → 2026-03 (357 sessions) | **FAIL** (75.9%) | **FAIL** | **FAIL** | not run |
| Validation 2026-03 → 2026-09 (128 sessions) | **FAIL** (60.4%) | **FAIL** | **FAIL** | not run |

- **A3 fails on both samples**, so by the plan neither write-up makes a claim beyond "raw
  SVI is not an adequate description of 1-minute SPXW 0-DTE quotes at this precision". A1
  and A2 are reported because they were computed in the same pass; they point the same way.
- **A1 fails**: the SVI mark is a *worse* predictor of the next raw mid than the raw mid
  itself, at h = 1 on both universes and both samples (CIs exclude zero on the wrong side),
  and at best tied at h = 5. The executable-target version is identical: on vendor data
  every observed fly is executable.
- **A2 fails**: quotes that sit outside the fit snap back *less* often than matched
  unflagged quotes (lift −0.066 and −0.078, CIs entirely below zero). Where the fit and
  the quote disagree, the quote persists; the disagreement is model misfit, not a bad quote.
- **B was not run**: it required A1 to pass on both confirmation samples.
- **A4 (descriptive)**: smoothing narrows the Schwab-vs-ThetaData fly-mark gap by about one
  cent on average (E0 0.174 → 0.166, grid 0.120 → 0.109; session-bootstrap CIs below
  zero). That is too small to explain a gap that came from a few-cent "ever in profit"
  arming knife edge being crossed in one source and not the other: smoothing moves both
  sources' marks by more than it brings them together.
- The secondary floor-0.50 setting (§1.3) does not change any verdict: A3 89.4% (holdout)
  and 83.1% (validation), both below 90%; A1 a near-tie with the raw mid on the 10–19% of
  fly-minutes it can mark (fails); A2 lift −0.015 and +0.019, neither distinguishable from
  zero (fails).

## 3. Results tables

Generated by `uv run python tools/research_studies/svi_smile_study.py tables` from the
summaries under `reports/research/svi-smile-20261220/`. Money-free units: option points
per fly (×100 for dollars). ΔMAE / ΔMedAE are SVI minus raw; **positive means the SVI mark
was worse**. Coverage is the share of fly-minutes with raw mids at `t` and `t+1` that also
had an SVI mark (all legs inside the fitted strike range).

**Fit quality (A3) and forward check** (inside share pooled over fitted points; arbitrage = fits with any g(k) < 0 on the fitted range; F − spot in points)

| Sample | Sessions | Fits 10–15 | Inside bid/ask 10–15 | A3 | Arb fits | F − spot median | abs p90 |
|---|---:|---:|---:|---|---:|---:|---:|
| dev | 585 | 99.8% | 77.1% | FAIL | 506 of 175363 | +0.06 | 0.62 |
| holdout | 357 | 99.9% | 75.9% | FAIL | 303 of 106891 | +0.11 | 0.87 |
| validation | 128 | 100.0% | 60.4% | FAIL | 583 of 38528 | +0.01 | 2.35 |
| holdout_secondary | 357 | 93.5% | 89.4% | FAIL | 37 of 100072 | +0.10 | 0.89 |
| validation_secondary | 128 | 96.7% | 83.1% | FAIL | 0 of 37256 | +0.00 | 2.43 |

**A1: SVI mark versus raw mid as a predictor of the raw mid h minutes later**

| Sample | Universe | h | Coverage | Pairs | MAE SVI / raw | ΔMAE [95% CI] | MedAE SVI / raw | ΔMedAE [95% CI] |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| dev | e0 | 1 | 14.3% | 16,735 | 0.297 / 0.263 | +0.034 [+0.021, +0.046] | 0.262 / 0.245 | +0.017 [+0.005, +0.028] |
| dev | e0 | 2 | 14.3% | 16,735 | 0.390 / 0.363 | +0.028 [+0.015, +0.040] | 0.348 / 0.342 | +0.007 [-0.004, +0.018] |
| dev | e0 | 5 | 14.3% | 16,735 | 0.582 / 0.564 | +0.018 [+0.006, +0.031] | 0.522 / 0.522 | -0.000 [-0.011, +0.011] |
| dev | grid | 1 | 40.8% | 1,873,457 | 0.303 / 0.274 | +0.029 [+0.024, +0.035] | 0.214 / 0.190 | +0.025 [+0.022, +0.028] |
| dev | grid | 2 | 40.8% | 1,873,457 | 0.402 / 0.380 | +0.022 [+0.017, +0.027] | 0.278 / 0.259 | +0.018 [+0.015, +0.022] |
| dev | grid | 5 | 40.8% | 1,873,457 | 0.611 / 0.599 | +0.012 [+0.009, +0.017] | 0.416 / 0.410 | +0.006 [+0.003, +0.009] |
| holdout | e0 | 1 | 37.1% | 40,360 | 0.250 / 0.235 | +0.015 [+0.010, +0.020] | 0.208 / 0.192 | +0.016 [+0.010, +0.022] |
| holdout | e0 | 2 | 37.1% | 40,360 | 0.334 / 0.324 | +0.010 [+0.006, +0.014] | 0.272 / 0.256 | +0.016 [+0.010, +0.023] |
| holdout | e0 | 5 | 37.1% | 40,360 | 0.506 / 0.503 | +0.003 [-0.001, +0.007] | 0.412 / 0.401 | +0.011 [+0.005, +0.019] |
| holdout | grid | 1 | 52.7% | 1,479,159 | 0.221 / 0.212 | +0.009 [-0.001, +0.015] | 0.115 / 0.106 | +0.009 [+0.007, +0.011] |
| holdout | grid | 2 | 52.7% | 1,479,159 | 0.293 / 0.289 | +0.004 [-0.006, +0.010] | 0.150 / 0.145 | +0.005 [+0.003, +0.007] |
| holdout | grid | 5 | 52.7% | 1,479,159 | 0.444 / 0.445 | -0.001 [-0.012, +0.005] | 0.224 / 0.225 | -0.001 [-0.003, +0.001] |
| validation | e0 | 1 | 65.7% | 27,790 | 0.255 / 0.232 | +0.023 [+0.017, +0.030] | 0.190 / 0.166 | +0.025 [+0.016, +0.033] |
| validation | e0 | 2 | 65.7% | 27,790 | 0.341 / 0.324 | +0.017 [+0.012, +0.023] | 0.247 / 0.227 | +0.020 [+0.012, +0.027] |
| validation | e0 | 5 | 65.7% | 27,790 | 0.522 / 0.513 | +0.009 [+0.004, +0.014] | 0.385 / 0.369 | +0.016 [+0.008, +0.024] |
| validation | grid | 1 | 64.4% | 648,609 | 0.176 / 0.159 | +0.017 [+0.013, +0.021] | 0.083 / 0.071 | +0.012 [+0.009, +0.015] |
| validation | grid | 2 | 64.4% | 648,609 | 0.233 / 0.222 | +0.011 [+0.008, +0.014] | 0.102 / 0.094 | +0.008 [+0.005, +0.011] |
| validation | grid | 5 | 64.4% | 648,609 | 0.351 / 0.346 | +0.005 [+0.002, +0.008] | 0.144 / 0.142 | +0.002 [-0.002, +0.005] |
| holdout_secondary | e0 | 1 | 10.2% | 11,077 | 0.263 / 0.260 | +0.003 [-0.005, +0.013] | 0.242 / 0.244 | -0.002 [-0.010, +0.004] |
| holdout_secondary | e0 | 2 | 10.2% | 11,077 | 0.355 / 0.355 | +0.000 [-0.007, +0.009] | 0.338 / 0.348 | -0.010 [-0.016, -0.003] |
| holdout_secondary | e0 | 5 | 10.2% | 11,077 | 0.537 / 0.543 | -0.005 [-0.014, +0.004] | 0.512 / 0.528 | -0.016 [-0.025, -0.008] |
| holdout_secondary | grid | 1 | 19.4% | 543,324 | 0.257 / 0.263 | -0.006 [-0.030, +0.009] | 0.154 / 0.151 | +0.003 [+0.001, +0.005] |
| holdout_secondary | grid | 2 | 19.4% | 543,324 | 0.342 / 0.351 | -0.009 [-0.035, +0.007] | 0.209 / 0.210 | -0.001 [-0.003, +0.001] |
| holdout_secondary | grid | 5 | 19.4% | 543,324 | 0.526 / 0.538 | -0.013 [-0.038, +0.003] | 0.325 / 0.329 | -0.004 [-0.007, -0.002] |
| validation_secondary | e0 | 1 | 14.9% | 6,320 | 0.252 / 0.248 | +0.004 [-0.000, +0.008] | 0.267 / 0.260 | +0.007 [-0.007, +0.018] |
| validation_secondary | e0 | 2 | 14.9% | 6,320 | 0.348 / 0.346 | +0.002 [-0.002, +0.005] | 0.345 / 0.343 | +0.002 [-0.019, +0.016] |
| validation_secondary | e0 | 5 | 14.9% | 6,320 | 0.544 / 0.544 | -0.000 [-0.004, +0.003] | 0.549 / 0.558 | -0.009 [-0.028, +0.006] |
| validation_secondary | grid | 1 | 16.4% | 165,052 | 0.223 / 0.220 | +0.003 [+0.000, +0.006] | 0.150 / 0.150 | -0.001 [-0.003, +0.002] |
| validation_secondary | grid | 2 | 16.4% | 165,052 | 0.307 / 0.306 | +0.001 [-0.002, +0.003] | 0.207 / 0.209 | -0.002 [-0.005, +0.000] |
| validation_secondary | grid | 5 | 16.4% | 165,052 | 0.477 / 0.479 | -0.002 [-0.004, +0.000] | 0.326 / 0.329 | -0.003 [-0.006, -0.001] |

**A1 verdicts** (pass needs ΔMAE and ΔMedAE < 0 with CI upper < 0 at h = 1 and h = 5)

| Sample | A1 E0 | A1 grid | A1 |
|---|---|---|---|
| dev | fail | fail | FAIL |
| holdout | fail | fail | FAIL |
| validation | fail | fail | FAIL |
| holdout_secondary | fail | fail | FAIL |
| validation_secondary | fail | fail | FAIL |

**A1 and A3 by VIX at 10:00 ET** (ΔMAE, SVI minus raw)

| Sample | VIX | Sessions | Inside 10–15 | Grid ΔMAE h1 | Grid ΔMAE h5 | E0 ΔMAE h1 | E0 ΔMAE h5 |
|---|---|---:|---:|---:|---:|---:|---:|
| dev | <17 | 242 | 79.4% | +0.014 | +0.003 | +0.012 | +0.000 |
| dev | 17-25 | 229 | 75.0% | +0.033 | +0.015 | +0.053 | +0.033 |
| dev | >25 | 114 | 77.2% | +0.048 | +0.022 | +0.014 | +0.018 |
| holdout | <17 | 170 | 77.1% | +0.012 | +0.002 | +0.016 | +0.005 |
| holdout | 17-25 | 159 | 75.6% | +0.013 | +0.004 | +0.014 | +0.002 |
| holdout | >25 | 28 | 73.8% | -0.021 | -0.036 | +0.012 | -0.001 |
| validation | <17 | 60 | 64.6% | +0.014 | +0.003 | +0.017 | +0.006 |
| validation | 17-25 | 57 | 59.6% | +0.015 | +0.004 | +0.028 | +0.011 |
| validation | >25 | 11 | 49.3% | +0.040 | +0.021 | +0.032 | +0.010 |
| holdout_secondary | <17 | 170 | 91.0% | +0.003 | -0.002 | +0.004 | -0.002 |
| holdout_secondary | 17-25 | 159 | 90.6% | +0.007 | +0.002 | +0.005 | -0.002 |
| holdout_secondary | >25 | 28 | 84.6% | -0.052 | -0.065 | -0.004 | -0.022 |
| validation_secondary | <17 | 60 | 89.4% | +0.001 | -0.002 | -0.001 | -0.001 |
| validation_secondary | 17-25 | 57 | 81.4% | +0.003 | -0.002 | +0.005 | +0.000 |
| validation_secondary | >25 | 11 | 72.4% | +0.013 | +0.002 | +0.020 | +0.003 |

**A2: quotes outside the fit (X = 0.5) and two-minute snap-back**

| Sample | Flag share | Precision 2m | Matched unflagged | Lift [95% CI] | Lift 1m | abs-dev placebo lift | E0 held minutes with a flagged leg | A2 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| dev | 22.3% | 29.3% | 35.7% | -0.064 [-0.079, -0.048] | -0.042 | -0.131 | 32.8% | FAIL |
| holdout | 23.6% | 28.3% | 34.9% | -0.066 [-0.081, -0.050] | -0.042 | -0.110 | 38.7% | FAIL |
| validation | 38.9% | 22.8% | 30.6% | -0.078 [-0.091, -0.061] | -0.050 | -0.143 | 65.9% | FAIL |
| holdout_secondary | 10.1% | 38.7% | 40.2% | -0.015 [-0.051, +0.035] | -0.003 | -0.091 | 11.2% | FAIL |
| validation_secondary | 16.2% | 40.9% | 39.0% | +0.019 [-0.010, +0.073] | +0.020 | -0.094 | 18.5% | FAIL |

**A3 by hour (ET)**

| Sample | Hour (ET) | Inside | Points per fit | Arb share |
|---|---:|---:|---:|---:|
| dev | 9 | 68.5% | 42.0 | 0.5% |
| dev | 10 | 73.9% | 38.3 | 0.2% |
| dev | 11 | 75.7% | 34.3 | 0.3% |
| dev | 12 | 76.4% | 31.0 | 0.1% |
| dev | 13 | 78.3% | 27.6 | 0.2% |
| dev | 14 | 83.8% | 22.3 | 0.7% |
| dev | 15 | 92.0% | 14.9 | 0.5% |
| holdout | 9 | 64.6% | 64.4 | 0.3% |
| holdout | 10 | 70.0% | 60.8 | 0.1% |
| holdout | 11 | 73.7% | 54.6 | 0.1% |
| holdout | 12 | 77.1% | 48.4 | 0.1% |
| holdout | 13 | 79.6% | 42.0 | 0.4% |
| holdout | 14 | 83.9% | 31.4 | 0.8% |
| holdout | 15 | 90.9% | 18.8 | 0.5% |
| validation | 9 | 54.1% | 82.8 | 0.4% |
| validation | 10 | 51.5% | 77.1 | 0.9% |
| validation | 11 | 54.2% | 68.3 | 0.3% |
| validation | 12 | 61.1% | 61.3 | 1.3% |
| validation | 13 | 69.1% | 52.5 | 1.7% |
| validation | 14 | 76.1% | 37.3 | 3.4% |
| validation | 15 | 84.7% | 18.4 | 2.3% |
| holdout_secondary | 9 | 78.7% | 37.4 | 0.0% |
| holdout_secondary | 10 | 85.2% | 33.8 | 0.0% |
| holdout_secondary | 11 | 89.1% | 29.4 | 0.0% |
| holdout_secondary | 12 | 90.8% | 25.6 | 0.0% |
| holdout_secondary | 13 | 92.1% | 21.7 | 0.1% |
| holdout_secondary | 14 | 93.8% | 18.1 | 0.0% |
| holdout_secondary | 15 | 97.4% | 14.9 | 0.0% |
| validation_secondary | 9 | 78.5% | 41.9 | 0.3% |
| validation_secondary | 10 | 76.7% | 36.4 | 0.0% |
| validation_secondary | 11 | 79.7% | 29.7 | 0.0% |
| validation_secondary | 12 | 85.0% | 25.2 | 0.0% |
| validation_secondary | 13 | 89.6% | 20.2 | 0.0% |
| validation_secondary | 14 | 94.4% | 15.5 | 0.0% |
| validation_secondary | 15 | 97.3% | 12.6 | 0.0% |

**A4: Schwab versus ThetaData on matched minutes** (validation overlap; gap = |Schwab − ThetaData| fly mark)

A4: 126 sessions, 39,157 matched minutes, timing {'snapshot_time': '126'}

| Universe | Scope | Pairs | Raw gap mean / median | SVI gap mean / median | Δ mean gap [95% CI] |
|---|---|---:|---:|---:|---:|
| e0 | all | 25,371 | 0.174 / 0.100 | 0.166 / 0.084 | [-0.009, -0.005] |
| e0 | <17 | 11,598 | 0.137 / 0.075 | 0.131 / 0.070 | [-0.008, -0.005] |
| e0 | 17-25 | 11,027 | 0.189 / 0.100 | 0.180 / 0.094 | [-0.010, -0.004] |
| e0 | >25 | 2,746 | 0.270 / 0.150 | 0.257 / 0.139 | – |
| grid | all | 593,782 | 0.120 / 0.050 | 0.109 / 0.035 | [-0.014, -0.009] |
| grid | <17 | 246,119 | 0.094 / 0.050 | 0.084 / 0.027 | [-0.010, -0.008] |
| grid | 17-25 | 286,854 | 0.125 / 0.050 | 0.112 / 0.036 | [-0.019, -0.009] |
| grid | >25 | 60,809 | 0.206 / 0.100 | 0.197 / 0.077 | – |

## 4. Other findings

**Forward versus the dataset spot.** The parity forward sits a few cents above the vendor
index on average (median +0.06 dev, +0.11 holdout), with |gap| p90 0.62 and 0.87 points;
the five parity estimates agree to within 0.05–0.075 points (median range). On dev and the
holdout the gap is smallest with no time shift, so spot and quotes are aligned. On the
**validation** sample it is much wider (|gap| median 0.73, p90 2.35) and equally small with
the spot shifted one minute later: the 2026 spot lags the option quotes by about half a
minute. The owner's minute CSV is usable only to 2025-12-09, so 2026 vendor sessions take
their spot from another source. The SVI fit uses the parity forward and is unaffected, but
the research core's `vendor_1m` entry selection uses that spot, so 2026 vendor replays
select flies on a slightly stale spot. Not investigated further here; worth a look before
the validation sample is used for selection-sensitive work. About 0.13% of validation
minutes (11 sessions) have no spot at all.

**Fit quality pattern.** The inside share rises through the day (dev 74% at 10:00 to 92%
after 15:00) because fewer strikes are quoted above the floor and spreads widen; it is
worst on the 2026 validation sample (52% at 10:00), where more strikes are quoted with
tighter spreads. Arbitrage violations are rare (0.3–1.5% of fits). The misses are small in
absolute terms (1.5–5 cents on one-tick quotes) and spread across moneyness: raw SVI is a
little too stiff for the 0-DTE smile at one-tick precision, rather than wrong in one wing.

**Extrapolation.** Fits whose vertex lies beyond the quoted strikes extrapolate wings at
the Lee slope bound and price far legs absurdly (100+ points for a 20-wide fly). Any use of
SVI for fly marks must stay inside the quoted range, which leaves late-day E0 flies (cheap
wings under the price floor) without an SVI mark most of the time (E0 coverage 14–66%).

**VIX > 25.** The holdout grid at VIX > 25 (28 sessions) is the only cell where the SVI
mark beat the raw mid (ΔMAE −0.021 at h1). Validation VIX > 25 (11 sessions) went the
other way (+0.040). Post hoc, small, and not a finding.

## 5. Limitations

- **One-minute NBBO snapshots, not ticks.** Each minute is the vendor's quote state at the
  minute mark; legs can be stale relative to each other within the minute. A smile can
  only help with noise that is visible at this sampling, and the live monitor polls every
  ~2.6 s (`monitoring_leg_quotes`), which this study does not cover.
- **Vendor spot versus parity forward.** Fits use the parity forward. The vendor spot is
  aligned on 2022–2025 but lags on 2026 (§4); E0 entries on 2026 vendor data inherit that.
- **All years were studied before.** Every sample here was used in earlier SPX studies;
  only the fit settings are protected by the dev → confirmation split. Nothing here is a
  strategy result.
- **0-DTE fits degrade near the close.** Points per fit fall from ~38–77 at 10:00 to
  ~15–19 after 15:00; the windows stop at 15:30 (A1/A2) and 15:00 (A3) for that reason.
- **A1 measures prediction of the next raw mid,** which is itself noisy. A smoother mark
  can be a better estimate of "true value" and still lose this test if its model error
  exceeds the quote noise it removes. Here the SVI model error (the h = 1 penalty is 1.5–3.4
  cents per fly) exceeds the transient noise; the h = 5 near-tie shows the two converge as the
  market moves.
- **A2 matching** is on distance and spread; a flagged quote is by construction far from
  the fit, so regression to the mean favours snap-back. It still lost, which strengthens
  the reading that flags mark persistent model misfit.
- **A4 matching** uses Schwab `snapshot_time` (no quote-event times in these sessions), so a
  Schwab snapshot taken `x` seconds after the minute is compared with the vendor state at
  the minute mark.
- Settings were frozen with one known A3 failure on dev; the floor-0.50 sensitivity shows
  the conclusion does not depend on that choice.
- Summaries record the git SHA at write time: `d9e1e66` (holdout), `144da16` (validation
  first run, cross) and later; the measurement code is unchanged from `453a1e1` in all of
  them (later commits add the `tables` command, a header fix, and a NaN-safe forward
  summary, after which validation was re-run and matched the first run except the forward
  statistics).

## 6. Recommendation

**Stop here.** A raw SVI smile does not give a better fly mark than the 4-leg mid on
1-minute SPXW 0-DTE quotes: it fails the adequacy gate on both confirmation samples, it is
a worse one-minute predictor of the next mid, its flags pick out model misfit rather than
bad quotes, and it narrows the Schwab-vs-ThetaData gap by only about a cent. There is no
basis for a forward test of SVI-mark arming. If quote noise in exit arming is still a
concern, the cheaper direction is the one the 2026-10-01 follow-up already pointed at: arm
on a peak threshold (for example the 1.75× variant) or require confirmation across polls,
evaluated with its own pre-registration. Test B was not run.

## 7. Reproduction

```bash
export BUTTERFLY_RESEARCH_CACHE=/mnt/Repos/Trading/Butterflyguy/data/research_cache
S=tools/research_studies/svi_smile_study.py
uv run python $S tune                                   # dev only (39 sessions)
uv run python $S measure --dataset dev
uv run python $S measure --dataset holdout
uv run python $S measure --dataset validation
uv run python $S cross
uv run python $S measure --dataset holdout --secondary
uv run python $S measure --dataset validation --secondary
uv run python $S tables
```

Four workers (the default) with BLAS pinned to one thread per worker; a full run of the
above is about 2.5 hours on the owner's workstation. Larger pools rebooted the machine
twice on 2026-12-20.
