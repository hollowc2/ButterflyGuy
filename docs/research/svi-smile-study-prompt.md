# Task prompt: SVI smile study for SPX 0DTE fly marks (offline, descriptive)

Written 2026-12-20 for a fresh Claude Code session (Opus 5.5, high effort) in
`/mnt/Repos/Trading/Butterflyguy`. Read `AGENTS.md` first. It is authoritative.

## Goal in one paragraph

Fit an SVI implied-vol smile to each 1-minute SPXW 0DTE chain snapshot we already have
locally. Then answer, with pre-registered pass bars: (A) is a fly value read off the fitted
smile a *better measurement* of the fly than the raw 4-leg mid, and does the fit catch bad
quotes? (B) Descriptively, how often did past drawdown-exit arming ("ever in profit") or
exits trigger on mark noise that the smoothed mark would not have shown? Nothing here
changes live trading. Live uses are a later, separate decision for the owner.

## Hard constraints

- **Offline only.** Don't touch Helios: no SSH, no SSH tunnel, no DB, no Docker, no
  containers, no timers, no `research export`. Don't run anything that calls Schwab. Every
  input below is already on local disk.
- **Don't change live code or existing research-core behaviour.** That means no edits to
  `src/butterfly_guy/{strategy,execution,position,risk,services,data,db,core}/`,
  `configs/`, `infra/`, `deploy/`. Don't change the behaviour of existing modules in
  `src/butterfly_guy/research/` either. The frozen fill-aware pre-registration
  (`prereg/spx-fill-aware-v1`, verdict at N=15) depends on the research core, and the
  SPX live session on Mon 2026-12-21 runs from the released image. Put new code in **new
  files only**. Importing existing modules is fine.
- **No registry records.** Don't `register`, `holdout`, `port` or `shadow`. Treat this like
  `diagnose.py`/`mechanism.py`: DESCRIPTIVE output, no registry entry.
- **Work in a new worktree:**
  `git worktree add .worktrees/svi-smile-study -b research/svi-smile-20261220 main`.
  Don't touch the existing worktrees (`spx-prospective-v2`, `time-warp`); some back
  systemd units. Commit on the branch. Don't push or open a PR until the owner says so.
- **Don't print secrets.** Never read or dump `.env` or `tokens.json`.
- **Licensing:** implement SVI from the papers (Gatheral 2004; Gatheral & Jacquier 2014;
  Zeliade 2009 quasi-explicit calibration). Don't copy from `BitraAI/gex_app` (All Rights
  Reserved) or `EazyDuz1t/EzOptions-Schwab` (GPL-3).
- **ThetaData licence:** personal, non-commercial. Never commit vendor data or derived
  per-quote dumps. Commit summary tables only. Outputs that contain quotes stay under
  gitignored paths.
- Report times to the owner in Pacific time. Before each commit, run
  `uv run pytest <your new tests>` and `uv run ruff check .`, plus the full `uv run pytest`
  once at the end. Run `graphify update .` after code changes, as AGENTS.md says
  (binary `/home/billy/.local/bin/graphify`).

## Inputs (all local)

Set `BUTTERFLY_RESEARCH_CACHE=/mnt/Repos/Trading/Butterflyguy/data/research_cache`.
Datasets are loaded with `butterfly_guy.research.dataset.Dataset`. The layout is in
`dataset.py`'s docstring: a dense ts × strike grid, `{C,P}_{bid,ask,mark}`, NaN where
unrecorded, never imputed.

| Dataset | Sessions | Source | Notes |
|---|---|---|---|
| `spx_0dte_local_durable_development_20261001` | 585, 2022-01-03 → 2024-06-28 | ThetaData 1m NBBO | **Fit and tune here only** |
| `spx_0dte_local_durable_spent_holdout_20261003` | 357, 2024-07-01 → 2025-12-09 | ThetaData | Confirmation sample: run once with frozen settings |
| `spx_0dte_local_durable_validation_20261001` | 128, 2026-03-17 → 2026-09-25 | ThetaData | Second confirmation sample |
| `spx_0dte` | 134, 2026-03-13 → 2026-09-28 | Schwab (Helios export, already local) | Has Schwab IV/delta. Use for the cross-source check |

