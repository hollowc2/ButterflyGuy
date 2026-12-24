# Runtime and Operations Reference

Detailed configuration, alerting, scheduling, live-pilot, and gateway notes moved out of the top-level README. See the [README](../README.md) for the overview.

## Configuration

| File | Role |
|---|---|
| `configs/config.yaml` | SPX (default) |
| `configs/config_ndx.yaml` | NDX (experimental) |
| `configs/config_xsp.yaml` | XSP (experimental) |

Credentials live in `.env` and `tokens.json`. Never commit them.

Docker Compose also needs `SCHWAB_GATEWAY_TOKEN_DIR`, normally set in `infra/.env`. Point it to a dedicated host directory that contains `tokens.json`. Don't point it at the repository root or at the token file itself.

```dotenv
SCHWAB_GATEWAY_TOKEN_DIR=/absolute/path/to/schwab-token-directory
```

The trading/gateway uid must be able to write to this directory, because token refresh uses a sibling lock file and an atomic replace. Compose refuses to start while the variable is unset.

### Order pricing and debit caps

The `execution` settings choose how limit prices are set. Values in Compose overrides
take precedence over YAML.

| Setting | Values | Default | Notes |
|---|---|---|---|
| `execution.entry_pricing` | `ask`, `mid_walk` | `ask` | `mid_walk` locks the step-0 fly and walks from mid toward the ask |
| `execution.exit_pricing` | `bid_ladder`, `mid_capped_ladder`, `mid_walk` | `bid_ladder` | |
| `execution.paper_max_entry_debit` | points, or unset | unset | Paper only. The SPX paper service sets it through `EXECUTION__PAPER_MAX_ENTRY_DEBIT` in Compose |
| `execution.live_test_max_debit` | points, at most 4.00 | 4.00 | Live-test entries stop with an `entry_blocked_live_debit_cap` event when the next limit would exceed it |

Paper entries fill at the observed ask when it is within the submitted (capped) limit.
Paper exits fill at the signal mark `(bid + ask) / 2`. Both include modeled fees. Live
SPX sessions run `mid_walk` on both sides; the rules and stop criteria are in
[`docs/research/entry-mid-walk-plan.md`](research/entry-mid-walk-plan.md) and
[`docs/research/exit-ladder-pricing-plan.md`](research/exit-ladder-pricing-plan.md).

### Account equity alerts

The runtime includes a read-only account monitor. The continuously running **paper
SPX** service owns these alerts by default; the session-only live service, NDX and
XSP do not. It checks the **actual Schwab account**, without applying simulated paper
P&L, and alerts through Telegram and Discord when current margin-account equity is
**at or below $2,000**. This is an equity-floor check; it does not establish options
eligibility, promise sufficient buying power, block entries, or change risk limits.

- Checks run at 09:00 ET and 15 minutes after the calendar-aware market close,
  including days without trades. Startup catches up checks within the check window.
- Recorded trade closes and settlement true-ups trigger checks approximately one
  and five minutes after detection (the database is polled every minute).
- Checks run only between 09:00 ET and one hour after close. Removed rows in the
  rolling ledger window do not trigger post-close checks. Holidays/weekends skip reads.
- Low or unavailable balances are rechecked every five minutes in that window.
  **Two consecutive failed reads** are required for an unable-to-verify warning.
  One transient failure does not create a warning/recovery pair or replace a low warning.
- Local open/submitted trades and provisional settlements are a note in messages;
  they never change the broker-equity condition or independently cause alerts.
- Warnings repeat on the next trading day if unresolved. Recovery sends a new
  notice. Failed channel deliveries retry independently every minute, even on weekends.

The balance source is `securitiesAccount.currentBalances.equity` on a `MARGIN`
account. Missing, nonnumeric, or nonfinite values produce an **unable to verify**
alert; cash, liquidation value, and buying power are never substituted. Before
deployment, compare this field with the account's displayed Margin Equity in a
read-only validation. The recorded check time is local observation time; the broker
does not supply a balance timestamp here. Transfers count only when reflected by Schwab.

