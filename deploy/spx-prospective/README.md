# SPX prospective daily ingestion

Frozen study: `reports/research/spx-regime-adaptation-prospective-v3/`.

## Frozen execution isolation

The v3 manifest pins the freeze commit `0434745bb51128a559f2db4ffb093b447b2c1abd`,
the protocol, preregistration, config, calendar, and every `src/` hash. Ordinary
production development after the freeze (`4d0c854` and later) changed
`src/butterfly_guy/core/config.py` and `metrics.py`, so hashing the mutable working tree
from the main checkout fails closed.

Ingestion therefore materializes an immutable checkout of commit `0434745` on fast
local storage (`/tmp/spx-regime-v3-frozen` by default, configurable via
`SPX_FROZEN_CHECKOUT`) from git objects and the pinned private study files, using a
safe sibling-staging protocol:

- Validates path safety and all canonical input hashes **before** creating any staging
  directory.
- Refuses unsafe paths, symlinks, unrelated directories, and partial/corrupted checkouts
  (no unconditional recursive deletion).
- Reuses an existing verified `FROZEN_SOURCE.json` checkout on repeated runs; fails
  closed without rebuilding or overwriting if tampering or corruption is detected.
- Serializes concurrent materializers and ingestion runs via advisory `fcntl.flock`.
- Uses the Git-tracked `deploy/spx-prospective/frozen_runner.py` (pinned SHA-256
  `8b6b1ce324d378e98062b0a6d566c6e73b4f8f5994c3fadbcf925788722af4a2`), which strips
  ambient config env overrides, refuses `.env` in the frozen checkout, pins `src/`
  import origins over editable installs or conflicting `PYTHONPATH`, verifies effective
  `CFG` against frozen `configs/config.yaml`, and applies only the mechanical
  `SimpleNamespace` → `SessionChain` compatibility fix (`prospective.py` remains
  byte-identical to `fa56cd0c…`).

### Enumerated private inputs required for a fresh checkout

A clean `git clone` contains all versioned executables (`deploy/spx-prospective/`),
`configs/config.yaml`, `market_events_v1.csv`, and the preregistration Markdown files.
To run v3 ingestion or verification on a fresh checkout, supply these Git-ignored
private study inputs (all verified by SHA-256 before execution):

1. `reports/research/spx-regime-adaptation-prospective-v3/manifest.json` (`f59114218e5843cbe6a6040e3638839cf8e56838dfcb89e871c539f98e42f860`)
2. `reports/research/spx-regime-adaptation-prospective-v3/protocol.json` (`07184f9e91466cc245f18881c4ca9ff6b90ea62992c3ef788d94d359635c0242`)
3. `reports/research/spx-regime-adaptation-prospective-v3/prospective.py` (`fa56cd0c299638a6063eddee6887b8f465d33c99e8e68597f21f60ec94c27176`)
4. Prior-study inputs hashed in `manifest.json`:
   - `reports/research/spx-regime-adaptation-20261221/{diagnostic.py,recorded-daily.csv,report-data.json}`
   - `reports/research/spx-regime-adaptation-next-20261222/{audit-plan.md,plan.md,study-manifest.json}`
5. Development fixture hashed in `manifest.json`:
   - `data/spx-subminute/2026-12-21.{jsonl.zst,manifest.json}`
6. Ongoing private prospective data:
   - `data/spx-subminute/YYYY-MM-DD.{jsonl.zst,manifest.json}`
   - `data/research-prospective-minute/spx_0dte_prospective/*`
   - `reports/research/spx-regime-adaptation-prospective-v3/{official-closes.json,state-observations.csv}`

### Fill-aware v1 frozen runner

The frozen fill-aware v1 study is pinned by tag `prereg/spx-fill-aware-v1`
(commit `97da4bc656f4b8848ca8cea34d045c227e6fe65d`), config `97f6bbdd…`, and profile
`225d2262…`. Because `main` working-tree `fill_aware/evidence.py` and `timing.py` have
diverged from the tag, run fill-aware sessions strictly via the versioned wrapper:

```bash
scratch=$(mktemp -d) || exit 1
uv run python deploy/spx-prospective/run_fill_aware.py \
  --bundle-dir "$scratch/bundle" \
  --date 2026-12-22 \
  --fill-policy touch_only \
  --subminute-dir data/spx-subminute \
  --out "$scratch/runs"
```

Use a fresh scratch directory for each reproduction. Existing run IDs and symlinks
are refused. A simulation publishes its directory only after writing all artifacts
and provenance in private staging. Use a fresh bundle if an older one has bytecode
caches or extra source files. The wrapper checks the full tagged source tree,
configuration and profile, enforces frozen
import origins, and writes an atomic `provenance.json` sidecar alongside
`run_metadata.json` with `git_commit`, `git_tag`, `config_sha256`, `profile_sha256`,
and `engine_sha256`.

