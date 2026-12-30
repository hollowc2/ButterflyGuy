# ButterflyGuy SPX prospective research integrity — engineering report (2026-12-27)

## 1. Executive summary

Two research-integrity failures were confirmed and repaired without changing trading
code, strategy parameters, thresholds, credentials, production databases, or live
scheduling.

1. **The frozen v3 regime study could not run because its verification hashed mutable
   production files.** The freeze was made from commit `0434745`
   (`2026-12-22T21:05:23-08:00`). Main later received `4d0c854` (authored
   `2026-12-22T16:38:22-08:00`), which changed `src/butterfly_guy/core/config.py` and
   `src/butterfly_guy/core/metrics.py` (the only two manifest-tracked research
   dependencies changed after the freeze). Both changes are behavior-neutral for the
   study (optional config fields/env overrides and additional Prometheus objects), but
   the correlation check correctly failed closed. Every scheduled ingestion attempt
   between December 24 and December 26 failed on `verify`; the December 24 archive was
   nevertheless collected and verified locally. The original frozen protocol was
   recovered faithfully from the immutable commit and a pinned compatibility shim; the
   original manifest, protocol, preregistration, strategy config, thresholds and
   evaluation logic are unchanged.
2. **The fill-aware v1 study was missing eligible session 2026-12-22.** Live activation
   markers, verified trade 100012, automated `drawdown_morning` exit, posted net
   **−$139.40**, and a complete recorder archive were present. The session was
   recovered chronologically as session 2 of 15 under the frozen tag
   `prereg/spx-fill-aware-v1`; both frozen scenarios ran and 2026-12-23 remains valid
   as session 3.

Additionally, the frozen v3 evaluator contained a latent crash that would have blocked
any filled-entry post-freeze session: `_session_from_simulation` constructed
`types.SimpleNamespace` while `DayMarket.fly_path` requires `SessionChain.column`.
The repaired runner fixes that type error in a pinned compatibility shim without
editing the frozen `prospective.py` (whose original hash is preserved).

December 24, 2026 (the only eligible v3 session through December 27; 50-minute early
close) is now evaluated: `archive_complete`, `closed_priced_trade`, eligible session
1 of 60, unresolved 0. Its official SPX close is still absent from Helios
`daily_bars` (settlement evidence remains pending and is reported as a blocker for
state observations/future settlement; the intraday-exit outcome itself is resolved).

## 2. Root cause analysis

### 2.1 Verification failure (`source_sha256:config.py`, `source_sha256:metrics.py`)

- `uv run python reports/research/spx-regime-adaptation-prospective-v3/prospective.py verify`
  in the main checkout fails closed on exactly those two hashes.
- `git log 0434745..HEAD -- src/butterfly_guy/core/config.py src/butterfly_guy/core/metrics.py`
  returns only `4d0c854`. Both files at `0434745` match the frozen manifest:
  `config.py` `1b92099b…`, `metrics.py` `d0056739…`.
- Diff of `4d0c854`:
  - `config.py`: adds `schwab.chain_rate_limit_fail_fast`,
    `collector.align_offset_seconds` validation, `position_data.post_exit_gateway` /
    `post_exit_poll_interval_seconds`, and reviewed env-override handling. Existing
    defaults and `configs/config.yaml` are unchanged (`97f6bbdd…`). The study loads the
    still-frozen YAML and does not use the new fields.
  - `metrics.py`: adds two held-position gauges and a cooldown counter. No pricing,
    selection, exit, or settlement computation changes.
- **Why it failed:** `_source_hashes()` hashes the entire mutable tree under
  `src/butterfly_guy/{research,strategy,core}`, config, calendar, prior-study inputs,
  development fixture, and `prospective.py` at freeze time. `verify_frozen_integrity()`
  re-hashes those paths from `REPO = Path(__file__).resolve().parents[3]`. The systemd
  unit ran the main checkout's script, so any ordinary commit to any tracked module
  invalidated the freeze even when behavior was unaffected.
