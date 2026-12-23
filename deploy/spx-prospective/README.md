# SPX prospective daily ingestion

Frozen study: `reports/research/spx-regime-adaptation-prospective-v3/`.

The daily job keeps three evidence sources current and then runs the frozen evaluator:

1. **Five-second quote archives:** rsync only finalized `*.jsonl.zst` and `*.manifest.json` from `helios:/opt/butterflyguy/data/spx-subminute/` into `data/spx-subminute/`. Manifest compressed hashes are verified after each sync. The Helios recorder container `butterfly_spx_subminute_recorder` remains the only recorder; this job does not modify it.
2. **Two-sided minute Schwab chains:** read-only research export from Helios TimescaleDB into `data/research-prospective-minute/spx_0dte_prospective/`. This is the canonical input for causal RMS observations.
3. **Official SPX closes:** written from the exported `daily_bars.parquet` into the frozen study's `official-closes.json`. Close evidence lands after the session and is picked up by the next-morning run; revised evidence produces an attributable evaluator revision.

After ingestion it verifies the frozen v3 hashes, runs `prospective.py run --all-new --minute-dataset ...`, and regenerates status/report artifacts.

## Manual run

```bash
cd /mnt/Repos/Trading/Butterflyguy
uv run python deploy/spx-prospective/ingest_daily.py
```

Backfill/test through an explicit session date:

```bash
uv run python deploy/spx-prospective/ingest_daily.py --end-date 2026-12-22
```

Inspect the latest run:

```bash
tail -n 5 reports/research/spx-regime-adaptation-prospective-v3/daily-ingestion.jsonl
cat reports/research/spx-regime-adaptation-prospective-v3/status.json
```

## Schedule

User systemd units are installed under `~/.config/systemd/user/`:

- `spx-prospective-ingest.timer` runs weekdays at 21:15 UTC after the close and Tue-Sat at 14:15 UTC for delayed official closes.
- `loginctl show-user "$USER" -p Linger` is enabled, so timers persist across logout.

The job is idempotent; rerunning unchanged evidence leaves existing session revisions intact. The frozen stopping rule halts further session processing once the checkpoint or stop is reached.
