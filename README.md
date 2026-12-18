# Butterfly Guy

![Butterfly Guy Logo](data/images/butterflyguy_logo2.png)

Butterfly Guy is an automated 0-DTE butterfly options trading system and research platform, built on the Charles Schwab API and TimescaleDB.

- **SPX** is the primary product.
- **NDX** and **XSP** are experimental. Each has its own configuration and tuning; none of them simply copies SPX.
- **Paper trading** is the default. Live trading requires an explicit guard.
- A supervised **SPX real-money pilot** runs beside the paper service, one owner-approved session at a time (see [SPX live pilot](#spx-live-pilot)).

## What it does

- Collects option-chain and spot snapshots into TimescaleDB.
- Selects 0-DTE butterfly entries using width, regime, and risk rules.
- Manages open positions with profit and drawdown exits.
- Replays stored data for backtests and live-parity checks.
- Publishes metrics, dashboards, and notifications.

```text
Schwab API
   ├─ option/spot collector ──> TimescaleDB ──> backtests and parity reports
   └─ live quotes/orders ─────> entry selection ──> order manager ──> position monitor
                                   │
                                   └────────────> risk engine + metrics + notifications
```

The live orchestrator, `run_live.py`, runs collection, entry and order management, and position monitoring together.

## Quick start

```bash
uv sync                      # install dependencies
cp .env.example .env         # then fill in credentials
uv run pytest                # tests
uv run ruff check .          # lint
```

### Run with Docker

SPX starts by default. NDX and XSP are opt-in profiles.

```bash
docker compose -f infra/docker-compose.yml up -d
docker compose -f infra/docker-compose.yml --profile ndx --profile xsp up -d
docker compose -f infra/docker-compose.yml ps
```

| Asset | Container | Metrics |
|---|---|---|
| SPX | `butterfly_spx_app` | `127.0.0.1:8000` |
| NDX | `butterfly_ndx_app` | `127.0.0.1:8001` |
| XSP | `butterfly_xsp_app` | `127.0.0.1:8003` |
| SPX live (session-only) | `butterfly_spx_live_app` | `127.0.0.1:8002` |

The SPX live container comes from the `infra/docker-compose.spx-live.yml` overlay and is
started only by the session scripts in [`deploy/spx-live/`](deploy/spx-live/README.md).

Check logs with `docker logs --tail 100 <container>`.

### Run on the host

```bash
uv run python src/butterfly_guy/scripts/run_live.py --config configs/config.yaml
uv run python src/butterfly_guy/scripts/run_live.py --config configs/config_ndx.yaml
uv run python src/butterfly_guy/scripts/run_live.py --config configs/config_xsp.yaml
```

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
[`docs/research/entry-mid-walk-plan.md`](docs/research/entry-mid-walk-plan.md) and
[`docs/research/exit-ladder-pricing-plan.md`](docs/research/exit-ladder-pricing-plan.md).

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
[`infra/account-monitor-alerts.yml`](infra/account-monitor-alerts.yml) supplies rules
for a stuck/failed monitor and overdue scheduled verification, accounting for nights,
weekends and early closes. **These rules are prepared, not installed live.** Helios
loads `/opt/monitoring/prometheus-alerts/*.yml`; deploying the reviewed rule file and
reloading Prometheus is a separate operational step. Process/container-down alerts
remain the responsibility of the existing monitoring stack.

## Notifications and scheduled jobs

Trade, alert and report messages go to Discord webhooks and Telegram. Failed Telegram
sends are logged as `telegram_send_failed` with Telegram's error description (for
example `Bad Request: chat not found`, which means the chat never started the bot), or
`telegram_not_configured` when the token or chat ID is missing.

Host cron jobs live in [`infra/cron/`](infra/cron/). Schedules are in UTC because Vixie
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

Systemd timers and services are described in [`infra/systemd/README.md`](infra/systemd/README.md).

## SPX live pilot

All three assets trade paper by default. The only real-money path is the supervised
SPX pilot. It runs as a separate container (`butterfly_spx_live_app`) with its own
database, **beside** the paper SPX service, which it never creates, restarts or stops.
Each session needs the owner's approval.

- Session scripts, `session.env` options (`OBSERVE=1`, `REHEARSAL=1`, `ENTRY_PRICING`,
  `EXIT_PRICING`) and timers: [`deploy/spx-live/README.md`](deploy/spx-live/README.md).
- Design and rollout: [`docs/operations/concurrent-paper-live-spx-design.md`](docs/operations/concurrent-paper-live-spx-design.md).
- New entries are allowed only on `execution.live_test_date` and only within
  `execution.live_test_max_debit`.
- After each session, `tools/spx_live_pricing_report.py` reports every mid-walk entry
  and exit against its stop rules (read-only).

Before any restart, deploy, or live session, follow [`docs/live-runbook.md`](docs/live-runbook.md). The runbook requires:

- zero `OPEN` trades in the database,
- no working or unknown Schwab orders,
- a clean broker/database reconciliation.

## Schwab gateway

Market data comes through the standalone, read-only [SchwabGateway](https://github.com/hollowc2/SchwabGateway) service. Butterfly Guy pins `schwab-gateway-sdk` 0.8.0 and `schwab-token-store` v0.1.0 in `pyproject.toml` and `uv.lock`.

| Path | Market data | Accounts, orders, tokens |
|---|---|---|
| Deployed paper strategies (`infra/docker-compose.gateway-paper-cutover.yml` overlay) | Gateway | Direct Schwab client |
| Base Compose file (local use and rollback) | Direct Schwab client (gateway is opt-in) | Direct Schwab client |

The gateway never routes orders or account operations. Real-money trading may not use gateway market data until a reviewed force-fresh option-chain policy exists.

This repo keeps two consumer-side checks:

- `tools/butterfly_gateway_acceptance.py` checks paper-strategy readiness and environment invariants.
- `tools/gateway_cutover_flatness_audit.py` runs the authenticated broker/database flatness gate.

Everything else about the gateway (building, deploying, monitoring, keys, rollback) lives in the SchwabGateway repo. For the current status, see [`docs/architecture/schwab-gateway-current-status.md`](docs/architecture/schwab-gateway-current-status.md). For history, see [`docs/archive/schwab-gateway/`](docs/archive/schwab-gateway/). For Level II order books, see [`docs/gateway-order-books.md`](docs/gateway-order-books.md).

## Backtesting and research

For historical-data inventory and the offline SPXW session quality ledger, see
[Historical data management](docs/data-management.md).

Local ThetaData Parquet import, input audits, offline replay and explicit 1-DTE
lifecycles are documented in [Offline ThetaData research](docs/research/thetadata-local-backtesting.md).

The [2026-10-01 completion record](docs/research/thetadata-backtesting-completion-2026-10-01.md)
records the durable 585-session SPXW development baseline, quality checks, and
reproduction commands.

Before proposing new XSP butterfly experiments, read the
[completed XSP research record](docs/research/xsp-independent-research-2026-11-12.md)
for tested ideas, rejected results, and remaining evidence gaps.

There are two tools, with separate jobs:

- **The research core** (`python -m butterfly_guy.research`) is where SPX rule research happens: comparing variants, testing hypotheses, and the holdout protocol.
- **`run_backtest_db.py`** is the live-parity reference. It replays TimescaleDB history through the same strategy components the live system uses.

Stored SPX chains start on 2026-03-13. Earlier dates have no recorded chains to replay.

### Research core

The research core lives in `src/butterfly_guy/research/`. It replays a read-only Parquet export of the recorded chains (or vendor history) with the live entry selection and profit policy.

Every variant is scored against a baseline on the same sessions, with:
- stressed accounting and zero P&L on no-trade days;
- a paired day-block bootstrap and H1/H2 splits;
- top-3-removed P&L;
- near-tied-fly robustness.

Variants are named catalog entries with stable hashes, and each evaluation is recorded in an append-only registry under `reports/research/registry/`.

```bash
uv run python -m butterfly_guy.research export --start 2026-03-13 --end 2026-09-25
uv run python -m butterfly_guy.research catalog
uv run python -m butterfly_guy.research run --variants E0,X1,R1 --baseline E0
```

See [docs/research/research-core.md](docs/research/research-core.md) for profiles, parity with the frozen replay, vendor history, the sealed holdout, and reproduction hashes.

### Live-parity replay

```bash
# One day, or a date range
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-06-03 2026-06-03 --asset SPX
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-03-13 2026-09-18 --asset SPX

# Compare midpoint, executable bid/ask, and bid/ask plus $0.05 slippage
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-03-13 2026-09-18 \
  --asset SPX --execution-accounting-report

# Same backtest inside the running container
docker exec butterfly_spx_app python -m butterfly_guy.scripts.run_backtest_db 2026-05-05 2026-05-05 --asset SPX
```

`--asset NDX` and `--asset XSP` also work, but treat them as experimental.

The DB replay shares runtime candidate selection and models the configured exit rules.
Its baseline books the entry at the selection mark plus modeled fees and optional
slippage. The SPX paper service fills at the observed ask subject to its submitted
limit and the debit ceiling configured in Compose. The execution accounting report
reprices a fixed set of replay trades. Its results measure fill-price sensitivity
with entry eligibility held constant.

**Legacy parameter sweep (NDX and XSP only).** `--sweep` grids comma-separated parameters, prices fills at the midpoint, and ranks combos by per-trade Sharpe on the same sample it evaluates. Treat its winners as hypotheses only. It is refused for SPX, which uses the research core instead:

```bash
uv run python src/butterfly_guy/scripts/run_backtest_db.py --asset NDX --sweep --wing 25,50,75
```

> These are legacy paths with their own defaults, and are not live-parity evidence:
> - `run_entry_analysis.py`;
> - `run_classifier_sweep.py` (synthetic Black–Scholes chains over CSV history);
> - `discover_options_strategy.py` (the July 2026 discovery pass, superseded for SPX by the research core's holdout protocol);
> - `SimulationEngine.simulate_day()`.

### Safeguards against misleading results

- **No lookahead.** VIX inputs are limited to values known at the simulated decision time.
- **Asset identity.** Chain caches are partitioned by asset, so SPX, NDX, and XSP data never mix.
- **Incomplete sessions.** Sessions that end before 15:00 ET are excluded rather than given a made-up exit.
- **Cash settlement.** Positions held to the close settle at intrinsic value against the official index close, using the same function as the paper runtime. Settlement has no exit fill, slippage, or closing commission.
- **Missing settlement.** A held position with no same-session close is excluded. `--legacy-end-of-day-mark` restores the old final-mark fallback, for diagnostic comparison only.
- **Execution accounting.** `--execution-accounting-report` keeps decisions on the midpoint model, then:
  - prices entries at the outer-leg asks and twice the center bid,
  - prices exits at the outer-leg bids and twice the center ask,
  - charges the asset's configured paper fee per contract per side.

  The stress case applies 0.05 option points of adverse slippage to each contract fill.
  Missing or crossed entry markets are reported and excluded. For intraday exits the
  report looks for the next executable snapshot.
- **Reproducibility.** Research-core runs record the dataset hash, variant definition hashes, Git SHA and config hash. Legacy sweep CSVs record the Git SHA, command, config, data coverage, exposure, expectancy, average win and loss, and cost drag.

### Inspection and reports

```bash
uv run python src/butterfly_guy/scripts/inspect_entry.py 2026-06-03
uv run python src/butterfly_guy/scripts/inspect_entry.py 2026-06-03 --method VIX
uv run python src/butterfly_guy/scripts/report_trade_ladders.py 2026-05-20 --underlying SPX
uv run python src/butterfly_guy/scripts/report_selection_parity.py 2026-05-15 2026-05-29 --asset SPX
uv run python src/butterfly_guy/scripts/report_exit_mark_parity.py --trade-id 87
uv run python src/butterfly_guy/scripts/generate_live_performance.py
```

SPX live-pilot reports (all read-only):

```bash
# Mid-walk entry/exit pricing against its stop rules; reads the live DB
docker exec -i butterfly_spx_app python - < tools/spx_live_pricing_report.py

# Live entry vs. the VIX-scenario pick from the same first candidate scan
PYTHONPATH=src:. .venv/bin/python -m tools.spx_vix_shadow run YYYY-MM-DD --out DIR
```

`tools/report_spx_live_test.py` is the redacted evidence export that `closeout.sh` runs
inside the live container.

## Repository layout

| Path | Purpose |
|---|---|
| `src/butterfly_guy/scripts/` | Command-line entry points |
| `src/butterfly_guy/strategy/` | Butterfly and width selection, regimes, entry filters |
| `src/butterfly_guy/execution/` | Order building and price-ladder retries |
| `src/butterfly_guy/position/` | Position monitoring and exit state machine |
| `src/butterfly_guy/risk/` | Loss limits, trade caps, buying-power guards |
| `src/butterfly_guy/data/` | Schwab client, chain collection, data models |
| `src/butterfly_guy/backtest/` | Replay and simulation engine |
| `src/butterfly_guy/core/` | Config, logging, shared settings |
| `src/butterfly_guy/db/` | TimescaleDB pool, migrations, queries |
| `src/butterfly_guy/quant_engine/` | Black-Scholes pricing and IV/skew modeling |
| `src/butterfly_guy/services/` | Trade and position orchestration, notifications |
| `src/butterfly_guy/reports/` | Reports and published pages |
| `src/butterfly_guy/gateway_client/` | Default-off shadow comparison against SchwabGateway |
| `src/butterfly_guy/research/` | SPX research core: datasets, variants, registry, holdout |
| `configs/` | Per-asset configuration |
| `infra/` | Docker Compose overlays, cron files, systemd units, Grafana and Prometheus |
| `deploy/spx-live/` | SPX live-pilot session scripts |
| `tools/` | Operational utilities: auth, health, scheduled reports, gateway checks, live reports |
| [`docs/`](docs/README.md) | Current guidance, architecture, runbooks, research, and historical evidence |
| `tests/` | Tests |

New to the code? Read these in order:

1. [`docs/README.md`](docs/README.md)
2. `configs/config.yaml`
3. `src/butterfly_guy/scripts/run_live.py`
4. `src/butterfly_guy/strategy/`
5. `src/butterfly_guy/execution/`
6. `src/butterfly_guy/position/`

## Contributing

- Keep changes small and focused. Broad refactors rarely pay off here.
- Add or update focused tests for behavior changes, and run the narrowest useful check.
- Compare backtests against the config for the same asset.
- Leave unrelated configs and assets alone.

## License

MIT. See [LICENSE](LICENSE).