Telegram uses `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`; Discord uses
`DISCORD_WEBHOOK_URL`, independently of SPX-only trade notifications. Missing channel
configuration remains a failed delivery in state and logs; it is not marked sent.
Migration `013_account_monitor.sql` stores the latest check and per-channel receipt
state. A fixed, database-local state key and advisory lock prevent simultaneous
checks. Neither key derives from an account number or broker account hash.

**Keep one monitoring owner per brokerage account.** Compose sets
`ACCOUNT_MONITOR__ENABLED` per service, overriding the shared application `.env`.
The independent Compose interpolation switches are `ACCOUNT_MONITOR_ENABLED_SPX`
(default `true`), `ACCOUNT_MONITOR_ENABLED_NDX`, `ACCOUNT_MONITOR_ENABLED_XSP` and
`ACCOUNT_MONITOR_ENABLED_SPX_LIVE` (all default `false`). Set them in the Compose
environment (for example `infra/.env` or the invoking shell), not the shared
application env-file. This keeps the owner running beyond live close-out and before
the next live activation. In standalone runs, an unset/null `account_monitor.enabled`
automatically selects SPX paper; an explicit YAML value or `ACCOUNT_MONITOR__ENABLED`
overrides that choice.

Each database must belong to one account: trade rows and monitor state have no
account identifiers. Separate databases do not deduplicate each other. Only the
owner's ledger drives post-close checks; daily broker reads cover the whole account.

`account_monitor.minimum_equity` can override the default floor in YAML, and
`account_monitor.enabled` controls the monitor. The environment opt-out above wins
over YAML. Account-alert Telegram sends use a cancellable async HTTP transport with
a 10-second total deadline; Discord plain-text requests also have a 10-second total
deadline. The monitor's outer delivery timeout is 20 seconds. Delivery is at least
once: lost acknowledgments or a crash between acceptance and receipt persistence can
cause a duplicate. A pooled connection holds the advisory lock across balance and
delivery requests (normally bounded by 15 + 10 + 10 seconds, plus database work).

Monitor health is exported through Prometheus: `butterfly_account_monitor_enabled`,
`butterfly_account_monitor_last_tick_timestamp_seconds`,
`butterfly_account_monitor_last_success_timestamp_seconds` (last valid broker read),
and `butterfly_account_monitor_required_check_timestamp_seconds`. Heartbeat progress
requires a completed database/delivery tick; a failed read does not refresh the last
valid balance time. Persisted valid-read time is restored after restart.
[`infra/account-monitor-alerts.yml`](../infra/account-monitor-alerts.yml) supplies rules
for a stuck/failed monitor and overdue scheduled verification, accounting for nights,
weekends and early closes. **These rules are prepared, not installed live.** Helios
loads `/opt/monitoring/prometheus-alerts/*.yml`; deploying the reviewed rule file and
reloading Prometheus is a separate operational step. Process/container-down alerts
remain the responsibility of the existing monitoring stack.

## Notifications and scheduled jobs

Trade and report messages retain their configured Discord webhooks. Operational warnings,
errors and recoveries use `DISCORD_ERROR_WEBHOOK_URL`, the shared errors channel. Critical
position and session safety incidents also page ButterflyGuyBot on Telegram. Alertmanager
routes critical project alerts to both destinations. Failed Telegram
sends are logged as `telegram_send_failed` with Telegram's error description (for
example `Bad Request: chat not found`, which means the chat never started the bot), or
`telegram_not_configured` when the token or chat ID is missing.

Host cron jobs live in [`infra/cron/`](../infra/cron/). Schedules are in UTC because Vixie
cron ignores `CRON_TZ`. Each job runs under `tools/cron_guard.py`, which posts a Discord
alert when the job exits non-zero.

