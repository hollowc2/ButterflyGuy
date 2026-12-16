# Concurrent SPX live pilot scripts (v2)

Run the real-money SPX pilot **beside** paper, not instead of it. Design and rollout:
`docs/operations/concurrent-paper-live-spx-design.md`.
The [original pilot overlay](../../docs/archive/spx-live/docker-compose.spx-live-test.yml)
is archived with the historical deployment records.

| Script | When | Does |
|---|---|---|
| `activate.sh` | 06:35 PT, or by hand with Corey present | Runs the startup gates, tops up `daily_bars`, starts `butterfly_spx_live_app`, and verifies it and paper's fingerprint. Verification requires `/ready`, which answers only after startup reconciliation, not just `/health`. Requires an image with `spx_live_db halt-entries`. On failed verification it tries to halt and drain new entries. It stops live only after a successful drain and flatness checks. Otherwise it keeps the bot running to manage any position. |
| `closeout.sh` | 13:45 PT | Refuses unless the running live container is this session's bot (role, DB, mode, live-test date); exports evidence and the paired paper/live report; halts and drains new entries, then stops live only when the broker and live DB are flat. Stops exactly the container it verified (by id). Exit 0 stopped or read as not flat yet, 1 failed (Docker, halt, identity, a flatness read, stop, artifacts), 3 an admitted entry did not drain |
| `health.sh` | every 5 min | Watches from `ACTIVATED` through a confirmed `STOPPED`. Alerts if verification has no outcome after `WAIT_SECONDS` plus one minute. Also alerts on a stopped or halted bot, failed metrics or token checks, or a changed paper container. Alerts for a potentially unmanaged fly or an unresolved `ENTRY_HALT_FAILED` repeat every 15 min (`ALERT_REPEAT_MIN`). |
| `stop-live.sh` | manual rollback | Confirms the running live container is this session's bot, halts and drains its new entries, then stops that container (by id) once flat; otherwise refuses and alerts. A different container found running under the live name afterwards fails the stop and keeps health watching. `FORCE=1` skips every check and stops the compose service anyway (never an id from the environment), which leaves any open position **unmanaged** |

None of them creates, recreates, restarts or stops `butterfly_spx_app`.
`tests/test_spx_live_scripts.py` enforces this for every path.

Every evidence capture uses a fresh container temporary directory, preserving earlier
captures. Close-out still attempts its guarded stop if an export, log capture or paired
report fails. It returns nonzero for those failures, a failed stop, or an unaccepted
notification, even when the live container stopped safely. Check both the service result
and the `STOPPED` marker; a successful stop alone does not establish complete evidence.

## Per session

1. Copy this directory to `/opt/butterflyguy-releases/spx-live-<DATE>-<sha7>/`.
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
3. Preview without changing anything: `DRY_RUN=1 ./activate.sh`. All reads and gates run;
   commands that would change anything are printed, compose ones in full.
4. Schedule timers only with the owner's approval for that session. The live container has
   `restart: "on-failure:3"`: a crash restarts it (reconcile, then re-adopt any open fly), a
   `docker stop` never does, and after three failed starts it stays down. A session needs the
   health check even when it is run by hand: it reports each restart and a container that
   stays down.
   It is silent outside the session, so a wide window is safe across PST and PDT:

   ```sh
   systemd-run --user --unit "spx-live-health-$DATE" \
     --on-calendar '*-*-* 13..21:00/5:00 UTC' "$PWD/health.sh"
   ```

   Stop it after the session with `systemctl --user stop "spx-live-health-$DATE.timer"`.
5. Set `CLOSEOUT_PT` in `session.env` to the close-out timer's time; the activation message
   quotes it.

## Prerequisites on Helios (one-time, each needs approval)

- The release image is built and `REL` is its `git archive` snapshot.
- `DISCORD_WEBHOOK_URL_SPX_LIVE` is in `/opt/butterflyguy/.env`. The live container and
  `notify.py` refuse to post without it.
- `data/chains-live` (or `data/chains-live-rehearsal`) exists and is owned by uid 1001.
- The DB exists:
  `docker compose ... --profile tools run --rm -T spx_live_db_tool python -m butterfly_guy.scripts.spx_live_db bootstrap --db butterfly_guy_spx_live --copy-live-trade 415`.
- Prometheus job `butterfly_spx_live` (design §8).