All of these years were used in earlier studies, so every result is post hoc for strategy
purposes. Test A is a *measurement* question, so the dev → confirmation split still guards
against overfitting the fit settings. Vendor datasets have **no IV and no Greeks**: solve
IV yourself. Their spot comes from the owner's minute CSV or a flagged parity spot (see
`research/entry.py` profile `vendor_1m`, and `research/fidelity.py` for the parity code).
The raw archive is `data/thetadata/spxw_0dte/quote_1m/` (2020–21 too) if you need it. Its
README explains the conventions, e.g. bid 0 / ask 0 means no quote yet.

Read before coding: `docs/research/research-core.md`, `research/market.py` (`DayMarket`,
`FlyPath`, `fly_path`), `research/exits.py` (`PeakTrailer.reason`, the arming condition),
`research/entry.py`, `quant_engine/iv_model.py` (the current linear skew, for context),
and in `docs/research/strategy-discovery-journal.md` the 2026-10-01 entries (Schwab vs
ThetaData gap; GEX). Also skim `reports/research/spx-fly-geometry-20261029/summary.json`.

## Phase 1: the fit (new module `src/butterfly_guy/research/svi.py` + `tests/test_svi.py`)

Per snapshot (one session, one minute):

1. **Forward:** estimate `F` from put-call parity, `F ≈ K + C_mid − P_mid` over the few
   strikes nearest spot where both sides are two-sided and tight. Take a robust centre
   (median), with r·T ≈ 0 for 0DTE. Record the spread of the estimates as a quality flag.
   Compare it to the dataset's spot and report the typical gap.
2. **Time to expiry:** minutes to 16:00 ET (13:00 on early closes; the dataset manifest
   gives the cutoff) converted to years. Use the same convention everywhere and state it.
3. **Points:** OTM side only (puts with K < F, calls with K ≥ F). Two-sided quotes with
   `ask ≥ bid ≥ 0`. Drop deep wings where the mid is below a floor (start at 0.10 and
   justify the final choice on dev data only). Solve Black-76 IV from the mid. Bracketing
   plus a short Newton/bisection in numpy is enough, and scipy is available here if useful.
   Keep the bid-IV and ask-IV band for weighting and evaluation.
4. **Raw SVI** in total variance `w = σ²T` against `k = ln(K/F)`:
   `w(k) = a + b(ρ(k − m) + sqrt((k − m)² + s²))`. Use quasi-explicit calibration with
   weights from the inverse IV-band width (or vega). Choose bounds that keep `b ≥ 0`,
   `|ρ| < 1`, `s > 0`, and `a + b·s·sqrt(1 − ρ²) ≥ 0`.
   Warm-start from the previous minute's parameters, which speeds it up and keeps it stable.
   Return `None` (with a reason) when there are too few points, the fit fails, or it is
   degenerate. Never raise on bad data.
5. **Arbitrage check:** Gatheral's `g(k) ≥ 0` on a grid across the fitted range. Count and
   report violations; don't silently clip.
6. **Smoothed prices:** Black-76 call and put values at any strike from the fitted smile
   and `F`. Smoothed fly value = `V(K_low) + V(K_high) − 2·V(K_center)` for the fly's
   type. This value is the "SVI mark".

Tests: recover known parameters from synthetic SVI data (exact and noisy); the IV solver
round-trips; the parity forward recovers a known F; a flat smile prices like flat-vol
Black-76; a planted arbitrageable smile is flagged; bad or empty input returns `None`. Also
a speed check: the full dev set must be feasible. If fitting every minute is too slow,
fit every minute from 09:45–15:30 ET and say so. Cache fitted parameters per session under
a gitignored path, e.g. `data/research_cache/_svi_fits/<dataset>/<date>.parquet`.

## Pre-registration (do this BEFORE any results on a confirmation sample)

After Phase 1 runs on **dev data only**, freeze every setting: price floor, weights,
forward method, time window, fit-quality filters, outlier threshold. Write them, plus the
pass bars below, into `docs/research/svi-smile-study-2026-12-20.md` and **commit that file
before running anything on the spent-holdout or validation datasets.** Quote the commit
hash in the final report. If you change a setting after seeing confirmation results, say
so and treat the result as exploratory.

## Phase 2, test A: is the SVI mark a better measurement?

