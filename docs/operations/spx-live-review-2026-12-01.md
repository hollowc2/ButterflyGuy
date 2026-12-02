# December 1 supervised SPX test: reporting and replay handoff

Local implementation only. Tested live source: `b7ee64a1e2c743c68aa36a5a3563b3bcfc596d39`.
Workspace HEAD at investigation: `2388addd514f5e457435bf71297553599247d8be`.
No deployments, service changes, broker operations, production database writes, or
strategy/risk/config/token changes were made. Existing research/rehearsal changes
were preserved. The pre-existing graph was archived before the required AST update
at `/tmp/butterfly-dec1-graph-before.tar.gz`.

## Evidence and reconciliation

Original evidence:
[`evidence.redacted.json`](../../reports/execution_audits/spx-live-2026-12-01/entry-review-20261201T1611/evidence.redacted.json),
SHA-256 `c961973cca24659a7a27b5ee23d5071de7b64d62d5552c004561cb39328ccaee`.
New read-only captures and derived outputs:
[`review manifest`](../../reports/execution_audits/spx-live-2026-12-01/reporting-replay-review-20261201T1640/manifest.json),
[`latest comparison`](../../reports/execution_audits/spx-live-2026-12-01/lifecycle-review-20261201T1810/paired.md).
These report files are local execution evidence; portable reduced fixtures live
under `tests/fixtures/execution/`.

The 7425/7465/7505 call butterfly bought at 3.85 and sold at 1.80 has **gross
P&L -$205.00**. Six VALID broker transactions reconcile opening cash of -$389.61
and closing cash of $175.39: **posted fees $9.22, net cash P&L -$214.22**.
Fees are $5.20 commission, $3.94 index-option fees and $0.08 regulatory fees;
each side totals $4.61. No estimated fee substitutes for missing broker evidence.

Both orders filled completely. Broker entered/close timestamps give approximately
one second for entry and 12 seconds for exit; the exit filled at its first 1.80 limit.
The computed signal-to-fill interval is approximately 13.2 seconds (about ±1 s,
because broker fill timestamps have one-second resolution). Paper fill times in
the comparison are modeled timestamps, not broker executions. Quotes at fill detection
followed execution; they do not establish execution-time NBBO.
The intraday session record reports an accepted exit notification, the one-trade
cap blocking further entries, and passing broker/database flatness checks. Those
checks do not establish completion of the scheduled final close-out.

## Confirmed defects and implementation

- Intraday live exit receipts and the paired comparison lacked actual fee/net
  reporting. The trade ledger stores gross option-point P&L for these closes.
  The account daily report already uses broker `netAmount`; live cash settlements
  already book net cash. Neither existing convention was changed.
- If prices or quantity are manually corrected after fee confirmation, reporting
  marks the cached cash result `stale`, leaves actual fees/net unknown and still
  delivers the receipt. Such a discrepancy requires manual reconciliation.
- `reports/trade_accounting.py` reconciles posted intraday cash only with exact
  signed opening/closing quantities, matching fill cash and explicit balanced fee
  evidence. Missing evidence remains pending; contradictory or ambiguous cash
  remains unavailable. A matching VALID transaction without fee items still has its
  leg quantities and directions validated, so it cannot hide excess or shared-leg
  activity; its missing fees only keep the result pending. Unrelated account trades are ignored; mixed transactions
  or repeated/shared-leg attribution are refused rather than guessed.
- The existing exit worker reads transactions for unresolved closed live trades
  from today and the preceding seven calendar dates (eight dates inclusive), within a
  15-second total reconciliation budget. It persists `metadata.broker_cash_pnl`.
  Pending fees retry after 15 minutes. Read failures have a distinct `read_error`
  status and back off from 15 minutes to at most one hour; contradictory attribution
  (`unavailable`) stops automatic reads for manual review. That transition logs one
  `exit_fee_manual_review_required` warning (trade ID only, no cash values), and the
  paired report flags `unavailable` or `stale` live fees. Confirmation requeues
  an already accepted receipt through the existing outbox as **BUTTERFLY FEE UPDATE**,
  with fees/net included. Its separate `exit_fee_update_accepted_at` preserves the
  original `exit_notification_accepted_at`. Delivery remains at least once. A stopped worker
  cannot reconcile later postings; older unresolved trades need a reviewed export.
- The evidence exporter adds a derived cash summary while retaining raw rows.
  Paired output shows fee status, net cash, snapshot/input differences, signal
  times, broker working time and quote observation times. Before-submit fill gaps
  are labeled as benchmarks that include working-time market movement.
- The paired report multiplied modeled per-spread paper commissions by quantity
  before scaling dollar results again. Reporting now removes each modeled fee
  once. Paper fills and their ledger P&L were not changed.
- The exit-parity diagnostic inferred a replay miss from any lower live mark.
  It now checks the effective configured threshold against both marks at the same
  live peak, and labels that limited comparison. Unknown thresholds remain unknown.
  This changes diagnostic output only; no replay or trading decision rule changed.

`butterfly_trades.pnl`, `daily_risk_state`, risk decisions and gross performance
comparison semantics remain intact. Paper commissions stay embedded in paper net
results. Provisional live settlements remain explicitly provisional.