## Daily job & atomic generation publication

`ingest_daily.py` serializes runs with `.ingest.lock` (`--no-wait-lock` fails fast on
contention). The writer holds the lock through health publication and logging.
Archive, export, observation or close extraction errors prevent publication and
leave the prior generation in place. An absent close remains unresolved and an
overdue close makes the pipeline unhealthy. The job runs these steps.

1. **Five-second quote archives:** rsync finalized `*.jsonl.zst` and
   `*.manifest.json` from `helios:/opt/butterflyguy/data/spx-subminute/` into
   `data/spx-subminute/` with `--delay-updates` and no pruning. SSH uses
   `SPX_INGEST_SSH_KEY` (default `~/.ssh/id_ed25519_spx_ingest`) when present, emitting
   an explicit warning if absent during remote operations. A failed transfer leaves
   existing archived evidence untouched. Manifest compressed hashes are verified after
   every sync.
2. **Two-sided minute Schwab chains & causal state observations:** read-only export from
   Helios TimescaleDB into `data/research-prospective-minute/spx_0dte_prospective/`,
   followed by `frozen_runner.py ingest-minute` inside a private non-symlink staging
   directory (never importing mutable `STUDY/prospective.py`). Unchanged numeric rows
   with a new `source_sha256` do not create false state revisions and are logged as
   provenance notes in `daily-ingestion.jsonl`.
3. **Official SPX closes:** written atomically into the staging directory's
   `official-closes.json`. Missing closes remain missing (never inferred).
4. **Frozen evaluator/report & atomic publication:** runs `run --all-new` (honoring
   `--end-date`) and `report` strictly inside the private non-symlink staging
   directory (frozen checkout has zero mutable symlinks into canonical study). Only
   after **both** `run` and `report` succeed and all output files/JSONs verify does
   `publish_generation()` record `GENERATION.json` under `.generations/<gen_id>/` and
   flip `current` in a single atomic `os.replace`. Real consumer paths (`status.json`,
   `report.md`, `report.html`, journals, `results/`, `fixtures/`) point through
   `current/<name>` and switch together; `rollback_generation()` verifies prior hashes
   and switches `current` back atomically.
   On first publication, keep the original directories under `.legacy-*`.
   If migration stops between directory moves and link creation, a reader may
   temporarily see a missing path. A retry seeds from the verified generation
   and finishes the links before publishing. Changed legacy data, unexpected
   links or a generation hash mismatch stop publication for review. Readers
   that need a consistent multi-file view should resolve `current` once per read.
5. **Health and metrics:** writes `reports/research/research-health.json` and
   `reports/research/spx-prospective-metrics.prom` using `ZoneInfo("America/New_York")`
   with independent accounting for `expected`, `received`, `verified`, `evaluated`,
   `unresolved`, and `overdue` sessions, holiday/half-day awareness, missing/late
   official closes, corrupt result JSON detection, multi-category failure
   classification, `report_fresh`, and `pipeline_healthy` (a fresh generation timestamp
   alone never marks missing or overdue sessions healthy).

## Manual run

These ingestion commands contact Helios and publish canonical study outputs.
Reserve them for approved operations after verifying the host prerequisites below.

```bash
cd /mnt/Repos/Trading/Butterflyguy
uv run python deploy/spx-prospective/ingest_daily.py
```

An explicit end date limits the backfill. This still publishes results.

```bash
uv run python deploy/spx-prospective/ingest_daily.py --end-date 2026-12-22
```

For a local integrity check, use a disposable checkout and omit `--write` to keep the existing health files intact.

```bash
scratch=$(mktemp -d) || exit 1
uv run python deploy/spx-prospective/research_health.py \
  --materialize-to "$scratch/v3"
```

Inspect the latest run and health:

```bash
tail -n 5 reports/research/spx-regime-adaptation-prospective-v3/daily-ingestion.jsonl
cat reports/research/spx-regime-adaptation-prospective-v3/status.json
cat reports/research/research-health.json
cat reports/research/spx-prospective-metrics.prom
```

## Host checks before unattended operation

The intended user timer schedule is 21:15 UTC on weekdays after the close and
14:15 UTC Tuesday through Saturday for delayed official closes. Verify the
installed `spx-prospective-ingest.timer` and service definitions on the target,
including persistence across logout with `loginctl show-user "$USER" -p Linger`.

Preserve any damaged frozen checkout for inspection. Confirm a verified checkout,
dedicated SSH access under the timer identity, metric collection and alerts before
enabling unattended ingestion. Local tests do not establish these host conditions.
