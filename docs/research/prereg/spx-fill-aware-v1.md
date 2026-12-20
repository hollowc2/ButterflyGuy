# Pre-registration: SPX fill-aware replay, prospective validation v1

Frozen 2026-12-20, before the 2026-12-21 09:30 ET open. This file implements the
unseen-session protocol in `docs/research/spx-fill-aware-replay.md` (§ Unseen-Session
Validation Protocol). Everything below stays fixed until the verdict. A change to any
frozen item starts v2, and v2 scores only sessions after its own freeze.

## Frozen inputs

| Item | Frozen value |
|---|---|
| Engine code | `src/butterfly_guy/research/fill_aware/` at the commit that adds this file (tag `prereg/spx-fill-aware-v1`) |
| Runtime config | `configs/config.yaml`, sha256 `97f6bbdd1bc7e90fab7dc8788194fd70bd03360fb1a3155b3aeed691703b4694` (same file on Helios and in release 4c013ba) |
| Session profile overrides | `docs/research/prereg/spx-fill-aware-v1-profile.json`: mid_walk entry and exit, $4.00 debit cap, $1.22/contract |
| Market data | `spx_subminute_v1` archive from `butterfly_spx_subminute_recorder` (5 s, gap side; both sides when gap direction is undefined), manifest hash verified on load |
| Scenarios | Two, fixed, both as in `comparison.py`: `wait_for_complete`, `trading_day_only`, `session_profile` entry, debit cap on, `live_ge_breakeven` arming, `raw` cadence; fill policy `touch_only` (**T**) and `mid_cross_deterministic` (**M**) |

Run each session exactly as follows (no other flags):

```bash
for FP in touch_only mid_cross_deterministic; do
  uv run python -m butterfly_guy.research fill-aware simulate \
    --subminute-dir data/spx-subminute --date "$D" \
    --profile-overrides docs/research/prereg/spx-fill-aware-v1-profile.json \
    --fill-policy "$FP" --scenario-id "prereg_v1_$FP" \
    --out reports/research/spx-fill-aware-prereg-v1 --run-id "${D}_$FP"
done
```

`run_metadata.json` records the effective session profile for every run.

## Cohort

A session counts when all of the following hold:

- It is on or after 2026-12-21.
- The live pilot activated with `OBSERVE=0`.
- The recorder manifest covers the session through the scheduled close.

Every eligible session is scored in date order. None is dropped after it is seen.

- **Operator manual closes** count toward (a) and (b) only. Their exit and P&L rows are reported separately.
- **Sessions that halted and then cash-settled** are kept and flagged.
- **Unresolved simulation outcomes** (`outcome_status='unknown'`, inadequate coverage, strikes outside the recorded set) are reported as unresolved. They are never booked as $0 and never removed.

The verdict is computed once, at the 15th scoreable automated session (N = 15). Interim
runs may only check that the pipeline works; they do not change any frozen item.

## Metrics and pass thresholds

Each metric is computed for T and M separately against confirmed live evidence (broker
fills, posted Schwab fees).

| # | Metric | Pass |
|---|---|---|
| a | Trade-action agreement: sim traded vs live traded (fill or confirmed no-entry) | ≥ 12 of 15 sessions |
| b | Entry, same fly: fill agreement, and signed error of (sim fill − live fill) per share | fill agreement ≥ 80 %; mean signed error within ±0.05; median absolute error ≤ 0.10 |
| c | Exit, same fly, automated exits: exit reason agreement; signal-time difference | reason ≥ 80 %; median abs Δt ≤ 60 s |
| d | Net cash P&L per automated session: sim net − live confirmed net | mean absolute error ≤ $50; mean signed error within ±$25 |

**Decision rule:**

- The fill policy with the smaller median absolute entry error (b) becomes the engine's default.
- If the two tie, `touch_only` (the conservative policy) is chosen.
- The engine counts as calibrated for SPX mid-walk research only if the chosen policy passes (a)–(d).
- A failing result is reported as FAIL with the first-divergence breakdown. No thresholds are revised after the fact.

## Known limits (stated before data)

- The recorder records only the gap-side chain around the strikes it discovers. A fly whose strikes fall outside that set is unresolved.
- `commission_per_contract` 1.22 is the configured estimate. Live P&L uses posted fees, so (d) includes any fee-estimate bias.
- Live entries depend on the bot's own quote timing (the ~2.6 s REST monitor), which the 5 s archive cannot see between ticks.