| Cron file | Schedule (UTC) | Job |
|---|---|---|
| `schwab_token_keepalive.cron` | hourly; Fri 14:00 | Token refresh; weekly re-auth reminder |
| `runtime_config_check.cron` | daily 13:00 | Loads `configs/*.yaml` with the checkout's code to catch drift |
| `spx_snapshot.cron` | weekdays 14:00 and 15:00 | 10:00 ET SPX butterfly snapshot (posts only in the 10:00 ET slot) |
| `live_performance.cron` | weekdays 20:30 and 21:30 | SPX live performance site |
| `daily_report_card.cron` | weekdays 21:30 | Daily report card |
| `realized_vs_implied.cron` | Mon 15:30 | Weekly SPX realized-vs-implied post |
| `weekend_review.cron` | Sat 16:00 | SPX weekend review |
| `weekly_calendar.cron` | Mon 02:00 | Weekly economic/earnings calendar |
| `gateway_minute_backfill.cron` | 1st of month 23:00 | Archives Schwab 1-minute index bars |

Systemd timers and services are described in [`infra/systemd/README.md`](../infra/systemd/README.md).

## SPX live pilot

All three assets trade paper by default. The only real-money path is the supervised
SPX pilot. It runs as a separate container (`butterfly_spx_live_app`) with its own
database, **beside** the paper SPX service, which it never creates, restarts or stops.
Each session needs the owner's approval.

- Session scripts, `session.env` options (`OBSERVE=1`, `REHEARSAL=1`, `ENTRY_PRICING`,
  `EXIT_PRICING`) and timers: [`deploy/spx-live/README.md`](../deploy/spx-live/README.md).
- Design and rollout: [`docs/operations/concurrent-paper-live-spx-design.md`](operations/concurrent-paper-live-spx-design.md).
- New entries are allowed only on `execution.live_test_date` and only within
  `execution.live_test_max_debit`.
- After each session, `tools/spx_live_pricing_report.py` reports every mid-walk entry
  and exit against its stop rules (read-only).

Before any restart, deploy, or live session, follow [`docs/live-runbook.md`](live-runbook.md). The runbook requires:

- zero `OPEN` trades in the database,
- no working or unknown Schwab orders,
- a clean broker/database reconciliation.

## Schwab gateway

