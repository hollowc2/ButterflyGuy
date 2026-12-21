# AGENTS.md

Repository instructions for all coding agents working in this tree. This is the
authoritative agent-instruction file; keep operational guidance here rather than
duplicating it in tool-specific instruction files.

## Project Context

Butterfly Guy is an automated 0-DTE butterfly options trading system for SPX, NDX, and XSP using the Charles Schwab API. It is configured for paper trading by default and runs with Docker, TimescaleDB, Prometheus, and Grafana. A supervised SPX real-money pilot runs beside paper SPX on owner-approved sessions (`deploy/spx-live/README.md`).

This code can affect live trading behavior. Treat strategy, execution, risk, token, and configuration changes as high-impact even when paper trading is enabled.

## First Reads

- `README.md` is the user-facing overview and has the current research/backtest commands.
- `CLAUDE.md` is a compatibility pointer for Claude Code; it delegates to this file.
- Cursor project rules in `.cursor/rules/` point here and to `CLAUDE.md`.
- Main source lives under `src/butterfly_guy/`.
- Runtime configs live under `configs/`.
- Docker and monitoring config live under `infra/`.
- Tests live under `tests/`.

## Common Commands

Install or refresh dependencies:

```bash
uv sync
```

Run tests:

```bash
uv run pytest
uv run pytest tests/test_strategy.py -v
```

Run lint checks:

```bash
uv run ruff check .
```

Run a live-parity DB backtest (stored SPX chains start 2026-03-13):

```bash
uv run python src/butterfly_guy/scripts/run_backtest_db.py 2026-06-03 2026-06-03 --asset SPX
```

Research SPX rule variants with the research core (`run_backtest_db.py --sweep` is refused
for SPX; it remains a legacy NDX/XSP tool). See `docs/research/research-core.md`:

```bash
uv run python -m butterfly_guy.research catalog
uv run python -m butterfly_guy.research run --variants E0,X1 --baseline E0
```

Inspect historical entry selection:

```bash
uv run python src/butterfly_guy/scripts/inspect_entry.py 2026-06-03
uv run python src/butterfly_guy/scripts/inspect_entry.py 2026-06-03 --method VIX
```

Docker stack:

```bash
docker compose -f infra/docker-compose.yml up -d   # SPX has no profile; it always starts
docker compose -f infra/docker-compose.yml --profile ndx up -d
docker compose -f infra/docker-compose.yml --profile xsp up -d
docker compose -f infra/docker-compose.yml ps
```

Useful container names:

- `butterfly_spx_app`
- `butterfly_ndx_app`
- `butterfly_xsp_app`
- `butterfly_spx_live_app` (SPX live pilot; session-only, started and stopped only by `deploy/spx-live/` scripts)

## Architecture Navigation

- `core/`: config loading, logging, metrics, time utilities.
- `data/`: Schwab API client, option chain collection, schemas.
- `db/`: asyncpg pool, migrations, SQL queries.
- `strategy/`: butterfly construction/selection, direction filters, VIX anchoring, and regime classification.
- `execution/`: order construction and price ladder retry logic.
- `position/`: mark polling, profit state machine, exit signals.
- `risk/`: daily trade count, loss limits, halt logic, account/buying-power guards.
- `services/`: entry and position orchestration, notifications.
- `quant_engine/`: pricing, IV skew, synthetic chain generation.
- `backtest/`: live-parity simulation engine, execution accounting, cohort ledger, loaders.
- `research/`: the research core for SPX rule research (datasets, variants, registry, holdout).
- `scripts/`: runnable entry points.
- `reports/`: report and published-page builders (Discord charts, SPX snapshot, paired paper/live report).

## Configuration Notes

