# SPX fill-aware v1 — status, December 27, 2026

**Verdict: pending (3 of 15 scoreable automated sessions accounted for).** The
registered protocol (`prereg/spx-fill-aware-v1`, tag
`97da4bc656f4b8848ca8cea34d045c227e6fe65d`), both execution scenarios, all thresholds,
and the 15-session decision gate are unchanged.

## Sessions

| # | Date | Live | T `touch_only` | M `mid_cross_deterministic` | Evidence |
|---:|---|---|---|---|---|
| 1 | 2026-12-21 | trade 100011, CALL 7360/7400/7440, net −$19.40 | net +$75.24 | net +$75.24 | existing scorecard |
| 2 | 2026-12-22 | trade 100012, PUT 7200/7240/7280, net −$139.40 | net −$159.76 | net −$79.76 | **recovered** scorecard |
| 3 | 2026-12-23 | trade 100013, PUT 7260/7290/7320, net −$199.40 | net −$204.76 | net −$199.76 | existing scorecard (header says "session 2" from before the 12-22 recovery; retained unchanged) |

– 2026-12-22 disposition: not excluded legitimately and not recorded elsewhere; it
was an accidental ingestion/validation omission. The live pilot activated with
`OBSERVE=0`, trade 100012 exited automatically on `drawdown_morning`, the posted net
was **−$139.40**, and the finalized archive SHA-256
`600bd03b4e76608d1bca92da09254314118b954c030dcadcde577ccde9282121` had zero dropped
ticks. It is now chronologically session 2 and is included in the 15-session cohort.
– 2026-12-24 has a finalized recorder archive but no recorded live-pilot activation
release/markers; it is not an eligible automated pilot session.
– No manual closes in sessions 1–3; unresolved outcomes 0. Missing eligible pilot
sessions through 2026-12-27: 0 (`pilot-sessions.json` vs scorecards/evidence).

## Arming semantics difference (documented, not changed)

The registered scenarios use `live_ge_breakeven` arming (`mark >= entry`), preserved
by the frozen tag's `_PolicyProfitStateMachine`. The current production runtime uses
strict profitability (`mark > entry`) before arming (`ProfitStateMachine`). The
registered experiment was **not** modified; a separate versioned or diagnostic study
is recommended if the runtime difference is to be evaluated prospectively.

## Verification and remaining work

- Frozen tag/config/profile verification passes (`research_health.py`): commit
  `97da4bc…`, config `97f6bbdd…`, profile `225d2262…`.
- **HEAD drift and frozen runner wrapper:** `main` HEAD currently differs from tag
  `prereg/spx-fill-aware-v1` in `src/butterfly_guy/research/fill_aware/evidence.py` and
  `timing.py` (+28/−10 lines). Do **not** execute the bare `prereg/spx-fill-aware-v1.md`
  CLI command directly against mutable `HEAD`. Instead, run prospective fill-aware
  sessions via the versioned wrapper `deploy/spx-prospective/run_fill_aware.py`, which
  verifies the tag commit, config, profile, and materialized bundle hashes, enforces
  frozen `src/` import origins in a sanitized environment, and writes a `provenance.json`
  sidecar recording `git_commit`, `git_tag`, `config_sha256`, `profile_sha256`, and
  `engine_sha256` alongside `run_metadata.json` without modifying frozen code.
- December 22 evidence was copied read-only from Helios into
  `reports/research/spx-fill-aware-prereg-v1/2026-12-22-evidence/` with
  `retrieval-manifest.json`; both frozen scenarios ran from a materialized tag bundle.
- 12 sessions remain to the 15-session decision point. Next eligible pilot session is
  the next activated SPX live session (currently 2026-12-28 release prepared; not yet
  occurred).
- This study does not change trading behavior; no orders, credentials, or production
  services were modified.
