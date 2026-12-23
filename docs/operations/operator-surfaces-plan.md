# Operator surfaces plan (2026-12-20)

Branch `feature/operator-surfaces`. Goal: make the SPX live pilot's *control* and *alerting*
surfaces as reliable as its trading code, and give the owner a phone-sized "Today" view.
Grafana (look), Thinkorswim (manual action) and the public site (story) stay as they are.

Owner decisions (2026-12-20):

- **Pager:** the SPX-live Discord channel is the single "needs you now" channel (phone push on).
  Telegram stops carrying alerts; any message that today reaches *only* Telegram gets a
  Discord copy.
- **Today view:** a Grafana dashboard behind the existing tailnet SSO. No control buttons in
  this branch.
- **Check-in:** posts every trading-day evening: ARMED, NOT ARMED, or "no live session".

Nothing in this branch changes Helios. Deployment steps are listed at the end and each needs
owner approval.

## Why

- The per-session `arm.sh`, `preflight.sh`, `capture.sh`, `after-close.sh` and the 7 dated
  systemd units exist only in Helios release directories, hand-edited each session (dates,
  paths and UTC times typed in). They are unreviewed and untested.
- 2026-12-15: a session was prepared and preflighted, but its units were never installed.
  Nothing said so; the owner found out at 09:43 PT.
- 2026-11-20 → 12-15: every bot Telegram send failed silently. Telegram was not really
  anyone's pager.
- Grafana cannot tell whether a session is armed, and nothing alerts when the session's own
  health check stops running.

## Phase 1: session lifecycle in the repo

`deploy/spx-live/` gains:

| Script | Does | Changes the system? |
|---|---|---|
| `preflight.sh` | The Helios preflight, generic (no hard-coded paths). `--early` skips the prior-close check. | No |
| `capture.sh` | Mid-session evidence capture. | Writes evidence only |
| `after-close.sh` | Post-close audit and pricing report. | No |
| `prepare.sh` | Renders the 7 dated units into `prepared-units/` with UTC times computed from the PT schedule (DST-aware), and writes `activation.sha256`. | No |
| `arm.sh "<approval>"` | Verifies checksums, refuses if any unit is already installed, logs the approval, installs and enables the timers, writes `arming-result.json`, checks Linger. | Yes (approval) |
| `disarm.sh` | Disables and removes this session's units. Refuses mid-session unless `FORCE=1`. | Yes |
| `status.sh` | One-screen, read-only session status: timers, next fire times, markers, containers. | No |

## Phase 2: evening check-in and dead-man metrics

- `checkin.py`, run nightly at 18:00 PT by a persistent user timer
  (`infra/systemd/spx-live-checkin.{service,timer}`). For the next trading day it posts to
  the SPX-live channel:
  - **ARMED ✅** with image, pricing, observe mode, fire times and token expiry;
  - **NOT ARMED 🚨** when a session directory exists but a timer is missing, disabled or
    mis-scheduled, the checksum fails, the image is absent, or Linger is off;
  - **No live session** when no directory exists.
  It stays silent on nights before a non-trading day but still records that it ran.
- Session scripts write Prometheus textfile metrics (node exporter textfile collector):
  session window, armed timers, lifecycle markers, health heartbeat and result, check-in heartbeat.
  Writes are atomic and best-effort; a metrics failure never fails a safety script.
- Alert rules (`infra/monitoring/prometheus-alerts/butterflyguy-spx-live.yml`, mirroring
  Helios), labelled `instance_role=live` so the existing Alertmanager route sends them to the
  SPX-live channel with a 15-min repeat:
  - health heartbeat stale inside the session window (dead-man);
  - check-in did not run in 25 h;
  - check-in reports NOT ARMED.

## Phase 3: Telegram off the critical path

Messages that today reach only Telegram (collector data alerts, recovery notices,
consecutive-loss warning) also go to the bot's Discord channel. Telegram delivery failures
are logged everywhere. Telegram keeps working as a secondary copy.

## Phase 4: Grafana "Today" dashboard

`infra/grafana/dashboards/today.json`, single column for a phone: live session state (next or
current, armed, activated, verified, stopped), live position and P&L today, paper P&L today,
bot health, health-check heartbeat, token time left, and firing Butterfly Guy alerts.

## Helios deployment (later, each with approval)

1. Create the textfile directory and add `--collector.textfile.directory` to
   `node-exporter-helios` in `/opt/monitoring/docker-compose.yml`. Recreating it uses the
   local `prom/node-exporter:latest` image; check the tag first and do not pull.
2. Install the alert rules and reload Prometheus.
3. Install and enable the check-in timer from the Helios checkout.
4. Copy the Today dashboard into Grafana's provisioned dashboards.
5. From the next prepared session on, use `prepare.sh` / `arm.sh` from the release snapshot
   instead of hand-edited copies.
6. Ship the Phase 3 bot change with the next reviewed release image (not mid-session).

## Status (2026-12-23)

All four phases are complete and rolled out on Helios:

- The check-in user timer is enabled and ran successfully on 2026-12-23 at 13:45 UTC.
- Session lifecycle and check-in metrics are written to `/opt/butterflyguy/state/metrics`
  and collected by `helios_node_exporter`.
- The `butterflyguy-spx-live` alert rules are loaded in Prometheus.
- The Today dashboard is provisioned in Grafana as `butterfly_today.json`.
- The Phase 3 Discord-copy and critical-notice changes are in the reviewed release image
  deployed on Helios.

Confirmed 2026-12-23: the ARMED check-in and live trade notifications render in the
SPX-live Discord channel.
