# SPX regime adaptation prospective v2 — status, December 23, 2026

**Verdict: pending; corrected protocol frozen before first prospective session.** v1 remains preserved unchanged at `reports/research/spx-regime-adaptation-prospective-v1/`. v2 corrects four review findings and is the only active prospective protocol.

## Frozen v2

- Preregistration: [spx-regime-adaptation-prospective-v2.md](../prereg/spx-regime-adaptation-prospective-v2.md)
- Protocol/manifest: [protocol.json](../../reports/research/spx-regime-adaptation-prospective-v2/protocol.json), [manifest.json](../../reports/research/spx-regime-adaptation-prospective-v2/manifest.json)
- Freeze UTC: `2026-12-23T18:33:26.810594+00:00`
- First eligible cohort session: `2026-12-24`
- No post-freeze archive exists locally yet; December 21 is a pre-freeze mechanics fixture.

## Corrections implemented

1. **Causal state:** 14-day resets apply between adjacent observations as well as before the session, so old observations cannot bridge a gap. Close availability is enforced: a close dated on or after the decision date, or with an availability timestamp after the decision, is excluded.
2. **Revised evidence:** the evidence hash now includes the causal RMS state and prior-state observation inputs. `--all-new` reevaluates previously processed dates whose current archive/close/state evidence hash differs, producing attributable revisions while retaining originals.
3. **Stopping rule:** reaching either the checkpoint (60 eligible sessions, 20 RMS10-active opportunities, 10 baseline large winners) or the 120-session stop halts further automatic and explicit session processing.
4. **Promotion metrics:** implemented exit and placement large-winner retention, clear-state retention, per-eligible/per-trade/per-risk-debit increments, distributions (gross win/loss, mean winners/losers, profit factor, drawdown, top-winner concentration), exposure/cost/fee/stress reporting, active/clear state subsets, activation dates, random same-action-count and risk-reduction expectations, and explicit promotion criteria.

## Verification

- `uv run pytest reports/research/spx-regime-adaptation-prospective-v2/test_prospective.py -q` → **17 passed**
- `uv run ruff check reports/research/spx-regime-adaptation-prospective-v2` → **all checks passed**
- December 21 fixture evaluated successfully under v2 mechanics and was stored separately under `fixtures/`.
- Report/status generation succeeded with zero prospective sessions and pending verdict.

## Local evidence

- Evaluator/runbook: [prospective.py](../../reports/research/spx-regime-adaptation-prospective-v2/prospective.py), [runbook.md](../../reports/research/spx-regime-adaptation-prospective-v2/runbook.md)
- Status/report: [status.json](../../reports/research/spx-regime-adaptation-prospective-v2/status.json), [report.md](../../reports/research/spx-regime-adaptation-prospective-v2/report.md), [report.html](../../reports/research/spx-regime-adaptation-prospective-v2/report.html)