- The original freeze had been created from `.worktrees/spx-regime-v3-frozen` at
  `0434745`; that checkout still matches all manifest hashes. A prior attempted
  re-freeze (2026-12-27, cohort start moved to 2026-12-28) was found in that worktree;
  it was rejected because it would have silently replaced the original experiment and
  dropped 2026-12-24. It is preserved for audit under
  `reports/research/spx-regime-adaptation-prospective-v3-attempted-refreeze-20261228/`.

### 2.2 Latent frozen-evaluator crash

- Running the untouched frozen evaluator on 2026-12-24 reaches
  `DayMarket.fly_path` and raises `AttributeError: 'SimpleNamespace' object has no
  attribute 'column'`.
- Cause: `_session_from_simulation` built `types.SimpleNamespace(...)`; the current
  `SessionChain` dataclass accepts the same fields and provides `column`.
- Fix: `frozen_runner.py` rebinds `prospective.SimpleNamespace = SessionChain` before
  invoking the frozen CLI. `prospective.py` remains byte-identical
  (`fa56cd0c…`) to the manifest. The shim is itself pinned by SHA-256 in
  `research_health.py`.

### 2.3 Intermittent authentication / transfer / minute-export failures

- `daily-ingestion.jsonl` shows five consecutive failed ingestion runs after the freeze:
  2026-12-24T14:17Z, 2026-12-24T21:16Z, 2026-12-25T14:16Z, 2026-12-25T21:17Z, and
  2026-12-26T14:16Z. All five failed `verify`; the 14:17Z/21:17Z/14:16Z runs also
  failed rsync and minute export with:
  `sign_and_send_pubkey: signing failed for ED25519 "/home/corey/.ssh/id_ed25519"
  from agent: agent refused operation` followed by password prompts.
- Root cause: the user systemd service has no usable unlocked SSH agent; the default
  key requires the agent, and `DockerExecSource` invokes
  `ssh -F /dev/null -o BatchMode=yes billy@helios` which ignores `~/.ssh/config` and
  cannot select the dedicated key. The failure occurs in `DockerExecSource.__init__`
  (`show timezone`) before any database query; it is not a PostgreSQL/TimescaleDB fault.
- Finalized archives: December 24's archive was finalized at
  `2026-12-24T18:00:01Z` (early close) and synced during the 21:16Z run
  (`archives_verified: 4`). Later rsync failures did not delete evidence. The archive
  and manifest verify against their compressed SHA-256 and the session manifest.

### 2.4 Official settlement data

- Helios `daily_bars` read-only query on 2026-12-27 returned SPX closes through
  2026-12-23 only; `2026-12-24` is absent/pending. The minute export contains sessions
  2026-12-21 → 2026-12-24 and `daily_bars.parquet` rows through 2026-12-23.
- `official-closes.json` contains 2026-12-21/22/23 only. Missing close is preserved as
  missing; no final intraday spot or synthetic settlement was substituted. The 12-24
  session resolved on its intraday `drawdown_late_morning` exit; its state observation
  (`z`) cannot be recorded until the official close lands.

### 2.5 Other frozen studies sharing the vulnerability

- `spx-regime-adaptation-prospective-v1` and `-v2` record `source_hashes` in their
  manifests but contain no `verify`/`require_frozen_integrity` enforcement; they are
  superseded and now guarded operationally by the same immutable-checkout pattern if
  rerun.
- `spx-fill-aware-prereg-v1` is frozen by git tag `prereg/spx-fill-aware-v1`
  (`97da4bc`), config `97f6bbdd…`, and profile `225d2262…`. The documented CLI command
  did not check a tag, and current `fill_aware/evidence.py` and `timing.py` differ from
  the tag (28+/10− lines). Existing runs 12-21/12-23 used commit `bba9dc8`, whose engine
  matches the tag. The research-health check now verifies the tag/commit/config/profile
  and provides `materialize_fill_aware_bundle()` for execution from the tag tree.

### 2.6 Stale reporting

- Before this repair `status.json`/`report.md` were dated `2026-12-23T21:16:30Z`, said
  `eligible_sessions: 0` and "No post-freeze finalized archive", even though the
  12-24 archive existed since `2026-12-24T18:00:01Z` and 12-24 was in the minute
  dataset. `daily-ingestion.jsonl` recorded failures, but no health/status surface
  exposed last success, consecutive failures, or missing sessions.
