# Concurrent SPX live pilot scripts (v2)

Run the real-money SPX pilot **beside** paper, not instead of it. Design and rollout:
`docs/operations/concurrent-paper-live-spx-design.md`.
The [original pilot overlay](../../docs/archive/spx-live/docker-compose.spx-live-test.yml)
is archived with the historical deployment records.

| Script | When | Does |
|---|---|---|
| `prepare.sh` | when staging a session | Renders the 7 dated units into `prepared-units/` from the PT schedule (DST handled here), and writes `activation.sha256` over the scripts, `session.env` and units. Refuses a past date, a holiday or early close, a misnamed directory, a missing image, or units already installed. Changes nothing outside this directory. |
| `arm.sh "<approval>"` | the evening before, owner approved | Verifies the checksums, Linger and the image, logs the approval to `owner-approval.log`, installs and enables the timers, and writes `arming-result.json`. Any timer that does not schedule rolls the whole arming back. Posts **ARMED** to the live channel. |
| `disarm.sh` | to cancel a session | Disables and removes the dated units. Refuses between `ACTIVATED` and `STOPPED` (health and close-out must keep running) unless `FORCE=1`. |
| `status.sh` | any time | Read-only: checksum, each timer's state and next run, markers, containers, last health problem. Exit 1 if anything needs attention. |
| `preflight.sh` | 06:20 PT (`--early`), and again before activation | Read-only gates: checksums, date, approved-account digest, broker flat, margin equity above the floor, live DB check, then (full run only) a full-day calendar and the prior session's SPX/VIX closes. A failed full run blocks activation and writes `REFUSED`. |
| `activate.sh` | 06:35 PT, or by hand with Corey present | Runs the startup gates, tops up `daily_bars`, starts `butterfly_spx_live_app`, and verifies it and paper's fingerprint. Verification requires `/ready`, which answers only after startup reconciliation, not just `/health`. Requires an image with `spx_live_db halt-entries`. On failed verification it tries to halt and drain new entries. It stops live only after a successful drain and flatness checks. Otherwise it keeps the bot running to manage any position. |
| `closeout.sh` | 13:45 PT | Refuses unless the running live container is this session's bot (role, DB, mode, live-test date); exports evidence and the paired paper/live report; halts and drains new entries, then stops live only when the broker and live DB are flat. Stops exactly the container it verified (by id). Exit 0 stopped or read as not flat yet, 1 failed (Docker, halt, identity, a flatness read, stop, artifacts), 3 an admitted entry did not drain |
| `health.sh` | every 2 min | Watches from `ACTIVATED` through a confirmed `STOPPED`. Alerts if verification has no outcome after `WAIT_SECONDS` plus one minute. Also alerts on a stopped or halted bot, failed metrics or token checks, or a changed paper container. Alerts for a potentially unmanaged fly or an unresolved `ENTRY_HALT_FAILED` repeat every 15 min (`ALERT_REPEAT_MIN`). |
| `stop-live.sh` | manual rollback | Confirms the running live container is this session's bot, halts and drains its new entries, then stops that container (by id) once flat; otherwise refuses and alerts. A different container found running under the live name afterwards fails the stop and keeps health watching. `FORCE=1` skips every check and stops the compose service anyway (never an id from the environment), which leaves any open position **unmanaged** |
| `capture.sh` | 12:55 and 13:10 PT | Mid-session evidence, container log and paired report into a new `capture-<UTC>/`. |
| `after-close.sh` | 5 min after close-out | Read-only audit: deliberate stop, broker and live DB flat, paper unchanged, the live trade closed with reconciled risk accounting and a delivered exit notice. Then posts the order-pricing report. |

None of them creates, recreates, restarts or stops `butterfly_spx_app`.
`tests/test_spx_live_scripts.py` enforces this for every path;
`tests/test_spx_live_lifecycle.py` covers prepare, arm, disarm and status.

Each script also writes Prometheus textfile metrics to `$TEXTFILE_DIR` (default
`/opt/butterflyguy/state/metrics`, read by the node exporter): lifecycle markers, the
session window, armed timers and the health heartbeat. They feed the Today dashboard and
the dead-man alerts in `infra/monitoring/`. Writes are atomic and best effort; a missing
directory turns them off and never fails a script.

Direct safety notices use `notify_critical` for a secondary ButterflyGuyBot Telegram
copy in addition to the live Discord webhook. This covers refused activation,
failed verification, unsafe or unsuccessful stops, unresolved entry halts, overdue
verification and potential unmanaged positions. The independent check-in also
copies `NOT ARMED` to Telegram. Delivery status and retries continue to follow the
Discord result; Telegram failures are logged separately. Prometheus and
application critical alerts use the separate Alertmanager route documented in
[`infra/monitoring/README.md`](../../infra/monitoring/README.md).

Every evidence capture uses a fresh container temporary directory, preserving earlier
captures. Close-out still attempts its guarded stop if an export, log capture or paired
report fails. It returns nonzero for those failures, a failed stop, or an unaccepted
notification, even when the live container stopped safely. Check both the service result
and the `STOPPED` marker; a successful stop alone does not establish complete evidence.