Script: `tools/research_studies/svi_smile_study.py` (new). Outputs go under
`reports/research/svi-smile-20261220/` (summaries only; no per-quote vendor data
committed).

Fly universe: (i) the flies live selection would have chosen. Use the E0 baseline entries
via the existing research core, read-only, with the `vendor_1m` profile on vendor data.
(ii) A fixed grid around them: centers 0.5–1.25 EM, widths as live uses, both directions,
so the result isn't specific to one geometry. Window 10:00–15:30 ET.

- **A1. Predicting the next price (primary).** For each fly and minute t, compare
  `|SVI_mark(t) − raw_mid(t+h)|` with `|raw_mid(t) − raw_mid(t+h)|` for h = 1, 2, 5 min.
  Pass: SVI is closer on median and on mean absolute error at h = 1 and h = 5, with a
  session-level paired bootstrap 95% CI that excludes zero. Use moving-block bootstrap over
  sessions; `research/evaluate.py` has one you can import. Also report against the future
  *executable* mid (only where all legs are executable).
- **A2. Flagged quotes snap back.** Flag a leg quote when its mid sits outside the fitted
  price by more than X of its own bid/ask width (X frozen on dev). Pass: on confirmation
  data, flagged quotes move toward the fit over the next 1–2 minutes markedly more often
  than unflagged quotes with the same distance-from-spot and width. Report precision and
  how often a flagged quote is a fly leg in the E0 trades.
- **A3. Fit quality.** Share of fitted option prices inside the bid/ask, by time of day and
  VIX bucket (< 17, 17–25, > 25), and the arbitrage-violation count. Pass: inside the
  bid/ask for ≥ 90% of fitted points 10:00–15:00 ET. This is an adequacy gate; if it
  fails, stop and report.
- **A4. Cross-source check** (the `spx_0dte` Schwab dataset overlaps the validation dataset
  2026-03-17 → 09-25). For matched minutes and flies, compare raw Schwab mid vs raw
  ThetaData mid, and SVI(Schwab) vs SVI(ThetaData). If smoothing shrinks the gap between
  the two sources, that supports "the 10-01 Schwab vs ThetaData backtest gap was quote
  noise." Descriptive; no pass bar.

Report every test per dataset (dev, spent holdout, validation) and per VIX bucket. Name the
primary result plainly: pass or fail on each confirmation sample.

## Phase 3, test B: exit arming on noise (descriptive only)

Only if A1 passes on both confirmation samples. Otherwise write up A and stop.

Using the E0 entries, run the existing exit loop twice per trade: once on the raw mark path
(as today) and once with the SVI mark as `value`. Do this in a **new** wrapper that builds
the alternative mark path and feeds it to the existing `PeakTrailer`/exit functions without
modifying them. Count:

- trades where "ever in profit" arming happened on the raw mark but never on the SVI mark,
  and the reverse;
- trades whose exit time or exit reason differs, and the P&L difference at midpoint and
  under the research core's stressed fills.

Treat this strictly as descriptive and post hoc. It may motivate a pre-registered forward
test later, but it can't justify a strategy change. Say so in the report. Don't touch
`position/state_machine.py` or `strategy/profit_policy` code.

## Deliverables

1. Branch `research/svi-smile-20261220` (worktree `.worktrees/svi-smile-study`) with
   `research/svi.py`, `tests/test_svi.py`, `tools/research_studies/svi_smile_study.py`.
2. `docs/research/svi-smile-study-2026-12-20.md`: frozen settings and pass bars (committed
   before confirmation runs), method, results tables, limitations, and a short
   recommendation. Limitations to cover:
   - 1-minute NBBO snapshots, not ticks;
   - vendor spot vs parity forward;
   - all years previously studied;
   - 0DTE fits degrade near the close.
3. A new dated entry in `docs/research/strategy-discovery-journal.md`, matching the style of
   existing entries.
4. A short final message to the owner covering:
   - what was built;
   - pass/fail on A1–A3 per confirmation sample;
   - the headline numbers;
   - the B counts, if run;
   - the one next step you recommend, e.g. "pre-register a forward test of SVI-mark
     arming" or "stop here".

   Plain language, short. The details live in the report.

## If something is unclear

Prefer the conservative reading and note the assumption in the report. Stop and ask only
if continuing would require touching Helios, live code, the registry, or the frozen
pre-registration.