- Fill-aware validation had scorecards for 12-21 and 12-23 only; 12-22 was absent with
  no explicit missing-session record, and the 12-23 scorecard still calls itself
  "session 2 of 15" (historical artifact preserved; chronological status is corrected
  in the new status document).

## 3. Research integrity assessment

- Original v3 frozen manifest (`f591142…`), protocol (`07184f9…`, freeze
  `2026-12-23T19:16:19.600145+00:00`, cohort start `2026-12-24`), preregistration
  (`aa061e8…`), config (`97f6bbd…`), calendar (`3185297…`) and `prospective.py`
  (`fa56cd0…`) are preserved unchanged. No threshold, protocol item, strategy rule,
  cohort boundary, or historical artifact was edited.
- The attempted 2026-12-28 re-freeze was not used; 12-24 was evaluated under the
  original freeze and original cohort start.
- Fill-aware v1 registered thresholds (15-session gate, metrics a–d) and both scenarios
  (`touch_only`, `mid_cross_deterministic`) are unchanged. 12-22 was delayed evaluation
  of genuinely recorded prospective evidence (not retrospective reconstruction): the
  archive was finalized on 12-22 and the live evidence came from that session's release.
- Missing evidence remains unresolved: official SPX close for 12-24 is absent and is
  reported as missing; no synthetic observation or settlement was created. The live
  release for 12-24 does not show a pilot activation, so 12-24 is not counted as an
  eligible fill-aware pilot session.

## 4. Architectural findings

- Frozen execution must not depend on the mutable working tree of production
  development. The smallest maintainable mechanism here is: git commit/tag as the
  immutable source anchor; deterministic materialization of that source tree onto fast
  local storage; pinned manifest/protocol/preregistration/shim hashes; symlinked
  canonical evidence/artifacts; atomic sync of new results back to the study directory.
- The compatibility shim keeps the frozen `prospective.py` hash intact while repairing
  only an unintended type error, and is itself pinned. Any future behavior change must
  create a new versioned study with its own freeze date.
- Failure isolation: a failed sync/export/verify/evaluation never overwrites the prior
  valid report. Health is written independently and records failure categories and
  consecutive failure counts. Results are written atomically per session and keyed by
  evidence hash (idempotent).
- Observability reuses local JSON/Prometheus-text artifacts without adding services.

## 5. Changes implemented

- `deploy/spx-prospective/research_health.py` (new): pinned frozen manifest/protocol
  checks, parallel hash verification, deterministic v3 checkout materialization from
  git commit `0434745` on local storage, fill-aware tag verification/materialization,
  missing-session and settlement-coverage checks, failure categorization, and
  `reports/research/research-health.json` plus
  `reports/research/spx-prospective-metrics.prom`.
- `deploy/spx-prospective/ingest_daily.py`: runs the frozen evaluator from the
  materialized immutable checkout via `frozen_runner.py`; verifies integrity before
  accepting evidence; uses dedicated-key SSH wrapper and `BatchMode` for rsync/export;
  preserves existing archives on transfer failure; syncs artifacts atomically and
  re-links canonical inputs; skips report regeneration on failure; writes health with
  the current run included; records failure categories and requires no new service.
- `deploy/spx-prospective/README.md`: updated operational runbook.
- `reports/research/spx-regime-adaptation-prospective-v3/frozen_runner.py`: pinned
  compatibility shim (main and frozen checkout).
- `reports/research/spx-regime-adaptation-prospective-v3/results/2026-12-24/…json`:
  recovered evaluation result; regenerated `status.json`, `report.md`, `report.html`,
  coverage ledger and journals in the canonical study directory.
- `reports/research/spx-fill-aware-prereg-v1/2026-12-22_*` result/ledger/metadata,
  `2026-12-22-scorecard.md`, `2026-12-22-evidence/*` (read-only copies from Helios),
  and `pilot-sessions.json` cohort record.