## Reproduced differences and expected behavior

The real ranker reproduces live center 7465 versus collector center 7470 from the
captured per-width shortlists. Live used spot 7392.18; the collector used 7396.41
with a snapshot lag of 10.2686 seconds. Both produce the same 7465 VIX anchor.
The minute snapshot marks the live fly at 4.53, above the existing 4.00 entry cap;
the later selected live input marks it at 3.83. The collector's chosen 7470 fly
costs 3.72. Full raw entry chains were not captured here, so this reproduces the
shortlist ranking and one feasibility difference, not every rejected candidate.

The independently running paper bot also chose 7470, but used its own later input:
selection mark 3.29 and spot 7392.37. Paper and live entry-chain reads were 2.4043
seconds apart. Paper booked entry/exit at 3.13/1.27, for modeled net -$186.00;
normalized gross is -$176.80. Its signal preceded live by 8.9913 seconds.
The **-$28.20 gross difference is not slippage attribution** because these were
different instruments and paths. The live fly's own before-submit mark benchmark
is -$219.00 versus gross realized -$205.00; the $14 gap also includes market movement
while the orders worked and does not measure execution-time price improvement.

The read-only 16:40:09 UTC capture contains 191 live monitor observations (573 leg
rows) and ten minute snapshots. The runtime state machine on the held live fly's
recorded marks reproduces `drawdown_morning` at **15:09:24.763410 UTC**, value 1.60,
peak 4.10. The saved signal timestamp follows by 0.53 milliseconds.
The 15:09 minute snapshot marks 1.90 and is 24.7619 seconds older. Holding the live
peak fixed gives drawdowns of **60.9756% live versus 53.6585% snapshot**.

Using only the nine minute snapshots after the actual entry misses both the 4.10
peak and the triggering dip. No drawdown signal occurs before the captured path
ends. The 15:00:00 snapshot predates entry and must not become a held-position peak.
This is a demonstrated sampling/state limitation, not an identified replay-engine
defect. This bounded reproduction does not claim the minute path would never exit
later, or simulate a complete counterfactual session/fill.

The morning rule is a 60% drawdown from **total peak value**, armed after reaching
entry value, with one confirmation poll. A peak of 4.10 after a 3.85 entry means
only $25 of gross unrealized gain, but the trailing threshold is about 1.64.
The 1.60 signal correctly crosses it. The absolute cost-loss stop is disabled in
the recorded configuration. Consequently a briefly profitable position can close
at a substantial loss without violating this rule. No thresholds were optimized.

## Execution gaps, verification and next work

The existing offline suites already cover partial-fill/child-order rejection,
cancel-pending settlement budgets, ambiguous submits and intent persistence,
startup reconciliation, and restart refusal/recovery. They were rerun; no real
orders were used to manufacture these situations. This session establishes none
of those behaviors with actual broker events. New regressions focus on cash
matching, pending/unavailable fees, paper/settlement fee separation, late fee
receipts, and the captured entry/signal differences.

Initial verification was **2,263 passed, 71 skipped** with no disposable database.
After the independent review's lifecycle corrections, the full suite on a fresh,
loopback-only disposable TimescaleDB passed **2,304 tests with 36 unrelated NDX
skips**. All **18 exit-notification PostgreSQL tests** passed; a prior focused run
passed 79 tests. The test container used tmpfs storage and was removed afterward.
No production database was substituted. Updated commands, logs and hashes are in
the [lifecycle review manifest](../../reports/execution_audits/spx-live-2026-12-01/lifecycle-review-20261201T1810/manifest.json).
`ruff check .` and `git diff --check` passed. `graphify update .`
completed without LLM use; SQL extraction reports the existing missing
`tree_sitter_sql` dependency. The prior graph remains in the archive above.

Final session close-out is **pending**, separately from intraday flatness checks.
The later read-only timer/service observation is saved in
[`closeout-status.txt`](../../reports/execution_audits/spx-live-2026-12-01/reporting-replay-review-20261201T1640/closeout-status.txt).
Close-out is scheduled for 21:45 UTC / 13:45 Pacific; do not infer completion from
an inactive service's default zero exit status when it has no start timestamp.

The next bounded research question belongs to the existing
[monitor-cadence preregistration](../research/monitor-cadence-exit-design-plan.md):
on its qualifying, fully covered development cohort, does an already registered
confirmation arm improve the held-instrument outcome across the specified fill
models? Check post-exit coverage and cohort eligibility first. This inspected
December 1 trade is descriptive evidence, not independent validation; it does not
justify a new threshold search or reopening the closed chain-versus-quotes probe.

## Proposed deployment steps — separate authorization required

After disposable-DB checks and review, prepare a pinned release with rollback
evidence, obtain deployment approval, then follow the live runbook's flatness and
service gates. Validate confirmed/pending fee receipts, the paired comparison and
unchanged ledger/risk values after deployment. The eight-date reconciliation scan
can issue a labeled fee update for recent already-accepted live closes. No release,
restart, migration, production metadata backfill or outbound notification was
performed during this task.
