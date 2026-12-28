# SPX regime adaptation prospective v3 — status, December 27, 2026

**Verdict: pending.** Original v3 freeze preserved (freeze UTC
`2026-12-23T19:16:19.600145+00:00`, first eligible session `2026-12-24`); no
threshold, protocol, preregistration, strategy rule, or historical artifact changed.

## Frozen state

- Manifest SHA-256 `f59114218e5843cbe6a6040e3638839cf8e56838dfcb89e871c539f98e42f860`
- Protocol SHA-256 `07184f9e91466cc245f18881c4ca9ff6b90ea62992c3ef788d94d359635c0242`
- Preregistration SHA-256 `aa061e80fdfe3423988912f6c7630cb64876b35d00761ce25bc6d8272a66a408`
- Config SHA-256 `97f6bbdd1bc7e90fab7dc8788194fd70bd03360fb1a3155b3aeed691703b4694`
- Frozen source commit `0434745bb51128a559f2db4ffb093b447b2c1abd`

The main checkout's `prospective.py verify` still fails closed on `config.py` and
`metrics.py` because production commits after the freeze changed them. Frozen execution
now runs from a safely staged immutable checkout of commit `0434745` via the versioned,
pinned `deploy/spx-prospective/frozen_runner.py` compatibility shim (SHA-256
`8b6b1ce324d378e98062b0a6d566c6e73b4f8f5994c3fadbcf925788722af4a2`), which enforces
frozen `src/` import origins, sanitizes ambient environment overrides, and runs inside
a private non-symlink staging directory before atomic generation publication. The
original `prospective.py` hash (`fa56cd0c…`) is unchanged.
The attempted 2026-12-27 re-freeze (cohort start 2026-12-28) was rejected and archived;
it is not part of the study.

## December 24, 2026 — eligible session 1

- Archive: `data/spx-subminute/2026-12-24.jsonl.zst` SHA-256 `86c3961d…`, manifest
  verified, early close `13:00:00` ET, receipt span `14:59:02.580810` →
  `17:59:57.564384` UTC, max receipt gap `10.295 s`, 1 dropped tick; manifest check
  passes.
- Evaluation result: evidence hash `186c1212852bc42871c7b0a414a70f187254ae0b5122c96d0449e6ecb99786c4`,
  coverage `archive_complete`, outcome `closed_priced_trade`, eligible, in cohort.
- State: RMS10 `1.5507`, RMS20 `1.2182` (both inactive; threshold 0.85), 187 prior
  observations through 2026-12-23, no 14-day reset.
- Frozen trials: placement E0/CLOSER/RMS20_CLOSER all selected CALL 7430/7460/7490
  (30W wing width; 60-point total span), entry debit 2.80, primary positive-credit net
  **−$249.76**, delayed **−$229.76**, `drawdown_late_morning` at peak 7.725; exit
  E0/RMS10_TIGHT same, TIGHT exits earlier at index 1217 for net **−$14.76**. All arms
  resolved; no unresolved outcomes. (Note: pre-existing frozen `candidate-journal.csv`
  logs `CLOSER`'s `requested_anchor` using `candidate.vix` rather than `select_vix`;
  actual strike selection used `select_vix`, and frozen `prospective.py` is left
  untouched — logged for a future v4 protocol only.)
- Official SPX close for 2026-12-24 is absent from Helios `daily_bars` as of
  2026-12-27. It remains pending (health: `missing_official_closes: ["2026-12-24"]`)
  and no close was synthesized. The intraday exit resolved the session; the 12-24
  state observation will be recorded only when official settlement evidence lands.

## January expectations / blockers

- Eligible sessions remain **1 / 60** (stop 120); RMS10-active opportunities 0 / 20;
  baseline large winners 0 / 10; unresolved 0. Next eligible session is 2026-12-28.
- Blocking evidence: official close for 2026-12-24 (settlement/state); no other
  missing eligible archive through 2026-12-27.
- Health and metrics: `reports/research/research-health.json`,
  `reports/research/spx-prospective-metrics.prom`.
- Reports: `reports/research/spx-regime-adaptation-prospective-v3/report.md` and
  `status.json` regenerated `2026-12-28T01:33:57Z`.
