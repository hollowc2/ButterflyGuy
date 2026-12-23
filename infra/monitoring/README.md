# Monitoring config (reviewable copies)

Files here mirror what runs under `/opt/monitoring/` on Helios. Editing them changes
nothing until they are installed and Prometheus is reloaded.

- `prometheus-alerts/butterflyguy-spx-live.yml`: SPX live alerts, all labelled
  `instance_role="live"` so Alertmanager pages the shared errors Discord channel every 15 min.
  Includes the session dead-man rules fed by textfile metrics from `deploy/spx-live/` and
  `tools/spx_live_checkin.py`.
- `prometheus-alerts/butterflyguy-spx-live.test.yaml`: `promtool test rules` cases for them.

## Install on Helios (each step with approval)

1. Textfile collector: `mkdir -p /opt/butterflyguy/state/metrics` (as billy), then add
   `--collector.textfile.directory=/host/opt/butterflyguy/state/metrics` to the
   `node-exporter-helios` command in `/opt/monitoring/docker-compose.yml` (the host root is
   already mounted at `/host`). Recreate only that service, without pulling:
   `docker compose -f /opt/monitoring/docker-compose.yml up -d --no-deps --pull never node-exporter-helios`.
   Check the local `prom/node-exporter:latest` image first.
2. Rules: copy both files into `/opt/monitoring/prometheus-alerts/`, back up the old rules
   file, then validate inside the container:
   `docker exec butterfly_prometheus promtool test rules /etc/prometheus/alerts/butterflyguy-spx-live.test.yaml`
   and `promtool check rules`. Reload Prometheus (`curl -X POST 127.0.0.1:9090/-/reload` if
   the lifecycle API is enabled, otherwise restart the Prometheus container).
3. Confirm: `curl -s 127.0.0.1:9090/api/v1/rules | grep SPXLive` and, after the first
   check-in run, `butterfly_spx_live_checkin_last_run_timestamp_seconds` in Prometheus.
4. Today dashboard: copy `infra/grafana/dashboards/butterfly_today.json` into the
   provisioned dashboards directory under `/opt/monitoring/grafana/dashboards/`. The file
   provider picks it up within 30 s, at `/d/butterfly-today` on the tailnet Grafana.
   Its session tiles stay on "check-in not reporting" / "no session armed yet" until steps
   1–3 are live.

The test file ends in `.test.yaml` on purpose: Prometheus loads `/etc/prometheus/alerts/*.yml`,
and a test file matching that glob would break the reload.

## Critical Telegram delivery

The shared Alertmanager on Helios also routes `project="butterflyguy"`,
`severity="critical"` to `butterflyguy-critical-telegram` using ButterflyGuyBot.
Discord remains the primary pager. The Telegram route is first in the root route's
children, with `continue: true`. Live ButterflyGuy alerts then match the shared
`infra-discord` receiver with `continue: false`, avoiding duplicate Discord deliveries
while retaining the 15-minute repeat interval. Other alerts retain their existing routing.

The Alertmanager config lives at `/opt/monitoring/alertmanager/alertmanager.yml`.
The Telegram receiver uses private file references under its existing secrets mount:

```yaml
name: butterflyguy-critical-telegram
telegram_configs:
  - bot_token_file: /etc/alertmanager/secrets/butterflyguy-telegram-token
    chat_id_file: /etc/alertmanager/secrets/butterflyguy-telegram-chat-id
    send_resolved: true
    parse_mode: ""
```

The corresponding route groups by project, alert name, severity, instance role,
underlying, job and session date, with a 10-second group wait, 1-minute group
interval and 15-minute repeat interval. The two credential files are mode 0600,
owned by the Alertmanager runtime user, and use the same configured bot and chat as
ButterflyGuy's host `.env`. Keep their contents out of Git and tool output.

After owner-approved routing changes, validate the proposed config with `amtool
check-config` and `amtool config routes test` for an SPX-live critical alert, a paper
critical alert, a live warning and an unrelated project before reloading Alertmanager.
Verify `alertmanager_config_last_reload_successful` and delivery counters at its
`/metrics` endpoint. With owner approval, a clearly labeled, short-lived test alert
through `/api/v2/alerts` verifies both the Telegram and existing Discord recipients.