- `tests/test_spx_prospective_integrity.py`: 14 focused regression tests.
- Status documents: `docs/research/spx-regime-adaptation-prospective-status-2026-12-27-v3.md`,
  `docs/research/spx-fill-aware-status-2026-12-27.md`.

## 6. Files modified

Tracked/local infrastructure:
- `deploy/spx-prospective/ingest_daily.py`
- `deploy/spx-prospective/research_health.py` (new)
- `deploy/spx-prospective/README.md`
- `tests/test_spx_prospective_integrity.py` (new)
- `docs/research/spx-prospective-integrity-repair-2026-12-27.md` (new)
- `docs/research/spx-regime-adaptation-prospective-status-2026-12-27-v3.md` (new)
- `docs/research/spx-fill-aware-status-2026-12-27.md` (new)

Local research artifacts (intentionally untracked by repository policy):
- v3 `frozen_runner.py`, `results/2026-12-24/<hash>.json`, regenerated `status.json`,
  `report.md/html`, `coverage-ledger.csv`, journals, `daily-ingestion.jsonl`
- fill-aware `2026-12-22_*`, `2026-12-22-scorecard.md`, `2026-12-22-evidence/`,
  `pilot-sessions.json`
- `reports/research/research-health.json`, `reports/research/spx-prospective-metrics.prom`
- archived rejected attempt:
  `reports/research/spx-regime-adaptation-prospective-v3-attempted-refreeze-20261228/`

Production code (`src/`, `configs/`, `deploy/spx-live/`, units, DB) was not modified.

## 7. Historical evidence inventory

| Evidence | Date(s) | Verification |
|---|---|---|
| `data/spx-subminute` archives | 2026-12-21, 22, 23, 24 | manifest compressed SHA-256 matched for all four; 12-24 early close `13:00:00`, 2,171 ticks, 1 dropped tick, finalized `2026-12-24T18:00:01Z` |
| Minute Schwab dataset (`spx_0dte_prospective`) | sessions 12-21…12-24 | 4 sessions; `daily_bars` through 12-23; 12-24 rows missing (pending) |
| `official-closes.json` | 12-21, 22, 23 | present, sourced from minute `daily_bars`; 12-24 absent |
| v3 `state-observations.csv` | through 12-23 (187 usable prior rows) | 12-21/22/23 observations recorded; 12-24 unavailable without official close |
| v3 development fixture | 12-21 | `4f4c1e81…` confirmed_no_entry fixture preserved |
| v3 12-24 result | 12-24 | evidence hash `186c1212…`; archived complete, closed priced trade |
| Fill-aware evidence | 12-21, 12-22, 12-23 | archives/evidence present; 12-22 read-only copies hashed in `retrieval-manifest.json`; live trade 100012 net −$139.40 |
| Helios read-only checks | 2026-12-27 | releases include `2026-12-21`, `2026-12-22-...-46e5323`, `2026-12-23`, `2026-12-28`; no 12-24 pilot release; `daily_bars` stops at 12-23 |

## 8. Missing session reconciliation

- **v3 cohort:** Eligible trading sessions from 2026-12-24 through 2026-12-27 are only
  2026-12-24 (Dec 25 holiday; Dec 26–27 weekend). It is now evaluated and stored;
  missing eligible sessions = 0. Official close for 12-24 remains pending; outcome is
  resolved intraday, so no synthetic close is used. Next expected session: 2026-12-28.
- **Fill-aware v1:** Pilot sessions 2026-12-21, 2026-12-22, 2026-12-23 are all scored
  (12-22 recovered as session 2; 12-23 remains valid and is chronologically session 3).
  2026-12-22 simulation results: T `touch_only` selected/crossed via 20W 7245/7265/7285
  then 30W 7215/7245/7275, net −$159.76; M `mid_cross_deterministic` 20W
  7245/7265/7285, net −$79.76; confirmed live 40W 7200/7240/7280 net −$139.40. First
  divergence: recorder selection chain arrived 10.72 s before live chain and selected a
  different fly/width; all three exited `drawdown_morning`. 2026-12-24 has an archive
  but no recorded live-pilot activation; not an eligible pilot session. Missing pilot
  sessions = 0 through 12-27.

## 9. Frozen experiment verification results

