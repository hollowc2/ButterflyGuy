# Butterfly Guy

![Butterfly Guy Logo](data/images/butterflyguy_logo2.png)

An automated trading and research platform: it collects market data, applies rule-based
strategies, manages orders and positions with risk controls, and replays history to test
changes before they go near real money.

## What it trades

Butterfly Guy trades **SPX out-of-the-money (OTM) 0-DTE butterflies**, placed through the
**Charles Schwab API**. Each day it picks a butterfly centered above or below spot, sized by
wing width, regime, and risk rules. It then manages the position with profit and drawdown
exits, or lets it cash-settle at expiration. NDX and XSP are experimental variants with
their own configs.

The platform around the strategy is generic: data collection, storage, execution, risk,
monitoring, and research. **Paper trading is the default.** Live trading is limited to a
supervised, owner-approved SPX pilot.

> This code can affect live trading behavior. Read [`AGENTS.md`](AGENTS.md) and the
> [live runbook](docs/live-runbook.md) before changing strategy, execution, risk, or token code.

## Capabilities

| Area | What it does |
|---|---|
| **Data collection** | Streams spot and option-chain snapshots from Schwab into TimescaleDB; archives 1-minute bars and Level II order books |
| **Strategy** | Rule-based entry selection (width, regime, direction and VIX filters) and profit/drawdown exit logic |
| **Execution** | Builds orders and walks limit prices (ask, mid-walk, bid ladder) with retry logic |
| **Risk** | Daily trade caps, loss limits, halt logic, buying-power and account-equity guards |
| **Paper and live modes** | Simulated fills with modeled fees by default; a separate, guarded live container |
| **Backtesting** | Live-parity replay of stored chains, plus a research core with paired bootstraps, splits, and a sealed holdout |
| **Monitoring** | Prometheus metrics, Grafana dashboards, Discord and Telegram alerts, cron-driven reports |
| **Operations** | Docker Compose deployment, systemd/cron jobs, runbooks, and reconciliation tooling |

## Tech stack

| Layer | Technology |
|---|---|
| Language | Python 3.12+ (asyncio), managed with [uv](https://docs.astral.sh/uv/) |
| Broker and market data | [schwab-py](https://github.com/alexgolec/schwab-py), the standalone [SchwabGateway](https://github.com/hollowc2/SchwabGateway) SDK and token store, `httpx`, `aiohttp` |
| Storage | TimescaleDB (PostgreSQL) via `asyncpg`, SQL migrations in `src/butterfly_guy/db/migrations/` |
| Modeling and analysis | `scipy`, Black-Scholes pricing and IV-skew modeling, Parquet datasets, `matplotlib` |
| Config and validation | `pydantic`, `pydantic-settings`, YAML configs, `.env` |
| Observability | `structlog`, `prometheus-client`, Prometheus, Grafana |
| Notifications | Discord webhooks, Telegram bot |
| Packaging and runtime | Docker and Docker Compose, host cron and systemd timers |
| Quality | `pytest`, `ruff` |
| Supplementary data | ThetaData (offline history), `yfinance` |

## Architecture

```text
Schwab API / SchwabGateway
   ├─ collector ─────────> TimescaleDB ──> backtests, research core, reports
   └─ quotes and orders ─> entry selection ─> order manager ─> position monitor
                                │                                   │
                                └──────> risk engine ───────────────┘
                                              │
                                   metrics, alerts, notifications
```

`run_live.py` runs collection, entry and order management, and position monitoring together.
Each asset (SPX, NDX, XSP) gets its own config and container.

## Quick start

```bash
uv sync                      # install dependencies
cp .env.example .env         # then fill in credentials (never commit .env or tokens.json)
uv run pytest                # tests
uv run ruff check .          # lint
```

Run with Docker (SPX starts by default; NDX and XSP are opt-in profiles):

```bash
docker compose -f infra/docker-compose.yml up -d
docker compose -f infra/docker-compose.yml --profile ndx --profile xsp up -d
docker compose -f infra/docker-compose.yml ps
```

Or on the host:

```bash
uv run python src/butterfly_guy/scripts/run_live.py --config configs/config.yaml
```

Compose needs `SCHWAB_GATEWAY_TOKEN_DIR` (usually in `infra/.env`) pointing at a dedicated
directory that contains `tokens.json`. See the [runtime reference](docs/runtime-reference.md).

| Service | Container | Metrics |
|---|---|---|
| SPX (paper) | `butterfly_spx_app` | `127.0.0.1:8000` |
| NDX (experimental) | `butterfly_ndx_app` | `127.0.0.1:8001` |
| XSP (experimental) | `butterfly_xsp_app` | `127.0.0.1:8003` |
| SPX live pilot (session-only) | `butterfly_spx_live_app` | `127.0.0.1:8002` |

For production paper rollouts on Helios, use the [paper deployment group](deploy/paper/README.md).

## Backtesting and research

```bash
# Research core: compare rule variants against a baseline
uv run python -m butterfly_guy.research catalog
uv run python -m butterfly_guy.research run --variants E0,X1 --baseline E0

# Live-parity replay of stored history
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-06-03 2026-06-03 --asset SPX

# Read-only SPX Butterfly Fly-Surface Heatmap (offline replay, near-live DB, or Compose)
uv run python -m butterfly_guy.heatmap --port 8088
uv run python -m butterfly_guy.heatmap --use-db --live --port 8088
docker compose -f infra/docker-compose.heatmap.yml up -d
```

Details, safeguards against misleading results, and report commands are in the
[backtesting reference](docs/backtesting-reference.md).

## Repository layout

| Path | Purpose |
|---|---|
| `src/butterfly_guy/` | Application code: `data`, `strategy`, `execution`, `position`, `risk`, `services`, `backtest`, `research`, `quant_engine`, `db`, `reports`, `core`, `scripts` |
| `configs/` | Per-asset YAML configuration |
| `infra/` | Docker Compose files, cron, systemd units, Grafana and Prometheus |
| `deploy/spx-live/` | Live-pilot session scripts |
| `tools/` | Operational utilities: auth, health checks, scheduled reports |
| `tests/` | Test suite |
| [`docs/`](docs/README.md) | Architecture, runbooks, research, and historical evidence |

## Further reading

- [Documentation map](docs/README.md)
- [Runtime and operations reference](docs/runtime-reference.md): config, order pricing, account alerts, cron jobs, live pilot, Schwab gateway
- [Backtesting and research reference](docs/backtesting-reference.md)
- [Live runbook](docs/live-runbook.md)
- [SPX live pilot scripts](deploy/spx-live/README.md)

## Contributing

- Keep changes small and focused.
- Add or update focused tests for behavior changes, and run the narrowest useful check.
- Leave unrelated configs and assets alone.

## License

MIT. See [LICENSE](LICENSE).