Market data comes through the standalone, read-only [SchwabGateway](https://github.com/hollowc2/SchwabGateway) service. Butterfly Guy pins `schwab-gateway-sdk` 0.8.4 and `schwab-token-store` v0.1.0 in `pyproject.toml` and `uv.lock`.

| Path | Market data | Accounts, orders, tokens |
|---|---|---|
| Deployed paper strategies (`infra/docker-compose.gateway-paper-cutover.yml` overlay) | Gateway | Direct Schwab client |
| Base Compose file (local use and rollback) | Direct Schwab client (gateway is opt-in) | Direct Schwab client |

The gateway never routes orders or account operations. Real-money trading may not use gateway market data until a reviewed force-fresh option-chain policy exists.

Gateway-backed reads remember a 503 `Retry-After` per Schwab family: `chains`
for option chains, `quotes` for spot, and `price_history` for history. A read in
an active cooldown fails locally without reaching the gateway, and a chain
cooldown does not suppress spot or history reads in the same process.

### December 22 demand and held-position recovery candidate

The following opt-in deployment settings preserve the primary market-data and
broker paths. Do not enable them on Helios until the relevant paper acceptance
and deployment have been approved.

| Compose variable | Candidate setting / purpose |
|---|---|
| `POST_EXIT_GATEWAY_SPX` | `true` for paper trial, then validate the corresponding live-pilot recording path independently |
| `POST_EXIT_GATEWAY_SPX_LIVE` | `true` only after explicit live-pilot approval, for post-exit recording after a confirmed close |
| `SCHWAB_POST_EXIT_GATEWAY_API_KEY` | Shared background read key used by both post-exit recorders |
| `SCHWAB_GATEWAY_API_KEY_NDX`, `SCHWAB_GATEWAY_API_KEY_XSP` | Distinct protected strategy reader keys |
| `SCHWAB_POSITION_GATEWAY_API_KEY_NDX`, `SCHWAB_POSITION_GATEWAY_API_KEY_XSP` | Separate protected position-quotes keys with `market_data:position_quotes` capability |
| `SCHWAB_RECORDER_GATEWAY_API_KEY` | Background read key for the SPX five-second quote recorder |
| `CHAIN_RATE_LIMIT_FAIL_FAST_SPX`, `CHAIN_RATE_LIMIT_FAIL_FAST_SPX_LIVE` | Locally suppress direct chain polls during a provider cooldown and resume at normal cadence, after paper and live acceptance respectively |
| `COLLECTOR_ALIGN_OFFSET_SPX`, `COLLECTOR_ALIGN_OFFSET_NDX`, `COLLECTOR_ALIGN_OFFSET_XSP`, `COLLECTOR_ALIGN_OFFSET_SPX_LIVE` | Paper-test staggered offsets (0, 12, 24, 36 seconds); review minute-snapshot timing and data coverage before adoption |
| `XSP_RECOVER_HELD_QUOTES` | Enable strictly fresh, exact-leg recovery in XSP paper only after acceptance |

For post-exit recording, the gateway credential is required at runtime when
the option is enabled. The primary direct provider continues to govern entry,
position valuation, and orders. Post-exit recording makes one attempt per
ordinary recording poll and stores only new gateway receipts, including their
original gateway receipt timestamps. It never falls back to direct Schwab reads
during a recording failure and does not modify trading readiness. Preserve
the independent five-second recorder for subminute research; the shared
full-chain cache yields approximately eight-second or longer unique receipt
spacing, so compare research coverage against the earlier direct sampling.

XSP paper recovery requires all three correctly identified option contracts
from a single targeted response, with fresh events and receipts (at most 30
seconds old), finite uncrossed prices and a valid mark. It also handles a
chain-level failure such as a family-scoped 429. A stale penny-wing estimate is
recorded only as shadow evidence when both sources agree, the wing is far
out-of-the-money and the companion quotes are fresh. It cannot advance a peak,
confirm a drawdown, submit an exit, or enter an authoritative quote cache.

Replay of the 353 December 22 XSP shadow observations using recorded decision
timestamps found 282 strictly fresh complete targeted responses, including two
of 19 unusable chain observations. Sixteen penny-wing observations passed the
quote-only diagnostic conditions before the independent spot check. The historical
shadow records lack the simultaneous underlying spot needed to complete that
check. Retain the fresh-only recovery restriction until new shadow evidence
supports a separately reviewed degraded-valuation policy.

The position mark watchdog watches the interval between usable valuations while
an open position is being monitored. It pauses during bot-led exit execution and
settlement. The candidate rules in `infra/account-monitor-alerts.yml` warn on
paper mark gaps and escalate live mark gaps separately from gateway HTTP status.
Validate both rules before a separately approved alert rollout.

**Acceptance gate.** Require five representative full trading sessions with
zero upstream option-chain 429s, no protected queue failures or upstream deadlines,
protected queue-wait P99 below 1.5 seconds, at least 99.9% successful protected
reads, and no sustained position-mark outage. Require original receipt timestamps,
no unintended order behavior, and preserved research coverage. Track actual
combined chain attempts per minute against the December 22 baseline of 51.0.


This repo keeps two consumer-side checks:

- `tools/butterfly_gateway_acceptance.py` checks paper-strategy readiness and environment invariants.
- `tools/gateway_cutover_flatness_audit.py` runs the authenticated broker/database flatness gate.

Gateway-backed strategies report HTTP 503 with `gateway_market_closed` on `/ready`
outside regular trading hours (including holidays and early closes). `/health` remains
the process-liveness check. The readiness loop pauses its probes during the closure and
requires successful fresh spot, same-day option-chain and minute-history reads again
at the next open. Data failures during trading remain `gateway_market_data_unavailable`.
Other readiness failures remain visible. `--preopen` accepts the market-closed state,
including the legacy unavailable reason during mixed-version rollout.

Everything else about the gateway (building, deploying, monitoring, keys, rollback) lives in the SchwabGateway repo. For the current status, see [`docs/architecture/schwab-gateway-current-status.md`](architecture/schwab-gateway-current-status.md). For history, see [`docs/archive/schwab-gateway/`](archive/schwab-gateway/). For Level II order books, see [`docs/gateway-order-books.md`](gateway-order-books.md).