- Main checkout `prospective.py verify` → **FAILED** on `config.py`/`metrics.py`
  (expected fail-closed indication of production drift; this is why ingestion now runs
  from the immutable checkout).
- Materialized frozen checkout at commit `0434745` with pinned manifest
  `f591142…`, protocol `07184f9…`, shim `d0831a…`: `verify` →
  `frozen protocol integrity verified`; health reports `frozen_integrity_ok: true`
  and zero mismatches.
- Frozen fill-aware tag verification: commit `97da4bc…`, config `97f6bbd…`, profile
  `225d2262…`; `frozen_integrity_ok: true`. Re-running 12-23 mid-cross in the pinned
  bundle reproduced stored net −$199.76 and exit `drawdown_late_morning`.
- 12-24 evidence: archive SHA `86c3961d…`, result evidence hash `186c1212…`,
  coverage `archive_complete`, outcome `closed_priced_trade`; placements E0/CLOSER/
  RMS20_CLOSER all CALL 7430/7460/7490 30W (60-point total span), debit 2.80, primary
  net −$249.76, delayed −$229.76, `drawdown_late_morning`; TIGHT exits earlier (index
  1217) net −$14.76; RMS10/RMS20 inactive (values 1.5507 / 1.2182 ≥ 0.85); unsettled
  state observation for 12-24 not fabricated. (Pre-existing cosmetic defects in frozen
  `prospective.py` — `candidate-journal.csv` logging `CLOSER` `requested_anchor` with
  `candidate.vix` instead of `select_vix`, and raw float formatting in `report.md` —
  are left untouched to preserve the frozen v3 hash and deferred to a future v4.)

## 10. Before-and-after research pipeline status

| Component | Before | After | Verified | Remaining issue |
|---|---|---|---|---|
| Frozen regime evaluator | Verify failed on config/metrics; ingestion failed 5 consecutive runs | Materialized immutable `0434745` checkout + pinned `frozen_runner.py`; verify passes; 12-24 evaluated | Yes (`frozen_runner.py verify`, health `frozen_integrity_ok=true`) | Direct main-tree `prospective.py verify` still fails by design (production drift); use frozen runner/health command |
| Archive ingestion | rsync auth failed intermittently; archives preserved on success | Dedicated-key SSH wrapper/BatchMode, no prune, hash verification, failure leaves prior evidence | Yes (ingest run: archives_verified=4, ok=true) | Systemd credential approval for dedicated key still an operational recommendation |
| Minute export | Failed with SSH agent refusal when systemd run lacked agent | Same wrapper applied to `DockerExecSource` subprocess; export completed | Yes (export exit 0 in repaired ingestion run) | 12-24 daily bar still absent from Helios DB |
| Official settlement evidence | 12-24 missing; no visibility | Missing close detected/reported in health; never inferred | Yes (`missing_official_closes=['2026-12-24']`) | Official SPX close for 12-24 must land in Helios `daily_bars` (or verified source) |
| Fill-aware validation | 12-21, 12-23 only; 12-22 missing | 12-22 recovered under tag as session 2; evidence and scorecard recorded | Yes (both policies resolved; 12-23 reproduction matched) | Sessions 4–15 pending; arming semantics difference documented, not changed |
| Missing session detection | No automatic detector; stale report showed 0 eligible | `research-health.json` and metrics detect missing eligible sessions, archive/recorder coverage, unresolved sessions | Yes (tests + health shows 0 missing, 3 fill-aware scored) | None for current window |
| Research reporting | Stale 12-23 status/report; no health output | v3 report regenerated with 12-24 and early-close handling; health JSON + Prometheus text | Yes (report `checked_utc` 2026-12-28T01:33:57Z; report_fresh=true) | Report still says verdict pending until 60-session checkpoint |
| Monitoring | Only ingestion log; failures silent to status | `research-health.json`, `.prom` metrics (last success, failures, coverage, settlement, freshness) | Yes (health checked 2026-12-28T01:34Z; consecutive failures 0) | Prometheus scrape/Grafana panel or alert wiring is a deployment recommendation only |

## 11. Regression test results