## Per session

1. Copy `deploy/spx-live/` from the current reviewed checkout on Helios to a fresh
   `/opt/butterflyguy-releases/spx-live-<YYYYMMDD>-<sha7>/` directory. The lifecycle
   scripts are selected independently of the approved live image. For example, an
   existing reviewed image may be reused with the current lifecycle scripts.
   Legacy dated session bundles may predate lifecycle metrics and dead-man monitoring;
   use the repository's current `prepare.sh` and `arm.sh` to generate and install units.
2. Fill in `session.env` from `session.env.example`. `REHEARSAL=1` is the Phase 3 paper-mode
   run on `butterfly_guy_spx_live_rehearsal`.
   `OBSERVE=1` runs the real live bot with every entry blocked
   (`infra/docker-compose.spx-live-observe.yml` pins its live-test date to 2000-01-01), so it
   sends no orders: startup reconcile, broker checks, collector and health only. Activation
   verifies the blocked date and stops a container that could still enter.
   `EXIT_PRICING` and `ENTRY_PRICING` pick the live order pricing. Live sessions
   default to the mid walk on both sides (owner, 2026-12-05,
   `docs/research/entry-mid-walk-plan.md`). That adds
   `infra/docker-compose.spx-live-mid-walk.yml` and
   `infra/docker-compose.spx-live-entry-mid-walk.yml`, and verification requires
   `EXECUTION__EXIT_PRICING=mid_walk` and `EXECUTION__ENTRY_PRICING=mid_walk`.
   `EXIT_PRICING=bid_ladder` or `ENTRY_PRICING=ask` reverts that side, and verification
   then requires the variable unset. A rehearsal runs the image defaults only. Any other
   value aborts activation. After each session, run
   `docker exec -i butterfly_spx_app python - < $REL/tools/spx_live_pricing_report.py`.
   It prints each entry's saving against the ask, each exit's time to fill, and the stop
   rule verdicts. A REVERT verdict means setting the reverting value in the next
   session.env.
3. `./prepare.sh` renders the units and prints the schedule in PT and UTC. The schedule
   defaults (`PREFLIGHT_PT`, `ACTIVATE_PT`, `PRECLOSE_CAPTURE_PT`, `POSTCLOSE_CAPTURE_PT`,
   `CLOSEOUT_PT`, `AFTER_CLOSE_DELAY_MIN`, `HEALTH_EVERY_MIN`) can be overridden in
   `session.env`; re-run `prepare.sh` after any edit.
   On the session day, `DRY_RUN=1 ./activate.sh` runs every activation gate and prints the
   commands it would run, compose ones in full.
4. With the owner's approval for that session: `./arm.sh "<approval text>"` (preview with
   `DRY_RUN=1`). `./status.sh` should then print `Status: OK`. Immediately run the
   independent check-in on Helios to refresh the Today dashboard without posting a
   duplicate notification. The dry run still writes the check-in metric.

   ```sh
   cd /opt/butterflyguy
   .venv/bin/python tools/spx_live_checkin.py --dry-run
   ```

   For an evening arming, the check-in must report ARMED for the approved session
   date and the expected timer count. If arming on the morning of the session,
   the check-in checks today's date automatically. Verify these Prometheus series
   for that session date using the Today dashboard's data source:

   - `butterfly_spx_live_checkin_session_state` is `1`.
   - `butterfly_spx_live_session_timers_armed` equals the expected timer count.
   - `butterfly_spx_live_session_window_start_seconds` and
     `butterfly_spx_live_session_window_end_seconds` match the prepared schedule.
   - `butterfly_spx_live_marker` includes the lifecycle markers, initially zero
     before activation.

   Refresh the Today dashboard and confirm the next session reads ARMED. Lifecycle
   markers and health heartbeats update as the session runs. If a timer is enabled
   but the corresponding metrics are absent, verify the installed units against
   the current lifecycle bundle and restore the documented arming workflow before
   relying on dashboard monitoring. The scheduled check-in also posts ARMED or
   NOT ARMED for the next trading day.
   The live container has `restart: "on-failure:3"`: a crash restarts it (reconcile, then
   re-adopt any open fly), a `docker stop` never does, and after three failed starts it stays
   down. The health timer reports each restart and a container that stays down, so a session
   run by hand still needs it armed.
5. To cancel: `./disarm.sh`. After the session the dated timers simply never fire again;
   disarm removes their files.

## Prerequisites on Helios (one-time, each needs approval)

- The release image is built and `REL` is its `git archive` snapshot.
- `DISCORD_WEBHOOK_URL_SPX_LIVE` is in `/opt/butterflyguy/.env`. The live container and
  `notify.py` refuse to post without it.
- `data/chains-live` (or `data/chains-live-rehearsal`) exists and is owned by uid 1001.
- The DB exists:
  `docker compose ... --profile tools run --rm -T spx_live_db_tool python -m butterfly_guy.scripts.spx_live_db bootstrap --db butterfly_guy_spx_live --copy-live-trade 415`.
- Prometheus job `butterfly_spx_live` (design §8).
