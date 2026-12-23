# R17 forward test (paper shadow) — 2026-10-29

R17 is the one lead that passed the pre-registered out-of-sample test
(`docs/research/spx-direction-vix-oos-preregistration-2026-10-29.md` on branch
`research/direction-vix-oos`, plan commit `4c72a35`, results commit `ae123c3`):

- **H-RG1 passed.** Skipping VIX < 17 helped on real 2020–21 options: +$6.7k
  stressed, p_better 0.99.
- **The 2003–2019 synthetic payoffs agreed** (B4 p 0.999, B5).

The owner asked for this forward test on 2026-10-29. This file fixes R17's definition and
its pass/fail rules before R17 has scored any forward session. R17 places no orders and
changes no runtime configuration.

## Definition

R17 is F2 (`docs/research/f2-shadow-registration-2026-10-02.md`) with the floor raised
from 16 to 17. Everything else is identical:

- **Entry:** exactly the live strategy's entry, as recorded by the frozen v2 prospective
  cohort `spx-prospective-v2-2026-10-02`.
- **Filter:** take the entry only when the latest `$VIX` at the decision time is at
  least **17.0** and no older than the config's `max_vix_age_seconds` (300 s).
- **Exit:** none. Hold to cash settlement against the official SPX close, valued with
  the runtime's `fly_settlement_value`.
- **Accounting:** the cohort's own entry fills for each model. Settlement has no closing
  order or fee. **Stressed marketable** is the primary model.

## Sessions

- **Forward sample:** sessions from **2026-10-30**, the first session after this file was
  fixed. The 2026-10-29 entry window (07:00–07:45 PT) had already passed.
- **Pre-start segment, 2026-10-02 → 2026-10-29: report only.** These sessions came after
  every dataset the rule was found or tested on, and R17 was not chosen from them.
  However, F2's daily reports, which overlap them, have been visible. They are shown
  separately and never count toward the endpoint or gates.

## Endpoint and gates (fixed now, judged only at the endpoint)

These are the same as F2's:

- **Endpoint:** 60 R17 trades, with at least 8 stressed winners.
- **Early stop:** R17 stressed drawdown above **$8,000**.
- **Pass requires all of:**
  1. R17 stressed net P&L > 0
  2. R17 stressed profit factor > 1
  3. R17 beats E0 on the same entries (stressed)
  4. Top-3 winners < 50% of gross stressed profit
  5. Max stressed drawdown ≤ $8,000

There are no interim decisions other than the early stop. Changing the rule, the floor,
the gates or the scoring makes a new study, and its count starts again. A pass permits
only a proposal to the owner; it changes nothing live by itself.

**Pace.** In 2022–26, VIX was ≥ 17 at about 45% of E0 entries. That's about 0.45 R17
trades per session, so 60 trades take about six months at average VIX. It could take
much longer if VIX stays low.

## Operation

- **Checkout:** `.worktrees/r17-shadow`, branch `research/r17-shadow-2026-10-29`, off
  `d14b4b9`. That is the reviewed F2 scorer's commit, so the shared pricing and query
  code matches the cohort manifest.
- **Scorer:** `tools/r17_shadow_report.py`. It writes
  `reports/r17_shadow/{ledger.jsonl,summary.json,summary.md}`.
- **Timer:** `butterfly-r17-shadow.timer`, weekdays at 19:40 Pacific, after the cohort
  update (18:30) and F2 (19:30).

Run it by hand with:

```bash
uv run --locked python tools/r17_shadow_report.py
```