- `uv run pytest tests/test_spx_prospective_integrity.py -q` → **14 passed** (covers
  production-source isolation, frozen tamper fail-closed, missing/corrupt archive,
  missing official close, duplicate/out-of-order ingestion, early close, failed remote
  transfer, missing pilot session, manual exit cohort treatment, repeated evaluation,
  interrupted ingestion recovery, and registered-vs-runtime arming semantics).
- `uv run ruff check deploy/spx-prospective/ tests/test_spx_prospective_integrity.py tests/`
  → see final command log; focused files pass.
- Existing v3 study tests live in
  `reports/research/spx-regime-adaptation-prospective-v3/test_prospective.py`
  (20 tests; executed where environment permits).
- Full repository test suite / Graphify update status is recorded in the delivery note
  (Graphify binary may not be installed in this environment; `uv run ruff check .` is
  the repository lint command).

## 12. Remaining risks

1. **December 24 official close pending.** Until Helios `daily_bars` receives the
   2026-12-24 SPX close, 12-24's state observation (`z`) cannot be appended; a gap
   longer than 14 calendar days resets RMS history per the frozen protocol. The intraday
   outcome of 12-24 is unaffected.
2. **Main-tree verification remains fail-closed.** Running the old main-tree
   `prospective.py verify` still fails because `config.py`/`metrics.py` differ from the
   freeze; this is intended. Operators must use `frozen_runner.py`/health materialization.
3. **Systemd credential.** The ingestion timer needs the dedicated local SSH key
   (`~/.ssh/id_ed25519_spx_ingest`) recognized by the service environment; confirm owner
   approval/rotation; no production unit or credential was changed here.
4. **Fill-aware arming semantics.** Registered v1 uses `live_ge_breakeven`; current
   runtime requires strict `mark > entry`. This is documented and preserved; a separate
   versioned/diagnostic study is recommended if calibration of the current runtime is
   desired.
5. **Fill-aware cohort is 3/15 automated sessions.** No verdict until session 15;
   12-24 is not an eligible pilot session; subsequent sessions require live activation
   and finalized archives.
6. **Fill-aware verification does not hash every historical observation** — it verifies
   the frozen tag/config/profile; evidence is checked through the archive manifests
   and result evidence hashes.

## 13. Operational runbook

This report describes the December 27 recovery. Use the
[current runbook](../../deploy/spx-prospective/README.md) for subsequent checks,
including first-publication recovery and host prerequisites. Ingestion can contact
Helios and publish evidence. Run reproductions in scratch space using the versioned
wrapper. Preserve the registered protocol, prior scores and unresolved evidence.

## 14. Deployment recommendations (owner approval required; not executed)

1. Record/approve the dedicated read-only SSH key for the timer environment (or add
   `IdentityFile`/`IdentitiesOnly` via an approved mechanism) so rsync and minute export
   never depend on an interactive agent. No production unit was changed here.
2. Schedule a read-only collection of the 2026-12-24 SPX official close into
   `daily_bars`/the study evidence path, then rerun ingestion; monitor
   `missing_official_closes` and `settlement_evidence_ok` in Prometheus/Grafana.
3. Add a Prometheus textfile-scrape or existing research metrics consumer for
   `reports/research/spx-prospective-metrics.prom` and alert on
   `frozen_integrity_ok == 0`, `consecutive_ingestion_failures > 0`,
   `missing_eligible_sessions_total > 0`, `report_fresh == 0`, or
   `official_close_available == 0` beyond one trading day.
4. Decide whether to create a new prospective protocol version (v4 / fill-aware v2)
   for the runtime arming change (`strict_gt_entry`); do not modify registered v1/v3.

## 15. Local verification

From the repository root, verify the frozen tag in scratch space and exercise
the local regression tests. See the runbook for the private inputs needed for
the v3 checks and for isolated simulation commands.

```bash
scratch=$(mktemp -d) || exit 1
uv run python deploy/spx-prospective/run_fill_aware.py --verify-only --bundle-dir "$scratch/bundle"
uv run pytest tests/test_spx_prospective_integrity.py tests/test_spx_prospective_remediation.py -q
uv run ruff check deploy/spx-prospective/ tests/test_spx_prospective_integrity.py tests/test_spx_prospective_remediation.py
```

