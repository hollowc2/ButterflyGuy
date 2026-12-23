# SPX regime adaptation prospective study — status, December 23, 2026

**Verdict: pending; no prospective evidence yet.** The frozen prospective pipeline is implemented, mechanically verified and armed for fresh offline evidence. No production, recording, timer, token, account, routing, or prospective cohort configuration was changed.

## Frozen protocol

- Preregistration: [spx-regime-adaptation-prospective-v1.md](../prereg/spx-regime-adaptation-prospective-v1.md)
- Machine-readable protocol, hashes and freeze record: [protocol.json](../../reports/research/spx-regime-adaptation-prospective-v1/protocol.json), [manifest.json](../../reports/research/spx-regime-adaptation-prospective-v1/manifest.json)
- Freeze timestamp: `2026-12-23T18:21:04.427156+00:00`
- First eligible cohort session: `2026-12-24` (US open strictly after the freeze)
- Archived evidence status: no post-freeze `spx_subminute_v1` archive exists locally yet. The December 21 archive is a pre-freeze development fixture with a verified compressed hash and no official close.

## Verified mechanics

- Prospective tests: `13 passed`
- Relevant fill-aware and research tests: `131 passed` (including evidence timing, selection/execution, position accounting, integration, adversarial, research accounting/calendar/decisions/parity, and entry parity)
- `ruff check` on the new study files: clean
- December 22 monitor parity fixture reproduced `drawdown_morning` at `2026-03-19T15:05:34.043768+00:00` with peak `8.63` and basis `4.5388`.
- December 21 fixture evaluated without error and produced `confirmed_no_entry` under the frozen capped-touch entry protocol (its prior fill-aware baseline used a different entry ladder, so this is a mechanics check only).

## Coverage blockers awaiting evidence

1. No post-freeze finalized five-second archive in `data/spx-subminute/`.
2. Future archives must carry `official_close` in the manifest or add independently verified closes to the study `official-closes.json`; final intraday spot is not substituted.
3. Prospective causal RMS10/RMS20 state requires canonical two-sided minute Schwab observations. The gap-side five-second archive may omit the ATM call/put pair. Pre-cohort warmup from the verified December 21 study journal is loaded; unknown state uses E0 and is logged.

## Local private evidence

- Evaluator and runbook: [prospective.py](../../reports/research/spx-regime-adaptation-prospective-v1/prospective.py), [runbook.md](../../reports/research/spx-regime-adaptation-prospective-v1/runbook.md)
- Status and report: [status.json](../../reports/research/spx-regime-adaptation-prospective-v1/status.json), [report.md](../../reports/research/spx-regime-adaptation-prospective-v1/report.md), [report.html](../../reports/research/spx-regime-adaptation-prospective-v1/report.html)
- Coverage ledger: [coverage-ledger.csv](../../reports/research/spx-regime-adaptation-prospective-v1/coverage-ledger.csv)
- Development fixture: [fixtures/2026-12-21](../../reports/research/spx-regime-adaptation-prospective-v1/fixtures/2026-12-21)

The prospective trial budget remains exactly E0 / TIGHT / RMS10_TIGHT on the same filled E0 entry and capped E0 / CLOSER / RMS20_CLOSER placement with E0 management. The next milestone is accrual of consecutive eligible post-freeze sessions under the frozen stopping rule (60 sessions plus 20 RMS10-active opportunities and 10 baseline >= $500 winners; stop at 120).