- `configs/config.yaml`: default SPX config.
- `configs/config_ndx.yaml`: NDX-specific config.
- `configs/config_xsp.yaml`: XSP-specific config.
- `.env` and `tokens.json` are local/runtime secrets. Do not print, commit, rewrite, or summarize their secret values.
- Paper entries fill at the observed ask when it is within the submitted limit (optionally capped by `execution.paper_max_entry_debit`). Paper exits fill at the signal mark `(bid + ask) / 2`. Both include modeled fees.
- Live order pricing is chosen by `execution.entry_pricing` and `execution.exit_pricing`; live-pilot sessions set both through Compose overlays from `session.env`. Never create, restart, or stop `butterfly_spx_app` as part of live-pilot work.
- Treat the checked-in runtime configuration and source code as the authority for active strategy parameters, schedules, limits, and infrastructure details. Do not duplicate volatile values in agent instructions.

## SPX Live Session Arming

- Follow the [current session lifecycle runbook](deploy/spx-live/README.md). On Helios, stage each new session from the current reviewed `deploy/spx-live/` checkout, even when reusing a previously approved immutable live image. Use the approved `REL` and `CAND` in the new session's `session.env`.
- Run `prepare.sh`, then `arm.sh "<owner approval>"` for the approved session and `status.sh` to verify it. The current scripts generate the dated systemd units, publish lifecycle and health metrics, and preserve the approved trading configuration. Copying an earlier session's dated scripts or manually installing its timers can arm the bot while leaving dashboard status and dead-man monitoring unpopulated.
- Immediately after arming, run the independent `tools/spx_live_checkin.py --dry-run` on Helios as described in the runbook. It updates the dashboard's check-in metric without posting another notification. Verify the correct session date is ARMED in the check-in, all expected timers are active, and the session's arming and lifecycle metrics are visible in Prometheus. A timer-only check is incomplete.
- Use the session's `disarm.sh` to cancel before activation and the guarded live stop procedure for an active session. Review the closeout result and evidence according to the runbook.

## Working Rules

- Establish the requested outcome before coding. State material assumptions and trade-offs; ask only when an unresolved choice would materially change the result or introduce risk.
- Before proposing or running XSP butterfly research, read `docs/research/xsp-independent-research-2026-11-12.md`. Reuse its completed experiments and rejected findings; document the materially new evidence or assumption before reopening them. Reproduction or an explicitly requested rerun is allowed.
- Prefer the smallest clear implementation that satisfies the request. Do not add speculative features, abstractions, configuration, or handling for impossible scenarios.
- Make surgical changes. Touch only files needed for the request.
- Do not refactor adjacent code or reformat unrelated files.
- Prefer existing project patterns over new abstractions.
- For behavioral changes, add or update focused tests when practical.
- For bug fixes, prefer a failing test or reproduction before changing behavior.
- Keep strategy, risk, and execution changes conservative and explicit.
- Do not change trading limits, paper/live mode, account guards, order routing, or token handling unless the user directly asks.
- If a command may place orders, call Schwab write APIs, or alter live services, state the risk before running it.
- Never use destructive git commands unless the user explicitly asks.

For multi-step changes, state a brief plan with a concrete verification step. Remove imports, variables, or code made unused by your own change, but leave pre-existing unrelated cleanup alone.

## Verification Expectations

Choose the narrowest useful verification for the change:

- Pure docs/config explanation: no tests required.
- Python logic: run the relevant `uv run pytest ...` target.
- Broad shared behavior: run `uv run pytest`.
- Formatting/import changes: run `uv run ruff check .`.
- Docker/runtime changes: inspect `docker compose -f infra/docker-compose.yml ps` and relevant container logs when needed.

If verification cannot be run because dependencies, services, database, network, or credentials are unavailable, say exactly what was skipped and why.

## graphify

This project has a graphify knowledge graph at graphify-out/.

Rules:
- Before answering architecture or codebase questions, read graphify-out/GRAPH_REPORT.md for god nodes and community structure
- If graphify-out/wiki/index.md exists, navigate it instead of reading raw files
- For cross-module "how does X relate to Y" questions, prefer `graphify query "<question>"`, `graphify path "<A>" "<B>"`, or `graphify explain "<concept>"` over grep — these traverse the graph's EXTRACTED + INFERRED edges instead of scanning files
- After modifying code files in this session, run `graphify update .` to keep the graph current (AST-only, no API cost). Binary: `/home/billy/.local/bin/graphify` (uv tool `graphifyy`).