## 16. Independent-review remediation addendum (2026-12-27)

An independent audit (`reports/research/spx-integrity-independent-review/`) identified
22 findings (`F-01`–`F-22`) in the initial repair draft, including 1 P0 (`F-01` unsafe
recursive deletion) and 6 P1s (`F-02`–`F-07`). All in-scope defects were remediated
locally without altering immutable study artifacts, strategy parameters, thresholds, or
systemd units:

- **Safe, atomic materialization & tamper fail-closed (`F-01`, `F-02`, `F-11`, `F-19`):**
  Removed unconditional `shutil.rmtree(dest)`. `materialize_regime_checkout()` and
  `materialize_fill_aware_bundle()` now validate path safety and all canonical hashes
  first, refuse unrelated/unsafe/symlink/partial/tampered paths without deletion,
  stage into a fresh owned sibling directory, verify before atomic activation, serialize
  with `fcntl.flock`, validate `git cat-file --batch` headers and exit codes, and reuse
  verified `FROZEN_SOURCE.json` checkouts. Tampered checkouts fail closed without
  rebuilding over evidence.
- **Versioned runners, import/env pinning, and clean-checkout inputs (`F-03`, `F-07`, `F-09`, `F-10`, `F-12`, `F-20`):**
  Executable runners are now versioned under `deploy/spx-prospective/frozen_runner.py`
  (pinned SHA-256 `8b6b1ce324d378e98062b0a6d566c6e73b4f8f5994c3fadbcf925788722af4a2`)
  and `deploy/spx-prospective/run_fill_aware.py`. `frozen_runner.py` strips ambient
  config env overrides, refuses `.env` in the frozen checkout, enforces `butterfly_guy`
  and `prospective` import origins over editable installs and conflicting `PYTHONPATH`,
  verifies effective `CFG` against frozen `config.yaml`, verifies the mechanical
  `SessionChain` shim, runs `ingest-minute` strictly in the frozen subprocess, and logs
  unchanged-numeric `source_sha256` provenance notes separately without creating false
  state revisions. `run_fill_aware.py` executes strictly from a verified
  `prereg/spx-fill-aware-v1` bundle and writes `provenance.json`.
- **Staged generation publication & rollback (`F-06`, `F-08`, `F-13`, `F-14`):**
  Frozen checkouts no longer link mutable canonical study files or `results/`. Runs
  execute inside a private non-symlink `--work-dir` honoring `--end-date`, defer
  publication until both `run` and `report` succeed, and publish all journals, reports,
  and `results/` via a single atomic `current` symlink switch backed by `.generations/`
  and hash-verified `rollback_generation()`. Atomic writers use unique temp files with
  `os.fsync`, and `ingest_daily.main()` serializes writers with `fcntl.flock`.
- **Independent 6-dimension session accounting & freshness (`F-04`, `F-05`, `F-15`, `F-16`, `F-22`):**
  `build_regime_health()` accounts for `expected`, `received`, `verified`, `evaluated`,
  `unresolved`, and `overdue` sessions independently using `ZoneInfo("America/New_York")`
  (handling holidays, 13:00 ET half days, EDT/EST, missing closes, late closes pending
  re-evaluation, and corrupt result JSONs). `report_fresh` and `pipeline_healthy` reject
  stale reports AND reject fresh timestamps whenever expected sessions are missing,
  overdue, or corrupt. `categorize_errors()` classifies materialization failures and
  emits all matching categories. `SPX_INGEST_SSH_KEY` overrides the dedicated key path
  and emits an explicit warning when missing.
- **Deployment / owner follow-up (not executed locally):**
  Verify user systemd units and linger on the target host, approve/provision the
  dedicated SSH key, wire Prometheus scraping/alerting for `spx-prospective-metrics.prom`,
  and clean up the pre-existing broken `/tmp/spx-regime-v3-frozen` and leftover
  `.worktrees/spx-regime-v3-frozen/.../.cash-journal.csv.tmp-214449` before activating
  unattended runs.
