# Combined F2 and R17 shadow reporting — 2026-12-23

The owner approved continuing both studies after the December 23 status review.
F2 remains exploratory and R17 retains its October 30 forward start. Both
registered scoring functions, thresholds, endpoint and early-stop rules are
unchanged. The original R17 scorer and registration are restored from
`35ff7bf`; F2 remains the reviewed scorer from `d14b4b9`.

The original v2 cohort manifest and both registered amendments are verified
using the cohort checkout's own verifier. The scoring runner also verifies
that the original VIX, settlement, configuration and pricing source files
and both scorer hashes remain unchanged. Every run checks the preserved
December 23 checkpoint and any existing combined-job ledger. R17 additionally
checks the original October 29 ledger. Inputs are hashed before and after
scoring. The database connections request read-only transactions.

The combined job writes `reports/vix_shadow/f2/` and `reports/vix_shadow/r17/`,
each with a hashed ledger, JSON summary and Markdown summary. Preserve
`reports/research/spx-vix-shadow-status-2026-12-23/` and the original shadow
archives. These directories are ignored by Git, so carry the evidence with
any future migration of the job.

## Operation on Zeus

The user timer `butterfly-vix-shadow.timer` runs weekdays at 19:40 local time,
after the v2 cohort update. It replaces the stale F2 timer and the former R17
schedule. The cohort checkout remains the source of the amended verification
and pricing dependencies.

Run both studies manually from the repository root:

```bash
PYTHONPATH=.worktrees/spx-prospective-v2/src \
  .worktrees/spx-prospective-v2/.venv/bin/python tools/vix_shadow_report.py
```

Check the timer and last run:

```bash
systemctl --user list-timers butterfly-vix-shadow.timer
systemctl --user status butterfly-vix-shadow.service
journalctl --user -u butterfly-vix-shadow.service -n 40 --no-pager
```

At the December 23 checkpoint F2 was at 45/60 qualifying trades (10 winners)
and R17 at 34/60 forward trades (9 winners). Both were collecting and all
five interim gates passed. The reports stop counting automatically at their
original endpoint or early drawdown stop. Review each completed study against
its original decision criteria. No strategy promotion is authorized by the
scheduled output.
