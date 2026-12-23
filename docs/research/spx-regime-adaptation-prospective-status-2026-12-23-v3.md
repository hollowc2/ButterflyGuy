# SPX regime adaptation prospective v3 — status, December 23, 2026

**Verdict: pending; v3 frozen before first prospective session.** v1 and v2 remain preserved and unmodified. v3 is the active prospective protocol and corrects the three residual review findings.

## Frozen v3

- Preregistration: [spx-regime-adaptation-prospective-v3.md](../prereg/spx-regime-adaptation-prospective-v3.md)
- Protocol/manifest: [protocol.json](../../reports/research/spx-regime-adaptation-prospective-v3/protocol.json), [manifest.json](../../reports/research/spx-regime-adaptation-prospective-v3/manifest.json)
- Freeze UTC: `2026-12-23T19:16:19.600145+00:00`
- First eligible cohort session: `2026-12-24`
- No post-freeze archive exists locally yet; December 21 is a pre-freeze mechanics fixture.

## v3 corrections

1. **Revised RMS observations:** an observation for an existing date now replaces that dated row and appends an attribution record to `state-observation-revisions.jsonl`; identical records remain a no-op.
2. **Top-three robustness:** only positive (favorable) paired contributions are removed; negative contributions no longer offset the robustness calculation.
3. **Frozen hash enforcement:** non-fixture evaluation, report generation, and the new `verify` command fail closed if the protocol, preregistration, config, calendar, or recorded source hashes differ from the frozen manifest.

## Verification

- `uv run pytest reports/research/spx-regime-adaptation-prospective-v3/test_prospective.py -q` → **20 passed**
- `uv run ruff check reports/research/spx-regime-adaptation-prospective-v3` → **all checks passed**
- `run --date 2026-12-21 --fixture` evaluated successfully.
- `freeze` wrote the v3 protocol and manifest.
- `verify` → `frozen protocol integrity verified`
- `report` regenerated `status.json`, coverage ledger, and Markdown/HTML reports with pending verdict.

## Local evidence

- Evaluator/runbook: [prospective.py](../../reports/research/spx-regime-adaptation-prospective-v3/prospective.py), [runbook.md](../../reports/research/spx-regime-adaptation-prospective-v3/runbook.md)
- Status/report: [status.json](../../reports/research/spx-regime-adaptation-prospective-v3/status.json), [report.md](../../reports/research/spx-regime-adaptation-prospective-v3/report.md), [report.html](../../reports/research/spx-regime-adaptation-prospective-v3/report.html)
