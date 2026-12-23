# Independent review 2026-12-15: remediation tracker

**Review:** [2026-12-15-independent-code-review.md](2026-12-15-independent-code-review.md).
It is saved unchanged from the reviewer's (Codex) final response in its 2026-12-15 session.
It was never written to the repository before this tracker.
**Reviewed revision:** `97c861a4` (application code identical to `main` `d351227`).
**Remediation branch:** `fix/independent-review-phase-1`, from `main` `d351227`.
Original Phase 1 status at the time of writing: local only. Later status is recorded below.

Each finding was checked against the source independently before any change. The review is
an input, not an authority.

## Classification summary

| ID | Review priority | Our severity | Classification | Phase | Status |
|---|---|---|---|---|---|
| 01 | Critical | High | Confirmed (one claim overstated) | 1–1F | **01L–01N fixed in 1F**. 01F still needs flat-account evidence before deployment. |
| 02 | Critical | High (conditional) | Confirmed | 1–1D | **Fixed in 1D**; Codex PASS |
| 03 | High | High (research) | Confirmed | 4 | **Unblocked and caught up through December 21**; December 22 awaits official settlement |
| 04 | High | High (research) | Confirmed | 5 | Fill-aware replay implemented; prospective calibration pending |
| 05 | High | High | Confirmed | 2 | **Fixed locally in 2B** |
| 06 | High | High | Confirmed | 2 | **Fixed locally in 2A** |
| 07 | High | Medium-high | Confirmed (consequences partly mitigated) | 1–1F | **Fixed in 1E, verified against PostgreSQL in 1F**. |
| 08 | High | Medium | Confirmed | 1 | **Provisioned and verified on Helios December 22** |
| 09 | High | Medium | Confirmed mechanism | 3 | Receipt-time replay implemented; incomplete timing evidence explicitly flagged |
| 10 | High | Medium | Partially confirmed | 2 | Fixed in merged PR #121 (contract identity and quote validation) |
| 11 | Medium-high | Medium-high | Confirmed | 2 | Fixed in merged PR #121 (detached secondary reporting) |
| 12 | Medium-high | Medium | Confirmed | 3 | Fixed: final-minute evidence or official daily close, strict opening-minute evidence |
| 13 | Medium-high | Medium | Confirmed. Requires owner decision on the canonical rule | 3 | **Fixed locally (strict `mark > entry`)** |
| 14 | Medium | Medium | Confirmed | 5 | **Fixed locally (net cash on confirmed fees)** |
| 15 | Medium | Medium | Confirmed | 1 | **Fixed** |
| 16 | Medium | Medium | Confirmed (mitigation overstated) | 1 | **Fixed** |
| 17 | Medium | Low | Confirmed (assessment, no defect) | 6 | Open |
| A1–A8 | — | Low–Medium | See §Additional findings | 6 | Open (**A5 fixed locally**) |

---

## Phase 1: live trading safety

### 01. Incomplete broker responses can transfer exit responsibility

- **Classification:** Confirmed. "Silently" is overstated: `_announce_operator_exit` notifies
  the operator of every handoff. The handoff is still permanent, and once it happens the bot
  stops managing exits, which on an unattended session amounts to an unmanaged fly.
- **Verification:** I confirmed four facts in the code.
  - `broker_option_positions` (`execution/order_manager.py`) read `{}`,
    `{"securitiesAccount": {}}`, a null `positions`, entries without an instrument, and
    missing or garbage quantities all as zero positions.
  - `get_orders_for_day` turned a non-list body into `[]`.
  - `PositionService._manual_close_fill` returned `operator_active=True` whenever the held legs
    differed from the fly, including all-zero, with no order evidence at all.
  - The monitor persisted that as `operator_exit`.

  The same parser feeds the deploy flatness gate (`tools/deploy_broker_flat_check.py`), the
  startup and runtime reconciler, and the pre-exit `_operator_exit_conflict` check. So the
  deploy gate had the same weakness for positions; the review only said it was strict for
  orders. An adjacent mechanism the review raised as a test case is also real. The first
  manual-close check runs on the monitor's first poll, right after the entry fill. A
  well-formed account read that does not yet show the new legs (position visibility delay)
  handed the exit off permanently.
- **Root cause:** a missing or unreadable field defaulted to "no position" (`or []`, `or 0`).
  And a change in positions was treated as operator evidence by itself.
- **Correction:**
  1. `BrokerStateUnknownError` (`data/schwab_client.py`).
  2. `broker_option_positions` raises it for a non-dict snapshot or account, a `positions`
     value that is null or not a list, an entry without an instrument type, an option without
     a symbol, or an option on our underlying without a readable quantity. Schwab leaves
     `positions` out of an account that holds none (see *Assumption* below). So a missing list
     still means flat, but only on an otherwise complete account record, i.e. one with a
     `currentBalances` object.
  3. `get_orders_for_day` raises it for a non-list body, matching the deploy gate.
  4. `_manual_close_fill` returns an unknown read as a *problem* with `operator_active=False`.
     It also requires order evidence for a handoff: a working order on the legs, or a filled
     `*_TO_CLOSE` order on them. Positions alone are only a problem. The existing
     repeat-then-alert path (`manual_close_unresolved` readiness plus Telegram) reports both.
  5. `_assert_broker_flat_before_entry` reads an unknown snapshot as "cannot be read"
     (entry blocked), as it already did for a fetch error.
- **Behavior with the fix:**
  - **Unknown read:** the bot keeps its exit. An exit attempt fails before any order:
    `_operator_exit_conflict` raises, and the monitor retries on the next poll, as it already
    did for a fetch error. The runtime reconciler marks the broker gate unsafe, blocks entries
    and raises `reconciliation_failure`.
  - **Position-only change:** no handoff at the monitor. If the bot signals an exit,
    `_operator_exit_conflict` re-reads the legs and refuses to send an order against legs it
    does not hold, handing off then.
  - **Operator orders:** unchanged.
- **Assumption (owner to confirm):** Schwab omits `positions` for a flat account and always
  includes `currentBalances`. Evidence: `AccountMonitor` (PR #102) requires
  `securitiesAccount.type` and `currentBalances.equity` from the same `get_account` call, and
  has run on paper since 2026-11-20. If the assumption were wrong, the result is fail-closed:
  entries blocked, gate refused, alert raised. It cannot hand off or open a position.
- **Files:** `data/schwab_client.py`, `execution/order_manager.py`,
  `services/position_service.py`.
- **Regression tests:** in `tests/test_review_20261215_phase1.py`:
  - 14 malformed snapshots raise.
  - 3 complete flat snapshots are flat.
  - Held legs are still read.
  - A non-list orders body raises.
  - The review's `{}` + `[]` reproduction keeps bot ownership and alerts once.
  - A visibility delay right after entry neither hands off nor alerts.
  - A leg-by-leg operator close still hands off.
  - `_operator_exit_conflict` raises unknown, not takeover.
  - The entry pre-check blocks.

  Elsewhere:
  - `tests/test_spx_live_test.py`: the exit ladder sends nothing on an unknown account, and
    sends nothing on flat legs with no orders.
  - `tests/test_deploy_broker_flat_check.py`: the deploy gate refuses `{}` and an empty
    account.
- **Existing test revised deliberately:**
  `test_unresolved_manual_close_alerts_once_and_never_trades[positions-only]` encoded the old
  rule (flat legs and no orders mean an immediate handoff). It now asserts no handoff, the
  same single alert and readiness flag, and that the bot's exit path runs. The two-close case
  still asserts a handoff. The deploy-gate fixture that passed `{}` as a "flat" account now
  passes `{"securitiesAccount": {"positions": []}}`.
- **Unintended consequences considered:**
  - Every caller of the parser now raises on bad data. They are startup reconcile (refuses to
    start), the runtime reconciler (unsafe gate), the deploy gate (refuses), the entry
    pre-check (blocks), the exit conflict check (no order, retry), the manual-close check
    (problem), and `gateway_cutover_flatness_audit` (fails). Every one fails closed.
  - Reporting callers of `get_orders_for_day` (`daily_report_card`,
    `report_broker_order_statuses`, `tools/report_spx_live_test.py`) now fail on a non-list
    body instead of reporting zero orders.
  - Not changed: the exit-time takeover is still permanent when positions alone disagree.
    Deferring the handoff to exit time gives a lagging account read minutes to catch up, and
    the conflict check never sends an order. The owner may still want to revisit it.
    **Superseded in Phase 1B:** that was the remaining defect; see below.
- **Status:** Fixed in Phase 1B. Phase 1 was incomplete (Codex re-review: FAIL).

### 02. Manual shutdown can race a live entry

- **Classification:** Confirmed (conditional; no evidence it has happened).
- **Verification:** `deploy/spx-live/stop-live.sh` checked broker and DB flatness and then
  stopped the container. Only the failed-activation path ran `spx_live_db halt-entries`
  (halt plus advisory-lock drain) first. `closeout.sh` was also flatness-only. Its 13:45 PT
  timer falls outside the 07:00–07:45 PT entry window, but the script itself does not enforce
  that.
- **Root cause:** the halt-and-drain sequence lived inline in `activate.sh` instead of being
  shared by every guarded stop.
- **Severity note:** after a stop, `STOPPED` silences `health.sh`. A fly that filled during the
  race would therefore be unmanaged *and* unwatched. High, though conditional.
- **Correction:** `halt_entries` in `common.sh` (shared with `activate.sh`, same messages and
  `ENTRY_HALT_FAILED` handling).
  - `stop-live.sh` halts and drains before the flatness reads. It refuses and notifies unless
    the drain succeeded and the broker and DB are flat.
  - `FORCE=1` keeps its emergency meaning: no halt, stop anyway.
  - `closeout.sh` halts and drains too, and leaves live running with an undrained entry.
- **Files:** `deploy/spx-live/common.sh`, `activate.sh`, `stop-live.sh`, `closeout.sh`,
  `README.md`.
- **Regression tests:** in `tests/test_spx_live_scripts.py`:
  - stop-live ordering: halt, then broker flat, then DB check, then stop.
  - stop-live refuses an undrained entry or a failed halt.
  - `FORCE=1` skips the halt.
  - Close-out halts before it stops.
  - Close-out with an undrained entry leaves live running.

  All existing activation-halt tests pass unchanged.
- **Unintended consequences:**
  - A guarded stop or close-out leaves the session's `daily_risk_state.halted=TRUE` in the
    live DB. That is intended: activation is one-shot per date, and exits never read the flag.
    Nothing in the paired report or the evidence export reads it.
  - A rehearsal (paper mode) takes no entry lock, so its "drain" is trivially immediate.
  - Scripts are copied per session release, so this applies to sessions prepared from this
    commit.
- **Status:** Fixed in Phase 1B. Phase 1 was incomplete (Codex re-review: PARTIAL).

### 07. A confirmed exit fill followed by a database failure can be swallowed

- **Classification:** Confirmed. The consequences are partly mitigated by the existing
  reconciler, which the review acknowledges.
- **Verification:** both the bot exit and `_record_manual_close` set `exited = True` and then
  called `close_trade`. An exception there, or a `False` result (which raised a plain
  `RuntimeError`), reached the generic `except Exception` handler. That handler only merged
  `exit_secondary_work_*` metadata, itself best-effort. The loop then ended normally.
  `entry_loop` saw a clean finish and reset `active_trade`.
  - **Live:** the runtime reconciler (15 s) then finds the OPEN row on a flat account and
    raises: "restart to repair" for a bot exit with a FILLED intent, or "broker is flat" for a
    manual close. That marks the gate unsafe and alerts. So in live this is detected, but late
    and as a generic reconciliation failure.
  - **Paper:** there is no such defence.
- **Root cause:** "broker fill confirmed" and "DB close committed" were not separate states.
  Fill persistence shared the error policy of secondary reporting.
- **Correction:** `PositionService._close_filled_trade`.
  - It retries only the guarded, idempotent `close_trade`: 3 attempts, 2 s apart.
  - When the close matches no OPEN row, it is accepted only if the row already holds this
    exit, i.e. an earlier attempt committed and its reply was lost. The price is compared at
    the column's `NUMERIC(10,4)` precision.
  - Otherwise it raises `ExitPersistenceError`. The monitor treats that like the other broker
    safety errors: readiness `broker_order_state_unsafe`,
    `monitor_stopped_unknown_broker_state` (which `health.sh` alerts on), and a re-raise.
  - `entry_loop` adds it to the paper halt set with the `reconciliation_failure` alert. Live
    already halts on any monitor error.
  - The broker order is never resubmitted.
  - Secondary work after the close stays best-effort.
- **Files:** `services/position_service.py`, `scripts/run_live.py`.
- **Regression tests:** in `tests/test_review_20261215_phase1.py`:
  - A retry succeeds with exactly one exit order.
  - A lost-reply commit is accepted.
  - DB down, no OPEN row, or a row closed at a different price each raise with one exit order,
    no risk P&L and an unsafe readiness flag.
  - The manual-close path raises the same way.

  In `tests/test_run_live.py`: the paper entry loop stops and alerts `reconciliation_failure`.
- **Unintended consequences:**
  - In live, the process exits through `LiveTradingHaltedError`, and `on-failure:3` restarts
    it. Startup reconcile then repairs a bot exit from its FILLED intent (existing
    `_repair_filled_exit_intent`), or refuses to start on an operator close with no intent.
    That is the existing "durable recovery required" path.
  - The retries add at most 4 s before the halt.
- **Residual (Phase 5):** `_record_exit_metrics` → `risk_engine.record_pnl` after a committed
  close is still in the generic handler. A failure there leaves in-process daily risk short
  until restart, when startup resyncs it from closed trades. This belongs with finding 14.
  **Resolved in Phase 1B:** the P&L now commits in the close statement itself.
- **Status:** Fixed in Phase 1B. Phase 1 was incomplete (Codex re-review: PARTIAL).

### 08. The live account confirmation is not independent

- **Classification:** Confirmed. Requires an owner decision.
- **Verification:** `infra/docker-compose.spx-live.yml` (and the XSP canary service in
  `infra/docker-compose.yml`) export
  `LIVE_EXPECTED_SCHWAB_ACCOUNT_ID="${SCHWAB_ACCOUNT_ID}"`. So
  `_assert_live_config_supported` compares a value with itself. The secondary concern is
  mitigated: paper (`app_spx`, which hosts the flatness check) and live both take
  `SCHWAB_ACCOUNT_ID` from the same `../.env` and the same `configs/config.yaml`. The flatness
  check and live therefore resolve the same configured account. What nothing proves is that
  this account is the *approved* one.
- **Severity:** Medium. A guard gives less assurance than its name implies; there is no
  active defect. `SchwabClientWrapper` still refuses to pick a default account.
- **Why not implemented:** a real fix needs a new, deployment-controlled source of the
  approved identity outside `.env`, and a matching activation step on Helios. That is an
  operational configuration change to an account guard. AGENTS.md reserves those for the
  owner, and changing the check alone would block every activation until Helios is changed.
- **Proposed design for the owner:**
  - Store a salted digest (not the number) of the approved account in a root-owned file that
    the release snapshot reads, e.g. `/opt/butterflyguy/live-approved-account.sha256`.
  - `run_live` compares it with the digest of the account it *resolved* from Schwab's
    account list (not the env string).
  - `deploy_broker_flat_check.py` prints the same digest for the account it checked.
  - `activate.sh` requires the three to match.

  No account identifier would be logged.
- **Status:** Implemented locally on `feat/spx-subminute-recorder` (opt-in until provisioned on Helios).
  - Added `src/butterfly_guy/core/account_guard.py` (`<salt_hex>:<sha256_hex>`, constant-time
    `hmac.compare_digest`, fails closed without logging raw account numbers) and
    `tools/generate_approved_account_digest.py`.
  - `SchwabClientWrapper` retains the broker-resolved `accountNumber` privately and enforces
    `verify_approved_account_file` / `verify_approved_account_digest` on both startup and token reload.
  - `run_live.py` fails closed when `LIVE_APPROVED_ACCOUNT_DIGEST_PATH` is set on live sessions and logs
    `approved_account_verified` with the salted digest only.
  - `tools/deploy_broker_flat_check.py` supports `--approved-account-digest` / `--approved-account-file`.
  - `infra/docker-compose.spx-live-approved-account.yml`, `deploy/spx-live/common.sh`, and
    `deploy/spx-live/activate.sh` require host digest file == `broker_flat` digest == live container
    resolved digest whenever `/opt/butterflyguy/live-approved-account.sha256` exists (or when
    `REQUIRE_APPROVED_ACCOUNT=1`).
  - Remaining Helios operator step: generate the root-owned `/opt/butterflyguy/live-approved-account.sha256`
    outside `.env` when ready to activate.

### 15. Entry advisory locks are not released on every exceptional path

- **Classification:** Confirmed.
- **Verification:** there were three leaks.
  1. `_acquire_entry_lock` checked a connection out and did not return it if
     `pg_try_advisory_lock` raised or was cancelled.
  2. The risk recheck under the lock (`risk_engine.can_trade`) had no release on an exception
     or a cancellation.
  3. The order block's `except Exception` skips `CancelledError`.

  Separately, once a broker entry fill returned, building the trade record ran *outside* the
  `try` that turns persistence failures into `AmbiguousOrderError`. Any exception there would
  surface as an ordinary entry-loop error. The next attempt's broker pre-check would still
  catch the position, but late.
- **Root cause:** release was attached piecemeal to some paths instead of to the lock's whole
  lifetime.
- **Correction:** the smallest change that fits the existing structure:
  - `try/except BaseException` around the lock query and the risk recheck, releasing through
    the existing `_release_entry_lock_quietly`. The pool reset drops a lock the failed query
    might have taken.
  - The order block catches `BaseException`.
  - Building the trade record moves into the persistence `try`, so any post-fill failure is
    `AmbiguousOrderError`.
  - Cancellation during persistence releases the lock and re-raises; startup reconcile repairs
    the fill.

  The existing rule that an unlock error never masks the broker error is preserved. Paper
  takes no lock and is unaffected.
- **Files:** `services/trade_service.py`. The re-indent is whitespace only; see
  `git diff -w`.
- **Regression tests:** in `tests/test_review_20261215_phase1.py`:
  - A lock-query failure or cancellation returns the connection.
  - A risk-recheck failure or cancellation releases the lock with no order.
  - A cancelled order releases the lock.
  - A malformed fill is `AmbiguousOrderError` with no insert, and the lock is released.

  Existing lock tests pass unchanged.
- **Unintended consequences:** releasing on cancellation could in principle let a concurrent
  `halt-entries` drain succeed while an order is working. In-process cancellation only happens
  at shutdown, though, and the process exit drops the connection, and the lock with it,
  anyway. The scripted stops drain *before* they stop the container.
- **Status:** Fixed.

### 16. Startup verification can succeed before trading readiness

- **Classification:** Confirmed. The review's mitigation is overstated.
- **Verification:** `verify_live` required the `live_trading_starting` log line and `/health`.
  `run_live` logs that line before the DB, startup reconcile, recovery and risk sync, and
  clears the `starting` readiness reason only after them (`set_readiness(None)`). The review
  says `health.sh` mitigates this. It checks `/ready` only with `CHECK_READY=1`, which
  defaults to `0` by an owner decision (1f094ee). So by default nothing checked readiness.
- **Correction:** `verify_live` also requires `/ready` (HTTP 200) after the existing
  `WAIT_SECONDS` (120 s) wait. On failure it reports the reason body, and the existing
  failed-verification path (halt, drain, stop only if flat) runs. `/health` stays the liveness
  check. `CHECK_READY` is left opt-in for periodic alerts.
- **Files:** `deploy/spx-live/common.sh`, `README.md`.
- **Regression tests:**
  - `test_activation_requires_readiness_not_just_a_live_metrics_port`.
  - `test_health_ready_check_is_opt_in…` is scoped to the health runs, since activation now
    calls `/ready` by design.
- **Unintended consequences:** an activation whose startup takes over 120 s, or which hits any
  not-ready reason (e.g. `entry_loop_repeated_failures`) in that window, now fails
  verification. It then stops only when drained and flat. A healthy start needs seconds.
- **Status:** Fixed.

---

## Phases 2–6: original verification and subsequent updates

### 05. Entry walk can restart after its stopping condition (Phase 2)

- **Classification:** Confirmed.
- **Verification:**
  - `docs/research/entry-mid-walk-plan.md` says an unpriceable locked fly means "no trade that
    day".
  - `attempt_entry` keeps `locked` and `walk_started` as locals. It breaks out, logs
    `entry_exhausted` and returns `None`.
  - `entry_loop` calls it again after 15 s, so a new walk, possibly on a different fly, can
    start.
  - The entry window is checked at the top of `attempt_entry`, not before each submission.
- **Correction:** a session-scoped terminal walk outcome, persisted in the decision log or
  intents so that it survives a restart, plus a window recheck before each submit. This
  changes when the bot trades, so the owner confirms the plan's intent first.
- **Tests:** an exhausted walk, then another loop iteration, places no order.

### 06. Pricing report can issue a misleading CONTINUE (Phase 2)

- **Classification:** Confirmed.
- **Verification:** in `tools/spx_live_pricing_report.py`:
  - `exit_row` drops trades with no `exit_ladder_steps` or `exit_price`.
  - `late` is False when `signal_time` is missing.
  - `verdicts` returns `CONTINUE` when no row is late.

  Also, `pending_exit` is re-merged on every signal, so a retried exit overwrites the first
  signal time.
- **Correction:** an `INDETERMINATE`/`REVIEW` verdict whenever any bot-signalled exit lacks
  timing evidence, or is unresolved, failed or recovered. Keep the first signal time, e.g. by
  not overwriting `pending_exit.signal_time`. This affects how the pilot is authorized.
  **Recommended before the next live session.**

### 10. Contract identity insufficiently validated (Phase 2)

- **Classification:** Partially confirmed.
- **What is confirmed:**
  - `select_strike_contract` returns a singleton without checking settlement.
  - Position valuation and repricing key on strike and type, not on the held symbols.
  - `_extract_quotes` defaults missing fields.
- **What is unconfirmed:** practical exposure. The runtime requests 0DTE `$SPX` chains by
  expiration, and a lone AM-settled contract at a strike on a PM expiration was not shown to
  occur.
- **Correction:** require each later observation to carry the held symbol, and reject a
  mismatch or missing fields before the state machine.

### 11. Position monitoring starts after secondary entry work (Phase 2)

- **Classification:** Confirmed.
- **Verification:** `attempt_entry` awaits metrics, decision logs, the chart (DB plus render)
  and `notify_entry` (aiohttp timeouts of 10–15 s) before returning. Only then does
  `entry_loop` create the monitor task.
- **Correction:** return the record once it is persisted, and queue the reporting.

### 03. Prospective experiment stalled by early-close handling (Phase 4)

- **Classification:** Confirmed in source.
- **Verification:**
  - `MIN_END_OF_DAY_DATA_TIME = dt.time(15, 0)` gates held-to-close simulation
    (`backtest/simulation_engine.py` lines 462 and 644).
  - `run_prospective_execution.py` stops at the first deferral (by design).
  - `research/exits.py` derives its cutoff from the session close.
  - The cohort ledger state (39 sessions, 11-27 deferred 13 times) is on branch
    `cohort/spx-prospective-v2-2026-10-02` and was not re-inspected here.
- **Correction:** this is a research-governance decision as well as a code fix, and needs a
  registered amendment. Do not edit the frozen ledger.

### 09. Recorded timestamps can precede data availability (Phase 3)

- **Classification:** Confirmed mechanism, magnitude unmeasured.
- **Verification:** the collector stamps spot and VIX with the pass-start `snapshot_time` and
  records `event_ts` and `age_s` alongside.
- **Mitigation already present:** the timing metadata needed for an availability-time replay
  is already stored.

### 12. Paper settlement can use an invalid closing observation (Phase 3)

- **Classification:** Confirmed (paper and the paper fallback only).
- **Verification:** `final_regular_session_close_from_candles` accepts any regular-session
  candle, and `_settlement_spot_price` falls back to a current spot quote. Live provisional
  settlement already requires the final minute.

### 13. Restart can change the exit decision (Phase 3)

- **Classification:** Confirmed. Requires an owner decision on the canonical rule.
- **Verification:**
  - `_update_state` arms at `pnl_ratio == 0`.
  - The monitor persists a peak only when it exceeds the last persisted value, which starts
    at entry. So a peak exactly at entry is never saved.
  - The restart code's own comment says it should restore "ever at or above entry".
  - The simulator requires `peak > entry`.
- **Decision needed:** whether breakeven arms. That choice changes research parity either way.
- **Status:** Fixed locally on `feat/spx-subminute-recorder`. Owner selected strict `mark > entry`:
  - `src/butterfly_guy/position/state_machine.py` keeps `pnl_ratio <= 0` in `ProfitState.LOSS` so
    `_ever_in_profit` arms strictly above entry.
  - `src/butterfly_guy/services/position_service.py` restart recovery uses `recovered_peak > trade.entry_price`.
  - `src/butterfly_guy/research/fill_aware/position.py::_PolicyProfitStateMachine` preserves
    pre-Finding-13 `live_ge_breakeven` semantics for historical replay ablations alongside `strict_gt_entry`.

### 04. Historical execution models diverge from current trading (Phase 5)

- **Classification:** Confirmed.
- **Verification:** `research/simulate.py:166` decides exits on `e.cost + commission`, then
  re-prices the decided trade. It is valid as fixed-decision sensitivity, and the review
  correctly says to keep it and label it.
- **Correction:** a separate fill-aware replay is new research tooling.

### 14. Risk accounting mixes gross and net P&L (Phase 5)

- **Classification:** Confirmed.
- **Verification:** live intraday `pnl = exit_price - trade.entry_price` is gross.
  `get_weekly_pnl` sums `pnl`, and fee reconciliation writes metadata only. The live max debit
  (4.00, one lot) is bounded separately. NDX paper is not.
- **Decision needed:** the owner decides which measure the limits use. No limit values change.
- **Status:** Fixed locally on `feat/spx-subminute-recorder`. Reconciles risk state and P&L queries to
  confirmed net cash without changing limit thresholds or rewriting `butterfly_trades.pnl`:
  - `RiskQueries.get_weekly_pnl` and `RiskQueries.get_recent_closed_pnls` use confirmed, non-stale
    `broker_cash_pnl->>'net_pnl_usd'` for live intraday rows, falling back to `pnl * 100 * quantity`.
  - `ExitNotifications._reconcile_fees` atomically deducts `actual_fees_usd` from
    `daily_risk_state.realized_pnl` once via `risk_fees_reconciled` and updates `halted`/`max_loss_hit`
    when `max_daily_loss` is breached.
  - `run_live._startup_realized_pnl` uses confirmed, non-stale `trade_accounting(t)["net_pnl_usd"]`
    so restarts never revert `daily_risk_state.realized_pnl` back to gross.

### 17. Accumulated complexity (Phase 6)

- **Classification:** Confirmed as an assessment. Module sizes are verified.
- Phase 1 extracted only `_close_filled_trade` and `halt_entries`, the boundaries this fix
  needed. Any further extraction should follow the behavioural tests, as the review says.

## Additional findings (Phase 6)

| ID | Finding | Verification | Classification |
|---|---|---|---|
| A1 | `rr_max` is soft | `butterfly_selector.py`: `[... <= rr_max] or pool` | Confirmed; intent unclear → owner decision |
| A2 | NDX can use stale VIX | VIX freshness is checked only under `vix_width_buckets`. NDX uses `strike_selection_method: VIX` with no buckets | Confirmed (paper only) |
| A3 | Cross-width ranking uses default settings | `width_selection.py` builds `ButterflySelector(None)` unless `prefer_rr_at_or_above_target` | Confirmed mechanism; no current impact (no config overrides `rr_*`) |
| A4 | XSP floor-wing exception applies to any leg | `position_quote_recovery.py` | Confirmed; `recover_held_quotes` defaults to False and is not set in configs |
| A5 | Exit fill evidence overwrites entry evidence | Both write top-level `broker_fill_evidence`; `close_trade` merges `metadata ‖ $7` | **Fixed locally**: `trade_service.py` writes `entry_broker_fill_evidence` and `position_service.py` writes `exit_broker_fill_evidence` alongside `broker_fill_evidence` |
| A6 | Multi-row recovery adopts the first row | `run_live.py` `open_rows[0]` | Confirmed; reconcile refuses most multi-row states first |
| A7 | Simulator exit floor 0.05 | `simulation_engine.py` `max(0.05, …)` | Confirmed |
| A8 | Mixed mark conventions | not traced in full | Partially confirmed |

## Assessment of the review

- Accurate on mechanism for every finding checked.
- It overstates two points:
  - "Silently" in 01: the handoff is announced to the operator.
  - The `health.sh` mitigation in 16: the readiness check is opt-in and off by default.
- It understates two:
  - In 01, the deploy gate shared the same lenient position parser.
  - The position-visibility case in 01 happens with *well-formed* responses, not just
    malformed ones.
- Its Phase 1 grouping in §12 differs from the assignment's. It includes 05 and 06 and leaves
  out 15 and 16. 05 and 06 are the next-most-urgent items for the live pilot.

## Phase 1 verification (2026-12-15, local only)

- **Baseline on `main` `d351227`:** `uv run pytest` 2368 passed, 77 skipped.
  `uv run ruff check .` clean.
- **Branch:** `uv run pytest` 2421 passed, 77 skipped. `uv run ruff check .` clean.
- **Skipped tests:** the 77 skips are the same DB-backed integration tests as the baseline.
  No database was used.
- **Red check:** the source and deploy changes were stashed and the new and revised tests run
  against the original code.
  - All 36 regression tests in `test_review_20261215_phase1.py` failed for the expected
    reasons.
  - So did the 10 new or revised tests in the deploy-gate, live and script modules.
  - The guard tests (behavior that must not change) passed on both.
- **Not run:**
  - `graphify update .`: the binary is not installed on this workstation.
  - Anything against Schwab, Helios, Docker or a database.

## Phase 1B: corrections after Codex's review of Phase 1 (2026-12-15, local only)

Codex reviewed `117f73a` with the real components and simulated broker and DB responses.
Its verdicts were 01 FAIL, 02 PARTIAL, 07 PARTIAL, 08 DEFERRED, 15 PASS and 16 PASS, and it
asked for changes. I checked each claim against the code before changing anything. Every
reproduction it reported was real. One commit per finding, on the same branch:

| Commit | Finding |
|---|---|
| `60151c8` | 01: exit ownership needs operator order evidence |
| `996b90c` | 02: guarded stops drain only their own session |
| `906d4a9` | 07: an exit fill is saved once, with its P&L, by identity |

### 01. Phase 1B: confirmed, all three sub-findings

- **01A, confirmed.** Phase 1 moved "positions alone are not operator evidence" into the
  monitor's periodic check only. The exit ladder's pre-submit check
  (`OrderManager._operator_exit_conflict`) still returned "held legs no longer match" and
  raised `OperatorExitTakeoverError`. So one transient flat read at exit time made a
  permanent, persisted handoff. Phase 1's visibility-delay test mocked `execute_exit`, so it
  could not see this. Phase 1 also added a `(FLAT, [])` takeover case to
  `test_exit_ladder_never_submits_against_an_operator_close`, which encoded the defect.
- **01B, confirmed.** The ladder's check looked only for *working* orders. The monitor's
  `held == expected` branch returned before it considered filled closing orders. So an
  operator's FILLED close that Schwab's positions did not show yet let a bot exit through.
- **01C, confirmed:**
  - `{"securitiesAccount": {"currentBalances": {}}}` parsed as flat.
  - The entry guard ignored partial fills, missing statuses and unmapped statuses.
  - The exit guard ignored missing and unmapped statuses.
  - Startup reconciliation and the deploy gate already refused both. The live guards were
    the inconsistent ones.
- **Root cause:** two copies of the ownership decision with different rules, and no shared
  status vocabulary between reconciliation and the live guards.
- **Correction (`execution/order_manager.py`, `services/position_service.py`):**
  - New `operator_exit_evidence()`, used by both the monitor and the ladder. Ownership
    transfers only on:
    - a non-bot order on the legs with an active status, or
    - a closing order on the legs that executed after this trade's entry fill.

    A closing order that executed before the entry closed an earlier fly and is ignored.
    Positions are never evidence.
  - A missing or unmapped status on an order on the legs raises `BrokerStateUnknownError`,
    and so does a closing fill whose execution time cannot be read or placed after the entry.
    "Unmapped" uses `KNOWN_ORDER_STATUSES`, the same set reconciliation maps.
  - The ladder: if legs differ with no operator evidence, it raises `BrokerStateUnknownError`.
    No order is sent and nothing is persisted. The monitor catches it, keeps the exit and
    retries on the next signal.
  - Its periodic check alerts once if the mismatch repeats (`manual_close_unresolved`). A
    successful bot exit clears that readiness flag.
  - `execute_exit` takes the trade's `entry_time`, which the monitor passes.
  - Entry guard: blocks on any order (not the bot's) that is active, including partial fills,
    or whose status is missing or unmapped.
  - Account snapshots with no `positions` list are flat only if the account has a non-empty
    `type` and a finite numeric `currentBalances.equity` or `liquidationValue`.
- **Evidence for the account rule:**
  - **Verified in this repository:** live reads of this same endpoint (`fields=positions`)
    carry `securitiesAccount.type` and a numeric `currentBalances.equity`.
    `AccountMonitor.parse_margin_equity` requires both, and it would have alerted without them.
  - **Assumption, not verified here:** that Schwab leaves out `positions` for an account with
    none rather than sending `[]`. No recorded or sanitized flat-account snapshot exists in
    the repository. The data-source samples always show the list.
  - If Schwab sends `[]`, the fallback is never used. If the assumption is wrong, a truly flat
    account reads as unknown: entries are blocked and the deploy gate refuses. Nothing is ever
    sent.
    **Corrected in Phase 1C (Codex 01F):** that is only half the case. If Schwab *always*
    sends `[]`, the fallback is reached only by incomplete responses, and one that kept `type`
    and a balance would be accepted as flat. The two cases cannot be told apart from the
    response, so the fallback is an unverified operational assumption, not a fail-closed
    one. See Phase 1C.
  - **Owner action:** capture the key names only (no values) of one flat-account snapshot to
    settle it.
- **Ownership across restarts:** unchanged. The handoff is persisted as `operator_exit`
  metadata and restored by `_recovered_trade_record`.
- **Regression tests:** `tests/test_review_20261215_phase1b.py`, 47 tests. The ownership
  tests run the real monitor against a real `OrderManager` sharing one simulated Schwab
  account; only the exit quote is stubbed.
  - Codex's 01A reproduction: held, then a transient flat read, then held. No handoff, one bot
    exit order after recovery, no alert.
  - A persistent leg mismatch: one alert, no order while it lasts, then the bot exits once
    Schwab agrees and the alert clears.
  - Codex's 01B reproduction: a filled operator close with stale held legs. No bot order, a
    handoff, and the fill is adopted once the legs clear. The monitor-side variant is tested
    too.
  - Genuine operator evidence: a working order, a pending cancel, and an edited order whose
    replacement filled.
  - A closing order from before the entry, or on other legs, leaves the exit with the bot. A
    historical close cannot explain flat legs.
  - Six missing or unmapped status shapes (top level and child): no exit order, no handoff,
    one "broker state unknown" alert. Entry blocks on the same shapes and on partial fills,
    but not on final statuses.
  - Account snapshots: nine incomplete ones (including Codex's) are unknown; three complete
    ones are flat. Entry and exit both block on an incomplete one.
  - A closing fill with no execution time, or a trade with no entry time, is unknown.
  - A legitimate handoff survives a restart with the real ladder.
  - The ladder ignores the bot's own orders.
  - `tests/test_deploy_broker_flat_check.py`: the deploy gate refuses Codex's account.
- **Tests revised deliberately:**
  - `test_exit_ladder_never_submits_against_an_operator_close`: the `(FLAT, [])` case now
    expects `BrokerStateUnknownError`, not a takeover. The operator-close cases pass an entry
    time.
  - `run_live_monitor` and `_restarted_trade` fixtures: trade 500 now has a real entry fill
    time, as every live trade does.
  - One Phase 1 test passes the new `entry_time` argument.
- **Red evidence:** against `117f73a`, 31 of the 47 new tests failed for the expected
  reasons:
  - a handoff with reason "held legs no longer match";
  - a bot `place_order` after an operator fill;
  - an unknown status that let an order through;
  - a historical close that handed off;
  - an account parsed as flat.

  The other 16 are guards and pass on both versions. The deploy-gate case also failed on
  `117f73a`.
- **Unintended consequences considered:**
  - While an exit is blocked as unknown, each poll's exit signal repeats the ladder's chain,
    account and order reads. That is one extra chain read per poll for as long as the
    mismatch lasts.
  - A real operator order in a Schwab status reconciliation does not map (for example
    `AWAITING_MANUAL_REVIEW`, `PENDING_REPLACE`) now blocks bot exits and alerts instead of
    handing off. That is conservative: no duplicate order and no silent transfer. The operator
    resolves it.
  - The entry guard can now block on an unrelated order with an unmapped status anywhere in
    the account. That is consistent with startup reconciliation, which already refused it.
- **Residual risk:**
  - If positions stay wrong with no order evidence (for example the operator closed by
    phone), the bot keeps the exit, sends nothing and alerts. The operator must resolve it.
    Settlement then needs broker evidence, as before.
  - An edited operator order whose replacement filled hands off, but is not adopted
    automatically: adoption still needs a top-level FILLED fly order. The existing
    "unresolved" alert covers it.
- **Status:** Fixed. Codex's three reproductions now pass.

### 02. Phase 1B: confirmed, plus the close-out exit status

- **Verification, confirmed:**
  - `stop-live.sh` and `closeout.sh` read `DATE` and `LIVE_DB` from `session.env`, but
    `compose stop app_spx_live` stops whatever live container is running.
  - With a stale `session.env`, the halt drained the wrong date's advisory lock, read
    flatness and stopped the other session's bot with exit 0.
  - `closeout.sh` also exited 0 when the halt itself failed.
- **Root cause:** the scripts never checked that the running container was the session they
  were configured for. Activation checks this, but only at start.
- **Correction (`deploy/spx-live/common.sh`, `stop-live.sh`, `closeout.sh`, `README.md`):**
  - `IDENTITY_ENV` comes from the session's own `EXPECT_ENV`: role, database, paper/live
    mode, and the live-test date, or the observe date for `OBSERVE=1`.
  - `check_live_session` reads the running container's ID and environment in one `docker
    inspect`. It refuses on any mismatch or an unreadable container. For a rehearsal, which
    has no live-test date, the session date must also be today (UTC, as activation uses).
  - Both scripts call it before halting anything. `same_live_container` re-checks the ID just
    before the stop, so a container replaced during the checks is not stopped.
  - The advisory-lock mechanism is unchanged. `FORCE=1` still skips every check.
  - `activate.sh`'s failure path is unchanged: it stops only the container it just started
    and verified.
- **close-out outcomes:**

  | Case | Exit | Notification |
  |---|---|---|
  | Halted, drained and flat | 0 | Stopped |
  | Halted and drained, not flat (e.g. settlement not posted) | 0 (unchanged) | "not flat yet" |
  | Halt failed | 1 (was 0) | "entry halt FAILED, new entries may still be ENABLED" |
  | Halted, but an admitted entry did not drain | 3 | "admitted entry did not finish" |

  - Identity mismatch, a replaced container, a failed stop, artifact or notification
    failure: exit 1.
  - Flatness is read only after a successful drain.
  - stop-live refuses with exit 1 and names the reason in its alert.
- **Late-session and observe sessions still work:**
  - A live bot left running past its session is stoppable when `session.env` names the same
    date: identity matches, and the date need not be today.
  - Observe and rehearsal sessions stop normally with matching identities.
- **Regression tests (`tests/test_spx_live_scripts.py`):** 29 new tests and one revised.
  Both scripts are tested under each mismatch:
  - Codex's stale session date;
  - a stale container;
  - a wrong role;
  - a wrong database;
  - the wrong paper/live mode;
  - an `observe` session.

  In each, nothing is halted or stopped, and the alert says REFUSED. Also tested:
  - an unreadable container;
  - a container replaced mid-check;
  - a rehearsal whose date is not today;
  - the normal live, late-session, observe and rehearsal paths, each draining its own date
    and database;
  - `FORCE=1` against a mismatched container;
  - a close-out whose halt failed, or that is drained but not flat.

  Revised: `test_closeout_with_an_undrained_entry_leaves_live_running` now expects exit 3 and
  the undrained message, not "not flat yet".
- **Red evidence:** against `117f73a`, 20 of the 30 new or revised tests failed. Every
  mismatch case stopped the wrong container with exit 0, and the failed halt exited 0.
  - Two tests first failed for a test-side reason (a duplicate `REHEARSAL` argument). Two more
    over-counted activation's `check` calls. After those fixes, all four were re-run against
    the original scripts and failed for the expected reasons.
  - The other 10 are guards and pass on both versions.
- **Operational compatibility:**
  - The scripts are copied into each session's release, so this applies to sessions
    prepared from this branch.
  - A close-out that refuses on identity exports no evidence. The container keeps running
    and its logs are preserved.
  - Nothing touches `app_spx`.
- **Status:** Fixed.

### 07. Phase 1B: confirmed

- **Verification, confirmed:**
  - `_close_filled_trade` accepted any CLOSED row for the trade whose `exit_price` matched.
    A bot fill at 0.50 (15:00, trailing drawdown) was therefore "recovered" onto an operator
    close at 0.50 (15:05), and `record_pnl(20.0)` ran again.
  - `record_pnl` ran as a separate statement after the close. A committed close followed by
    a failed P&L write left the day's risk P&L short until restart.
- **Root cause:** a filled exit had no stored execution identity, and its risk P&L was not
  in the same transaction as the close.
- **Correction (`db/queries.py`, `risk/risk_engine.py`, `services/position_service.py`):**
  - `TradeQueries.close_trade(..., pnl_dollars=, max_daily_loss=)` runs one statement: the
    guarded `UPDATE butterfly_trades ... WHERE status = 'OPEN'` in a CTE, plus the
    `daily_risk_state` upsert. Its halt rule matches `RiskEngine.record_pnl`: halted and
    `max_loss_hit` at `-max_daily_loss`, never cleared.
  - This follows the repository's own `finalize_provisional_settlement`. Without
    `pnl_dollars`, the old statement runs unchanged (startup repair, the settle tool, other
    callers).
  - Every filled exit stores `exit_order_id`: the bot's broker order ID, the operator's
    order ID, or `PAPER`.
  - On a close that matches no OPEN row, the read-back accepts the row only if its
    `exit_order_id`, `exit_reason`, `exit_time` and `exit_price` match this execution
    (`exit_price` at `NUMERIC(10,4)` precision). Anything else raises
    `ExitPersistenceError`, the existing stop-for-reconciliation path.
  - Bot, operator, paper and cash-settlement closes all book P&L this way.
    `_record_exit_metrics` now only clears the committed exposure (new
    `RiskEngine.clear_committed_exposure`) and updates the gauges.
  - Only the DB statement is retried; the broker order never is.
- **Why no migration:** the `(trade_date, underlying)` primary key that `ON CONFLICT` needs
  exists since migration 003. `exit_order_id` is a metadata key. Startup still rebuilds
  `realized_pnl` from closed trades, after the startup repair.
- **Policy preserved:**
  - The dollar amount is the same `trade_pnl_dollars(pnl, quantity)` that `record_pnl`
    received.
  - The loss limit is `config.risk.max_daily_loss`, the object `RiskEngine` uses.
  - No fee, limit or gross/net change (finding 14 is untouched).
- **Regression tests (`tests/test_review_20261215_phase1b.py`, 16 tests):** a fake store
  models the single statement, including commit-then-lost-reply. The broker side is the real
  `OrderManager`. Tested:
  - A transient failure, a commit with a lost reply, or both, record the P&L exactly once
    with one broker order.
  - A row already closed by this execution is accepted with no further P&L.
  - Six different closes are rejected with no P&L and an unsafe readiness flag: Codex's
    reproduction, then a different order ID, reason, time or price, and a legacy row with no
    identity.
  - A persistent DB failure makes three attempts, books no P&L, and stops.
  - A committed close whose replies are all lost still holds its P&L exactly once.
  - Duplicate recovery calls book the P&L once.
  - Operator and paper exits after a lost reply book it once.
  - The SQL is one guarded statement carrying `pnl_dollars` and `max_daily_loss`.

  Also added `tests/integration/test_database_smoke.py::test_exit_close_books_its_risk_pnl_once_in_the_same_statement`
  for the real DB: it creates the risk row, a retry adds nothing, the halt triggers at the
  limit, and a failed risk write rolls back the close. It is skipped locally without
  `CI_DATABASE_URL` and **has not been run**.
- **Tests revised deliberately:**
  - Tests that asserted `record_pnl` after an exit now assert `pnl_dollars` on the close and
    that `record_pnl` is not called: `assert_manual_close_recorded`, two Phase 1 tests, and
    `tests/integration/test_exit_notifications_db.py`.
  - `test_record_exit_metrics_converts_contract_pnl_to_dollars` became
    `test_exit_close_records_contract_pnl_in_dollars`. It checks the same dollar conversion
    (−1.25 × 2 lots = −$250), now where it happens.
  - The Phase 1 lost-reply row now carries the execution identity.
- **Red evidence:** against `117f73a`, 14 of the 16 new tests failed. Codex's case did not
  raise; the P&L was not in the close; there was no stored identity. The 2 that pass on both
  versions are guards.
- **Residual risk:**
  - `RiskEngine.record_pnl` has no production caller left, but is kept for its unit tests.
  - The new SQL has been read against the schema and `finalize_provisional_settlement`, but
    not executed: no database was used.
  - A close row written before this branch has no `exit_order_id`, so it is never adopted as
    "this exit". That fails closed.
- **Status:** Fixed.

### Phase 1B verification

- `uv run pytest`: **2514 passed, 78 skipped** (Phase 1 baseline 2421 passed, 77 skipped).
  - The 93 new passing tests: 63 in `test_review_20261215_phase1b.py`, 29 script tests and
    one deploy-gate case.
  - The one new skip is the real-DB close test above, which needs `CI_DATABASE_URL`.
  - The 3 warnings are the pre-existing `fork()` deprecation warnings.
- `uv run ruff check .`: clean.
- **Not run:**
  - any DB-backed integration test;
  - `shellcheck` (not installed; `bash -n` passed);
  - `graphify update .`;
  - anything against Schwab, Helios, Docker or a database.


## Phase 1C: corrections after Codex's review of Phase 1B (2026-12-16, local only)

Codex reviewed `e0f8442`. Its verdicts: 01 PARTIAL, 02 PARTIAL, 07 PARTIAL; 08 still
deferred; 15 and 16 PASS. It asked for changes and repeated all ten of its earlier
reproductions; all now pass. I checked each new claim against the code before changing it.
Every claim reproduced or was confirmed by reading.

| Commit | Finding |
|---|---|
| `bfe6a57` | 01: the bot's own orders and unclear orders never hand off |
| `811c4dc` | 02: stop the verified container; unknown is not "absent" |
| `5208c74` | 07: no empty execution identity; a sound rollback test |

### 01. Phase 1C

- **01D, confirmed (merge blocker).** `execute_exit` created `own_order_ids` fresh on each
  call, and the monitor passed `set()`.
  - Codex's reproduction: the bot sent ORD1, cancelled it, and Schwab confirmed CANCELED.
    A transient flat read interrupted the ladder. The next ladder run saw order history still
    list ORD1 as WORKING, took it for the operator's order, and handed the exit off for good.
  - The same held for the bot's entry order listed as working.
  - Phase 1B's own-order test passed the ids in by hand, so it never exercised the callers.
  - **Root cause:** the identity of bot orders lived in a local variable, while the durable
    copy (each intent's `broker_order_id`) was never consulted.
- **01E, confirmed.** `operator_exit_evidence` skipped any filled order that was not purely
  `*_TO_CLOSE`, so the bot could send an exit beside it. That covered a missing instruction,
  a roll that closes and opens, a closing order with an opening child, and an opening fill.
  An order whose legs could not be read never intersected the fly, so it was skipped too.
  - **Root cause:** one test ("is this a complete close?") served both to block a bot order
    and to adopt a fill. The second needs strong evidence; the first should not.
- **Correction (`execution/order_manager.py`, `services/position_service.py`):**
  - `OrderManager.bot_order_ids()` returns every order id this process sent plus every
    durable intent's `broker_order_id` for the session. The ladder (each step) and the
    monitor pass it in.
    - Unreadable intents raise `BrokerStateUnknownError`.
    - Live exits already need the intent DB to submit, so this adds no new dependency.
  - Bot orders are never operator evidence:
    - final and never executed, or the bot's own entry: ignored;
    - still working, with an unknown status, or a closing fill after the entry that the
      ladder never adopted: `BrokerStateUnknownError`, meaning no order, no handoff, and an
      alert if it persists.
  - Ownership moves only on a readable operator order on the legs that is working, or an
    all-closing fill after the entry. These block the bot's order without a handoff:
    - any other operator fill on the legs after the entry (mixed, opening, or with an
      unreadable instruction);
    - any active order whose legs cannot be read;
    - any order with an unknown status.

    Adoption still requires a FILLED order that closes exactly the fly.
  - The decision table Codex asked for:

    | Evidence | Decision |
    |---|---|
    | Readable operator order: working, or a clean close after entry | Hand off |
    | Bot order not final, unknown, or an unadopted fill | Block, keep, alert |
    | Bot order final and unexecuted, or the bot's entry | Continue |
    | Positions only, or an unclear order on the legs | Block, keep, alert |
- **Regression tests (`tests/test_review_20261215_phase1c.py`, real monitor and real ladder
  on one simulated broker):**
  - Codex's exact 01D sequence: no handoff, and a second bot order (ORD2) only once history
    agreed.
  - A previous process's bot orders, known from intents, in four states: exit working,
    entry working, unadopted fill, unmapped status. Each blocks with an alert and never
    hands off.
  - Final bot orders let the bot exit.
  - Unreadable intents are unknown.
  - Six unclear operator orders block without a handoff, with an alert.
  - Two harmless unclear orders (never executed, or executed before the entry) let the bot
    exit.
- **Tests revised deliberately:**
  - `test_exit_ladder_ignores_its_own_unsettled_order` expected a *second* exit order while
    history still listed the bot's first as WORKING. That is Codex's duplicate-submission
    risk. It is now `test_exit_ladder_never_resubmits_beside_its_own_order_still_listed_working`:
    one order, then `BrokerStateUnknownError`.
  - The Phase 1B own-order test now expects a block, not `None`.
  - Callers use the new `_operator_exit_conflict(candidate, quantity, entry_time)` signature.
  - The `_service` fixture's mock order manager gained `bot_order_ids`.
- **Red evidence:** against `e0f8442`, 12 of the 16 new tests for this finding failed. The
  01D test showed the handoff reason "an operator order is working on the fly's legs" for
  ORD1. The other 4 are guards and pass on both versions.
- **Trade-off for review:** if order history lags a cancel the per-order endpoint has
  already confirmed, the ladder now stops instead of sending the next step. The next exit
  signal starts a new ladder at step 0, so for `mid_walk` exits a persistent lag would keep
  re-pricing at the first step. The alternative is to trust the bot's own per-order
  confirmation over the history. That is what Phase 1 effectively did, and it is the
  duplicate-submission risk Codex objected to, so I chose the block. If live data shows
  history lagging, the narrow fix is to wait inside the ladder for history to agree, within
  the existing post-cancel settle budget.
- **01F (flat-account fallback), corrected documentation, no code change:** see the
  correction under Phase 1B's 01. The response cannot distinguish "Schwab omits `positions`
  when flat" from "an incomplete response that kept `type` and a balance".
  - **Owner action before deployment:** capture the key names only (no values) of one flat
    live-account snapshot.
  - If it shows `positions: []`, remove the fallback so that a missing list is always
    unknown.
  - If it shows the list omitted, keep the fallback and record that incomplete responses
    are an accepted, documented risk.
- **01G:** Codex agrees with blocking and alerting on unmapped operator statuses. Unchanged.
- **Status:** Fixed, pending Codex re-review. 01F awaits owner evidence.

### 02. Phase 1C

- **02A, confirmed.** `stop_live` ran `compose stop app_spx_live`, which acts by service
  name. A container replaced after `same_live_container` (Codex: while logs were saved) was
  stopped without being drained, with exit 0.
- **02B, confirmed.** `running()` piped `docker ps | wc -l`, so a failed listing printed
  `0`. stop-live and close-out then exited 0 as "nothing to close out". This predates
  Phase 1B.
- **02C, confirmed.** Both flatness checks exit 1 for "not flat" and for "could not read",
  so close-out reported an auth failure or DB outage as "not flat yet", with exit 0.
- **Correction (`deploy/spx-live/*`, `tools/deploy_broker_flat_check.py`,
  `scripts/spx_live_db.py`):**
  - A guarded stop runs `docker stop <LIVE_ID>` on the container `check_live_session`
    verified. It then confirms that container's `State.Running` is false. A replacement
    under the same name is never touched: the stop fails and alerts. `FORCE=1` and the
    activation rollback still stop by service (no identity was verified there).
  - `running()` prints nothing and fails when `docker ps` fails. stop-live and close-out
    exit 1 with an alert. `health.sh` (`!= 1`) and `activate.sh` already treated anything
    but the expected value as a problem.
  - Both checks now exit 3 for "read fine, not flat":
    - the broker check: a position or an active order (`NotFlatError`); unknown statuses
      stay a failure;
    - `spx_live_db check`: an open trade or intent, with the schema at head and no
      disallowed paper rows.

    Any other failure stays non-3.
  - `live_flat_for_stop` returns 0, 3 or 1 accordingly. close-out maps them:
    - 3: "not flat yet", exit 0;
    - 1: "could not read whether ... flat", exit 1, with its own alert.

    stop-live refuses on either.
- **close-out exit statuses now:**

  | Outcome | Exit |
  |---|---|
  | Stopped, or read as not flat yet | 0 |
  | Docker, identity, halt, flatness-read, stop, artifact or notification failure | 1 |
  | An admitted entry did not drain | 3 |

- **Regression tests (`tests/test_spx_live_scripts.py`, `tests/test_deploy_broker_flat_check.py`,
  `tests/test_review_20261215_phase1c.py`):**
  - Both guarded stops stop exactly `["stop", "<verified id>"]`.
  - Codex's replaced-during-logs sequence: the replacement keeps running, exit 1, "did not
    stop".
  - A failed `docker ps` gives exit 1 with a Docker alert, nothing halted or stopped, for
    both scripts.
  - An unreadable broker or DB check gives close-out exit 1, "could not read".
  - A read non-flat broker or DB gives exit 0, "not flat yet".
  - The deploy gate exits 3 for positions and active orders, and still raises for
    unmapped or missing statuses.
  - `spx_live_db check` returns 0, 3, 3, 1, 1 for flat, open trade, open intent, schema not
    at head, and paper rows.
- **Harness and tests revised deliberately:**
  - The fake `docker` gained `stop <id>`, `inspect {{.State.Running}}` by id, a failing
    `ps`, and a container replacement while logs are saved. Its stop honors `stop_rc` for
    both kinds of stop.
  - The paper-untouched invariant allows `stop` only on a non-paper id.
  - The two drained-but-not-flat close-out tests now use exit 3 for "not flat", since 1 now
    means a read failure.
  - `test_failed_stop_keeps_health_monitoring_on` fails the stop through `stop_rc`.
  - The two deploy-gate tests expect `SystemExit(3)` where they expected a `RuntimeError`
    for confirmed positions and active orders.
- **Red evidence:** against `e0f8442`, 14 of the 21 new or revised tests failed: 7 script
  tests, 5 deploy-gate tests and 2 exit-code tests. The other 7 are guards and pass on both
  versions.
- **Compatibility:**
  - `spx_live_db` runs from the candidate image (`compose run spx_live_db_tool`). With an
    image built before this commit, a non-flat live DB still exits 1, so close-out would
    report "could not read" (exit 1) instead of "not flat yet". That is conservative: the
    bot keeps running, but the alert is louder. Sessions on an image built from this branch
    behave as tested.
  - The broker check is read from `$REL/tools`, so it follows the session's release.
- **Status:** Fixed, pending Codex re-review.

### 07. Phase 1C

- **07B, confirmed.** `parse_broker_fill` substitutes `""` for a missing order id, and
  `_row_holds_exit` matched an empty id against an empty stored id.
- **07C, confirmed by reading.** The rollback case's `close(third, 1e12)` set the trade's
  own `pnl` to 1e10, past `NUMERIC(10,4)`. The UPDATE could fail before the risk write was
  ever reached, so the test did not prove that a risk-write failure rolls back the close.
- **07D, accepted.** The startup exit repair is a separate accounting path. The startup
  `SET` compensates for it, but it was untested, and Phase 1B's "every filled exit stores
  an identity" overstated it: the repair stored none.
- **Correction (`services/position_service.py`, `scripts/run_live.py`,
  `tests/integration/test_database_smoke.py`):**
  - `_row_holds_exit` requires a non-empty order id.
  - The monitor does not adopt an operator closing fill that has no broker order id. It
    reports "closing fly order has no broker order id" as an unresolved manual close (alert
    and readiness), and the bot sends no order. The fill evidence stays in the broker's
    order history.
  - A live bot exit's id always comes from `place_order`.
  - Paper keeps `PAPER`.
  - `_repair_filled_exit_intent` stores `exit_order_id` from its intent's
    `broker_order_id`.
  - The startup realized-P&L sum is now `_startup_realized_pnl` (same expression).
  - Rollback test: the day's risk row starts at 999000, then a close of $2,000 runs (trade
    `pnl` 20.0, valid). Only the risk total (1,001,000) overflows `NUMERIC(10,4)`. It
    asserts that:
    - the trade stays OPEN with no `exit_price`, `pnl` or queued notification;
    - the risk row is unchanged;
    - after the risk total is reset, the same close succeeds once and a retry adds nothing.
- **Regression tests:**
  - An empty-id fill with a matching empty-id row raises `ExitPersistenceError` with no
    P&L.
  - An operator close with no order id is escalated, not adopted.
  - A repaired exit is counted once by each startup sum, stores `exit_order_id`, and a
    second repair refuses.
- **Red evidence:** against `e0f8442`, all 3 new tests failed. The integration test cannot
  run here.
- **Still not verified:** the new SQL and both real-DB tests (`test_exit_close_books_*`,
  `test_exit_notifications_db`) have **never run against PostgreSQL**. Run them under
  `CI_DATABASE_URL` on a disposable database before merge.
- **Status:** Fixed in code, pending the real-DB run and Codex re-review.

### Phase 1C verification

- The full suite and ruff ran in a clean worktree at `5208c74`, with that worktree's
  `src/` first on `PYTHONPATH`.
  - Another session is editing this checkout in parallel and left uncommitted changes in
    `src/butterfly_guy/services/trade_service.py`, `src/butterfly_guy/strategy/entry_selection.py`,
    `tests/test_trade_service.py` and `graphify-out/`. They are not part of this work and
    were neither staged nor run.
- `pytest`: **2547 passed, 78 skipped**, 3 pre-existing `fork()` warnings (Phase 1B: 2514
  passed, 78 skipped).
  - The 33 new passing tests: 24 in `test_review_20261215_phase1c.py`, plus 9 script tests.
    The revised tests replace earlier ones one for one.
  - The skips are unchanged: DB-backed integration tests.
- `ruff check .`: clean.
- **Not run:**
  - DB-backed integration tests;
  - `shellcheck` (not installed; `bash -n` passed);
  - `graphify update .`;
  - anything against Schwab, Helios, Docker or a database.


## Phase 1D: corrections after Codex's review of Phase 1C (2026-12-16, local only)

Codex reviewed `1bb8269`. Its verdicts: 01, 02 and 07 PARTIAL; 08 deferred; 15 and 16 PASS.
It repeated every earlier reproduction, and all pass. It also set the completion criteria
for merging this branch:

- the P0 and P1 items below;
- a real PostgreSQL run;
- nothing beyond them (05, 06, 08, 13 and 14 stay separate).

I checked each new claim against the code first. All reproduced.

| Commit | Finding |
|---|---|
| `b6068a8` | 01: keep the exit walk through lagging history; prove ownership |
| `5160d36` | 02: only a verified stop is bound to an id |
| `6f29d2b` | 07: execution identity is never blank or contradictory |

### 01. Phase 1D

- **01H, confirmed (merge blocker).** This was the trade-off I flagged in Phase 1C, and
  Codex quantified it.
  - **Symptom:** with one stale order-history read after each cancel the order-status
    endpoint had already confirmed, `mid_walk` re-sent the mid (0.50) every time. It never
    reached the bid (0.30), outlived the 300 s timeout, and readiness stayed healthy. This
    repo's run of the same simulation sent 91 orders at 0.50 before it was stopped.
  - **Root cause:** the walk position (`submissions`), anchors, trace and deadline were
    local to each `execute_exit` call. Phase 1C made the ladder stop, rather than send, on
    unknown broker state, so every stale read restarted the exit from scratch.
- **01I, confirmed.** `order_ids()` of an order with no id is empty, which never
  intersects the bot's ids, so the order was classified as the operator's. A stale, id-less
  copy of the bot's own cancelled order handed the exit off.
- **01J, confirmed.** Adoption checked status, symbols, the sorted quantity ratio and
  execution arithmetic, but not each contract's side or quantity, nor credit versus debit.
  Reversed sides, swapped per-contract quantities, and a debit close were all booked as a
  +$20 close.
- **Correction (`execution/order_manager.py`, `services/position_service.py`):**
  - **Bounded in-ladder settle.** Each step reads the broker before pricing. On
    `BrokerStateUnknownError` it waits up to `EXIT_STATE_SETTLE_SECONDS` (= the existing
    15 s post-cancel budget), re-quoting every second.
    - It never sends beside an unresolved order.
    - The walk advances only when an order is actually priced to send, never while state
      is uncertain.
  - **Exit episode per trade.** One episode holds the walk position, anchors, trace and
    original deadline.
    - An unknown state that outlasts the settle budget ends the call but keeps the episode,
      and the next signal resumes it.
    - A fill, the deadline, a takeover or a halt ends it.
    - The configured timeout now bounds the whole exit. Past it, `execute_exit` returns
      `None`, the monitor's existing "EXIT ORDER FAILED" path, and the next signal starts a
      new episode.
  - **Stall escalation.** The monitor alerts once when an exit has gone 30 s
    (`EXIT_STALL_ALERT_SECONDS`) without a settled step while broker state is unknown:
    readiness `exit_blocked`, Telegram and Discord. A fill or takeover clears it.
  - **First signal kept.** An interrupted exit keeps its first `pending_exit` signal time,
    so elapsed-time evidence starts from the original decision (relevant to finding 06).
  - **Three-way ownership:**

    | Ids on the order | Ownership |
    |---|---|
    | A usable id matching a bot order (this process, or any durable intent) | The bot's |
    | A usable id that matches no bot order | The operator's |
    | Missing or blank ids, or bot ids mixed with others | Unknown: block, keep, alert |

    Blank ids are normalized to no id everywhere (`order_ids`, `parse_broker_fill`, sent
    ids, intent ids).
  - **`closes_exactly()`.** A close is adopted only if it closes every held contract on its
    own side for its own quantity (deduplicated by `legId`) and, for the long fly, for a
    `NET_CREDIT`. A non-matching close still blocks bot orders (the operator acted) but is
    escalated as an unresolved manual close and books nothing.
- **Regression tests (`tests/test_review_20261215_phase1d.py`).** The 01H tests run
  Codex's experiment with:
  - the real monitor and `OrderManager`, and `mid_walk` pricing;
  - bid 0.30, mark 0.50, ask 0.70, 4 steps, 20 s retries, a 300 s timeout and 2 s polls;
  - a simulated clock, and a simulated account whose history lags confirmed cancels.

  They cover:
  - **Control (no lag):** 0.50, 0.45, 0.40, 0.30, filled.
  - **One stale read per cancel:** the same four limits, filled in under 300 s, no alert,
    ready.
  - **Lag past one settle window:** the next signal resumes at the next price, with the
    same four limits.
  - **History that never agrees:** one order only, one stall alert, readiness
    `exit_blocked`, no close.
  - **Deadline:** the episode keeps its original deadline across interruptions, and
    `None` arrives at 300–318 s.
  - **01I:** the id-less stale bot order produces no handoff and the walk completes.
    Missing, empty and blank ids are unknown; mixed ids are unknown.
  - **01J:** reversed sides, swapped quantities and a debit close are not adopted and are
    escalated, with the handoff kept. A blank-id close is not adopted.
- **Tests revised deliberately:**
  - The shared `run_live_monitor` sets the in-ladder settle budget to 0: its polls take no
    simulated time, and the settle wait is tested on the simulated clock instead.
  - The direct ladder test `test_exit_ladder_never_resubmits_beside_its_own_order_still_listed_working`
    sets it to 0 too.
  - The `_service` fixture's mock order manager gained `exit_stalled_seconds`.
- **Red evidence:** against `1bb8269`, 13 of these tests failed. 01H's showed 91
  submissions at 0.50 where four were expected, and the never-agrees test showed no alert.
  The no-lag control and a fixture check are guards and pass on both versions.
- **Residual risk:**
  - A stall now alerts at 30 s; a real broker outage longer than that still blocks exits
    until it clears or the deadline ends the episode.
  - The episode lives in process memory. A restart starts a new episode, while startup
    reconciliation refuses any bot order still working.
- **Status:** Fixed, pending Codex re-review. 01F still needs owner evidence; Codex agreed
  it is a deployment prerequisite with no further parser change until then.

### 02. Phase 1D

- **02D, confirmed.** `stop_live` stopped by id whenever `LIVE_ID` was set, and `FORCE=1`
  and the activation rollback never set it. A `LIVE_ID` inherited from the caller's
  environment therefore redirected the emergency stop, and the script reported success
  while the live bot kept running.
- **02E, confirmed.** After the verified container stopped, a replacement now running
  under the live name went unnoticed. `STOPPED` was written, and `health.sh` stopped
  watching.
- **Correction (`deploy/spx-live/*`):**
  - `stop_live [id]` takes its target as an argument:
    - stop-live passes the verified id, or nothing with `FORCE=1`;
    - close-out passes the verified id;
    - activation passes nothing (stop the compose service).
  - `common.sh` clears `LIVE_ID` (and `STOP_FAIL`) after `session.env`.
  - After an id stop, a container running as the live name, or a Docker failure to check,
    fails the stop. `STOP_FAIL` goes in the alert, the replacement is untouched, and no
    `STOPPED` is written.
- **Tests:** an inherited `LIVE_ID` under `FORCE=1`, under the activation rollback, and
  under both guarded stops; and a replacement appearing after the stop, for both scripts.
- **Red evidence:** against `1bb8269`, 4 tests failed. The 2 inherited-id tests for the
  guarded stops pass on both versions, because the identity check already overwrote it.
- **Status:** Fixed, pending Codex re-review.

### 07. Phase 1D

- **07B (whitespace), confirmed.** `"   "` passed the empty check for adoption and for
  row matching. It is now normalized as no id: adoption is covered in finding 01's commit,
  row matching here.
- **07D, confirmed.** `_repair_filled_exit_intent` stored the intent's id unchecked: a
  missing id became `""`, and a contradictory one was stored as given. It now refuses
  without a non-blank intent id, or when the fill names a different order. Startup then
  fails for manual reconciliation. A fill payload without its own id still uses the
  intent's.
- **Tests:** blank identity never matches a saved row; the repair refuses a missing, blank
  or contradictory id; the repair keeps a matching id, or the intent's when the payload has
  none.
- **Red evidence:** against `1bb8269`, 4 tests failed; the 2 consistent-identity cases are
  guards and pass on both versions.
- **07A/07C:** unchanged and accepted by Codex by inspection. **The real PostgreSQL run is
  still outstanding.** I am not authorized to use a database. It is the last P1 item:
  `CI_DATABASE_URL=... uv run pytest tests/integration` on a disposable database.
- **Status:** Fixed in code, pending the PostgreSQL run and Codex re-review.

### Phase 1D verification

- Run in a clean worktree at `1bb8269`, with only this phase's files copied in, so none of
  the other session's uncommitted `trade_service.py`, `entry_selection.py` or
  `test_trade_service.py` edits were included.
- `pytest`: **2574 passed, 78 skipped**, 3 pre-existing warnings (Phase 1C: 2547 / 78).
  The 27 new tests are 21 in `test_review_20261215_phase1d.py` and 6 script tests.
- `ruff check .`: clean.
- **Not run:** PostgreSQL integration tests, `shellcheck` (not installed; `bash -n`
  passed), `graphify update .`, and anything against Schwab, Helios, Docker or a database.


## Phase 1E: corrections after Codex's review of Phase 1D (2026-12-16, local only)

Codex reviewed `5ebd299`. Its verdicts:

| Finding | Verdict |
|---|---|
| 02 | PASS, accepted as complete: "leave these scripts alone" |
| 15, 16 | PASS |
| 01, 07 | PARTIAL |
| 08 | Deferred |

Every Phase 1D reproduction passes. Codex limited the remaining work to four code items and
one verification:

- 01K, 01L and 01M;
- 07E;
- a real PostgreSQL run.

Everything else is out of scope. I checked each claim against the code; all reproduced.

| Commit | Finding |
|---|---|
| `f453c1f` | 01: a failed broker read is unknown state; strict deadline |
| `78dc0d1` | 07: a broker response naming another order is not its fill |

### 01. Phase 1E

- **01K, confirmed (merge blocker).**
  - **Symptom:** in Codex's run, 15 orders went out at 0.50 and none reached the bid; no
    stall alert fired and readiness stayed healthy. A persistent outage never escalated.
  - **Root cause:** `SchwabClientWrapper._retry` raises `RuntimeError` once its attempts are
    exhausted. The pre-submit checks in `_operator_exit_conflict` passed that straight
    through. Only `BrokerStateUnknownError` kept the exit episode, so a failed read dropped
    the episode, and the monitor logged a generic error.
- **01L, confirmed.** The deadline was checked before the step and inside the settle wait,
  but not after a slow successful read. A read that finished at 302 s let a 0.45 order go
  out against a 300 s budget.
- **01M, confirmed.** The stall alert claimed "No exit order is working". That is exactly
  what is uncertain when it fires, and it could prompt a duplicate manual close.
- **Correction (`execution/order_manager.py`, `services/position_service.py`):**
  - **01K:** a failed account or order-history read in `_operator_exit_conflict` (read-only,
    before any order) becomes `BrokerStateUnknownError`. The bounded settle wait, the kept
    episode and the stall escalation now apply to it too.
    - Only those two reads are wrapped. Post-submit ambiguity keeps `AmbiguousOrderError`.
    - The monitor's broker check reports a failed read as a "broker state unknown" problem
      instead of losing the poll.
  - **01L:** the deadline is checked again after the reads, before pricing, intent or order.
    Past it, the exit fails (`None`): the existing path, where a later signal may start a
    new exit.
  - **01M:** Codex's wording. Order state is uncertain, new submissions are paused, the bot
    keeps the exit, and the operator should verify positions and working orders before
    intervening.
- **Regression tests (`tests/test_review_20261215_phase1e.py`, on the Phase 1D simulator):**
  - An exhausted order-history read, or account read, after each cancel: still 0.50, 0.45,
    0.40, 0.30, filled, no alert, ready.
  - A persistent history outage: one order, one stall alert, readiness `exit_blocked`.
  - Failed pre-submit reads raise `BrokerStateUnknownError`.
  - The monitor check survives a failed read, and the exit still runs that poll.
  - A read ending at 302 s admits no order and the exit fails by its deadline.
  - The alert wording.
- **Red evidence:** against `5ebd299`, all 7 tests for this finding failed.
- **Status:** Fixed, pending Codex re-review.

### 07. Phase 1E

- **07E, confirmed.**
  - **Symptom:** a FILLED response naming `DIFFERENT` for requested `ORD1` was booked as
    `ORD1`'s exit at +$20.
  - **Root cause:** `parse_broker_fill` used `order_id or order.get("orderId")`, so a
    requested id silently overrode a contradicting response. Startup repair already
    refused this.
- **Correction:** `_check_response_order_id` normalizes both ids and raises
  `BrokerFillError` when the response explicitly names a different order.
  - It runs in `parse_broker_fill`, `_wait_for_fill` and `_check_post_cancel_fill`, before
    the response updates the intent's broker status.
  - An omitted or blank response id keeps the requested one.
  - `BrokerFillError` is the existing post-submit halt.
- **Test fixture revised deliberately:** the sanitized 11-19 payload's
  `"orderId": "REDACTED"` placeholder is mapped to the polled order id (ORD1) when loaded.
  Schwab's real read named that order. The 28 tests that use it failed only on the
  placeholder, and their status semantics are unchanged.
- **Regression tests:**
  - A different id is rejected (padded ids included).
  - An omitted, blank or padded matching id is accepted.
  - A contradicting response is rejected before any intent update, on both the fill-poll
    and post-cancel paths.
  - End to end: a bot exit whose fill names another order halts with no close and no P&L.
- **Red evidence:** against `5ebd299`, 4 of these tests failed. The 3 accepted-id cases
  are guards and pass on both versions.
- **Still outstanding:** the real PostgreSQL run (07A/07C). Codex recommends that the owner
  authorize a disposable, isolated local PostgreSQL/TimescaleDB with synthetic data only,
  and no Helios, production databases, credentials, trading containers or broker. It has
  not granted that itself, and neither has the owner, so it was not run.
- **Status:** Fixed in code, pending the PostgreSQL run and Codex re-review.

### Phase 1E verification

- Run in a clean worktree at `5ebd299`, with only this phase's files copied in; the other
  session's uncommitted edits were excluded.
- `pytest`: **2588 passed, 78 skipped**, 3 pre-existing warnings (Phase 1D: 2574 / 78).
  The 14 new passing tests are all in `test_review_20261215_phase1e.py`.
- `ruff check .`: clean.
- **Not run:** the PostgreSQL integration tests, and anything against Schwab, Helios,
  Docker or a database.

## Phase 1F (2026-12-16, local only)

Codex took over at `e2eedac` with a draft test file from Claude Code. All seven draft
cases failed. The account-read mocks needed a correction because returning an exception
as data exercises the malformed-account path. The revised tests raise the exceptions.
The three groups below failed before their respective fixes and passed afterwards.

### 01L — Exit deadline after preparation · PASS · `4244827`

The ladder now checks the clock after the final awaited preparation, before counting,
tracing or placing the order. In the simulated 300-second episode, the second intent
started at 299 seconds and returned at 302. Only the initial 0.50 order went out.
The 0.45 order was never sent. The same guard works at exact expiry after quote recording
without an intent store.

The local cancellation only matches a SUBMITTING exit with no broker order ID. It records
`deadline_before_submit` and leaves the broker status empty. A write error or unexpected
row count raises `IntentPersistenceError` for reconciliation. The real database test
confirmed the next exit can take the active slot and a submitted order cannot be canceled
through this path. The terminal-order test clock now advances on submission instead of
counting clock reads.

The deadline bounds one exit episode. The existing monitor can start a fresh episode
on a later signal. The replay did so at 304 seconds.

### 01M — Exit ownership in periodic alerts · PASS · `cd87013`

Two failed reads with no handoff now set `broker_state_unknown` and warn that the bot
can resume. After recovery the simulated bot submitted once, booked the exit and cleared
the warning. A persisted operator takeover still suppresses orders and uses
`manual_close_unresolved`. Neither message instructs a manual database close.
The Phase 1 and SPX tests now distinguish these two readiness reasons.

### 01N — Broker read errors in exit notifications · PASS · `6b9fa04`

The monitor and ladder share the account and order-history read path. Alerts carry
the operation, trade ID, exception type and recognized HTTP status. A synthetic HTTP 403
previously exposed the account URL and response body. Neither appeared in the captured
Telegram or Discord messages after the fix. This change covers periodic and stalled-exit
notifications. The underlying API client's internal retry logging remains unchanged.

With exhausted retries after each cancellation, the simulated exit still walked
0.50 → 0.45 → 0.40 → 0.30 and filled in 72 seconds. A persistent outage produced one
order, one stall alert, no booked exit and `exit_blocked`.

### 07 and 01L — Disposable database verification · PASS

The [CI database test selection](../../.github/workflows/database-smoke.yml) ran against
the committed code at `6b9fa04`. **44 passed, 0 failed, 0 skipped**. This includes
`test_exit_close_books_its_risk_pnl_once_in_the_same_statement`, the cash settlement
transaction test, intent fault tests and the new unsent-exit test. The risk overflow
rolled back the close and notification together. A subsequent successful close and
duplicate retry booked P&L once. The loss threshold still halted the risk day.

Docker was inactive. An isolated rootless Bubblewrap container ran the CI image
`timescale/timescaledb:2.30.1-pg16` (PostgreSQL 16.15, TimescaleDB 2.30.1). The tests
and database shared a private loopback network. The harness verified a random cluster
identifier, server address and port, database, user and versions before running pytest.
Only synthetic data and temporary credentials were used. The container exited cleanly
and the in-memory cluster was discarded. No existing database or trading service was used.

### Phase 1F verification

- A Git archive lacked history, so 15 offline tests failed at `git rev-parse HEAD`.
  Repeating the full suite in a clean local clone of `6b9fa04` resolved all 15 without
  changing the tests. **2,568 passed, 109 skipped, 3 warnings**.
- All 30 SPX research cases skipped for a missing cache passed with the offline cache
  mounted read-only. The 44 database passes cover 42 additional skips and two cases
  already counted in the full run.
- **2,640 distinct tests passed, 0 failed, 37 skipped** across the runs. The remaining
  30 NDX PostgreSQL cases require a separate binary fixture, six require private NDX
  snapshots and one requires the Grafana test database setting.
- Ruff and `git diff --check` passed. Graphify ran in a separate snapshot to preserve
  unrelated graph edits. Its optional SQL parser was unavailable.
- No strategy parameters, trading limits, deployment scripts or original review text
  changed. No push, merge or deployment. The previous Phase 1 merge blockers have
  passed their checks. Before a live session, resolve 01F and review the outstanding
  pilot findings, including 05, 06 and 08.

## Phase 2 handoff review of Phase 1F

Reviewed `e2eedac..72b153f` and followed the exit ladder, broker-read and monitor
paths against the committed implementation. The original checkout matched the expected
baseline. Phase 2 uses a separate worktree based on that commit.

| Finding | Verdict | Evidence |
|---|---|---|
| 01L | PASS | An expired preparation can finalize only the locally owned SUBMITTING exit with no broker ID. A failed guarded update halts for reconciliation. Existing active-intent uniqueness and broker cancellation checks prevent a new submission beside an unresolved order. Submission counts and the mid-to-bid walk advance on actual sends. |
| 01M | PASS | Unknown reads retain bot ownership and degrade readiness. Healthy checks clear the periodic warning and a fill or an actual handoff clears the stalled-exit block. Persisted operator ownership remains sticky through an outage or restart. |
| 01N | PASS | Periodic and stalled read notifications share the sanitized read path. Neither a synthetic broker URL nor its response body reached Telegram or Discord. Internal retry logs are outside the notification change. |

The 1D–1F focused run passed 45 tests. Phase 1F's earlier disposable database
verification remains the PostgreSQL evidence for 01L. Finding 01F remains open.

## Phase 2A — Finding 06

**Confirmed.** The report excluded trades without a completed ladder and credit,
and missing signal timing suppressed the late flag without blocking CONTINUE. The
monitor preserved the first decision during an interrupted ladder, but reset it
after an exhausted ladder and when reconstructing a trade at startup.

The original implementation failed 19 of 36 targeted tests. The failures covered
the ignored or incomplete rows, historic retry evidence, the rounded comparison
immediately above 60 seconds, and real monitor paths that rewrote the decision
time on retry and restart. Timely, boundary, late and adverse-priority controls
passed where the baseline had enough evidence.

The monitor now retains and restores the first decision through retries, restart,
an operator close and settlement. Persistence remains concurrent with execution.
The report reads exit decisions, ledger rows and intent states in one read-only
snapshot. It uses the original decision through broker fill or expiration, with
historical decision and intent creation times available as lower bounds only.
Incomplete timing or execution goes to REVIEW, and a proven greater-than-60-second
exit takes precedence. Operator-owned signals with no bot walk require review.
A session with no applicable exit signal has its own result. The hand-checked
FM-touch rule and the existing pricing and sample thresholds are unchanged.

Verification: 39 focused tests passed, including the read-only report entry point,
the production monitor and persisted startup recovery. Full offline suite:
**2,624 passed, 79 skipped, 3 warnings**. Skips require CI database fixtures,
NDX PostgreSQL binaries or private snapshots, or the Grafana test database.
Warnings are the existing websockets deprecation and two multiprocessing fork
warnings. Ruff and diff integrity passed. Existing schema and closing accounting
are compatible. Historic records whose first decision is already lost may stay
under review unless the remaining evidence establishes that the exit was late.

Follow-up verification found one historical operator-only timing case: a later
suppressed-signal timestamp copied into the close row masked an earlier durable
decision event after restart. The reproduction reported 5 seconds for a 90-second
interval. The report now takes the earlier timestamp and still requires operator
review for an exit without an applicable bot walk.

A synthetic non-object `pending_exit` exposed a follow-up compatibility defect in
the draft recovery change. The report raised instead of giving a verdict and the
monitor raised after its simulated broker fill, before recording it. Both tests
failed against the first Phase 2A implementation. Startup now hydrates only valid
metadata objects and the report treats a malformed record as missing timing.

Explicit `bid_ladder` and `mid_capped_ladder` records remain outside the mid-walk
cohort. A targeted test reproduced the draft classifying the latter as incomplete
mid-walk evidence. Both historical alternatives now retain the prior exclusion.

## Phase 2B — Finding 05

**Confirmed.** The locked candidate, attempt counter and clock lived inside one
`attempt_entry` call. An exhausted or unpriceable walk returned control to the outer
loop, which admitted a new walk with its own butterfly and budget. Entry preparation
could also finish after the cutoff and still submit.

The owner approved one durably admitted live mid-walk per underlying and regular
session date. A pre-admission candidate or data problem may retry. An invocation
with a confirmed admission can continue on its original contracts until the earlier
of the original walk timeout and the configured entry-window end. Exhaustion,
unpriceable contracts, interruption and restart consume that session's admission.
A switch to ask pricing during the same session also respects the consumed admission.
An unresolved broker outcome continues through the existing halt and reconciliation
path.

The admitting process writes an autocommit `decision_log` event on the same connection
that holds the existing entry advisory lock. The decision is checked again under that
lock, including after a concurrent scan. The event is the durable fence, so a restart
can read it even if the process never writes exhaustion telemetry. Both chain reads
used for live mid-walk pricing must quote the admitted symbols. The final synchronous
gate is after awaited preparation and before invoking broker placement. An intent
created by that invocation can be finalized locally only while SUBMITTING and without
a broker order ID. A failed or unconfirmed finalization takes the reconciliation halt.
An order already submitted remains subject to the existing wait, cancel and fill
checks. The change bounds when a new placement starts.

All 12 targeted baseline tests failed against the original entry implementation.
The production outer loop restarted after exhaustion, switched flies after a missing
leg, retried after restart and ignored admission storage faults. The late-preparation
cases reached synthetic broker placement after wall-clock expiry. Pre-admission
control cases reached an order but had no durable admission record. The original
broker-ambiguity halt worked in-process and a fresh process could still start a walk.

Focused verification passed 211 cases across the entry orchestrator, order manager
and new outer-loop reproductions. The existing live-entry fixtures now explicitly
return an empty admission read. Their order, persistence and cleanup assertions are
unchanged. Two new CI-gated database cases cover admission visibility and scope under
the real advisory lock, and guarded terminalization of an unsent ENTRY. No migration,
trading configuration, routing rule or deployment file is required. A database
missing the existing decision or intent tables would block live entry.

### Final Phase 2 verification

The combined offline suite passed **2,647 tests**, with **81 skipped** and
**3 warnings**. Skips were 44 CI database cases, 30 NDX PostgreSQL fixture cases,
six private NDX snapshot cases and one Grafana database case. The new database
cases were collected and skipped under the offline verification scope. Existing
warnings concern websockets legacy support and multiprocessing's fork behavior.
Ruff and Git diff integrity checks passed. The prior Phase 1F database run remains
separate evidence. The Phase 2 branch is ready for independent review. The database
cases remain a merge verification gate, and live activation remains an owner decision.

## Phase 2C — Review of 22f27c1

The independent reviewer requested changes after 437 focused passes. Phase 2C
continues on the same isolated worktree. The original Phase 1 checkout and review
remain untouched.

### 05C — Live ask cutoff

**Confirmed.** The submit guard was supplied only by the mid-walk branch. An ask
attempt could enter preparation within the window and invoke the broker after it
closed. The expanded synthetic outer-loop regressions failed four ask cases on
22f27c1, including exact cutoff, late quote and intent preparation, and an
unconfirmed unsent-intent cleanup. Four mid-walk controls and an ordinary ask
retry control passed.

The service now supplies one submission predicate for every live entry. It checks
the configured window, original session and held connection at the order manager's
existing final checkpoints, including after creating an intent. The mid-walk
deadline and monotonic budget still apply to its admitted walk. Ask retains its
candidate refresh and ordinary retry behavior within the window. Only the
mid-walk branch applies its existing post-admission stop rules. The guarded
unsent-intent cancellation and reconciliation path serve both modes.

Focused verification: **216 passed** across the entry loop, TradeService and
OrderManager. Ruff passed. Existing live-entry fixtures now freeze the clock
inside their simulated session so they exercise the intended order and lock paths.

### 05D — Incomplete locked-leg quote evidence

**Confirmed.** Both chain conversion and authoritative pre-submit pricing
substituted zero for absent bid, ask and mark. A positive composite could therefore
price successfully even when an identified contract carried no price evidence.
Six of nine targeted cases failed against the baseline. Missing ask on the lower
leg already failed the existing crossing check, and the explicit-zero control
passed.

Locked live mid-walk selection and its final authoritative quote check now require
all three explicit, finite, nonnegative numeric prices, with an uncrossed bid/ask.
Selection filters invalid raw legs before creating OptionQuote records, and
locked repricing validates those records. The broker-side quote timestamp and
exact-symbol checks remain in force. A legitimate zero bid is valid quote
evidence and the configured zero-bid eligibility filter retains its behavior.
Paper, the ask ladder and exit pricing retain their established quote paths.

Focused verification: **236 passed**, including both production pricing reads,
the missing-value cases and the explicit-zero control. Ruff passed.

### 06A — Unknown original signal after recovery

**Confirmed.** Non-object, null and empty pending records became false in the
monitor and acquired a new timestamp. A subsequent simulated broker fill could
therefore receive a misleading four-second CONTINUE. Tests passed the original
row through startup, the real monitor and order manager, the close metadata
merge, and the production report. All 15 cases failed at least one assertion
against the baseline (including cases where the verdict was already conservative
but the durable uncertainty marker was missing).

Recovery now turns any present pending record with absent, malformed or
timezone-less timing into a durable pending record with an explicit unknown
original time. The monitor retains it and propagates the marker in its signal
event and final close. This preserves fill booking and prevents a resumed
decision from fabricating the initial timestamp. The report may still use an
independent earlier exact decision or a proven lower bound on latency.
The focused suite passed **177 cases** including timely independent evidence,
unknown timing and earlier failure evidence proving a late exit. Ruff passed.

### 06B — Cash settlement and opening execution evidence

**Confirmed.** The report compared the retained entry execution timestamp with
the settlement's effective resolution time before classifying the outcome. A
production-shaped close-row merge containing NET_DEBIT evidence therefore erased
the 90-second interval. Five of seven targeted cases failed on the baseline
(two retained-opening cases and three settlement-time contradictions).

The outcome is now classified before validating broker evidence. Cash settlement
uses the calendar-aware session close, validates any recorded settlement time
and recognized source, and requires a final-minute bar for provisional evidence.
The retained entry execution and subsequent posting time do not replace the
effective expiry time. A closing-order credit contradicting the cash-resolution
classification requires review. The existing closing execution timestamp check
remains for actual closing fills. The earlier cash regression now models a real
session-close timestamp; all of its original verdict assertions remain.

Focused verification for 06B passed **97 cases** across report, live settlement
and operator settlement functions. Ruff passed.

### 06D — Defensive exit report validation

**Confirmed.** A malformed ladder element or unhashable rule could abort the
whole report. String-valued fill flags and completed ladders with only canceled
intents could receive CONTINUE. All seven adverse cases failed on the baseline,
including malformed execution and quote data. The historical/no-intent and
confirmed-filled-intent control passed.

The report now validates ladder shape, step and fill-flag types, pricing rule
types, numeric quote/fill values, execution records and intent outcomes before
declaring its evidence complete. A provided intent history for a broker-completed
exit needs one FILLED intent. Historical rows with no intent history remain
compatible. Malformed rows carry explicit review issues, and independently proven
adverse exits still determine the combined verdict. **74 focused tests passed**.
Ruff passed.

### Phase 2C — Real database verification

The owner separately authorized a disposable database run. The CI image
`timescale/timescaledb:2.30.1-pg16` resolved to Linux/amd64 manifest
`sha256:44e04f223dbc11ed50debef6da5ae9b8ba77247139d9a9120780f57dee20e00e`.
Layers were hash-verified and extracted to a scratch image. Rootless Bubblewrap
provided a fresh user, PID, IPC and network namespace, private loopback, a cleared
environment and an in-memory database directory. Before each test run the harness
verified the new cluster identifier, random cluster name, loopback endpoint,
database, role and PostgreSQL/TimescaleDB versions. Application code and the
existing Python dependencies were mounted read-only. No existing database or
trading service was accessed.

The initial suite encountered database teardown failures (15 failed, 31 passed,
17 teardown errors). A separate scratch probe found TimescaleDB's scheduler and
telemetry reporter attached to the just-created database. With telemetry disabled
in the disposable test instance, teardown succeeded and the first 23 cases
passed. The next test then exposed the Phase 2 report's pricing-rule metadata
being a MagicMock in the shared test fixture. The fixture now supplies the real
default `bid_ladder` value (`0211edc`); order, notification and atomic accounting
assertions are unchanged. The subsequent focused report/settlement run passed
110 cases.

The complete CI database selection was replayed against the corrected
`0211edc` code and fixture. **46 passed, 0 failed, 0 skipped** on PostgreSQL 16.15
and TimescaleDB 2.30.1. This includes the two new admission and unsent-entry SQL
tests from Phase 2B, the exit-intent fault and lock tests, and the real atomic
close/notification/risk tests. Telemetry was disabled only in the disposable
harness. Its private cluster was stopped and the temporary in-memory database
was discarded. No application or CI assertion was weakened.

### Final Phase 2C verification and recommendation

Both full offline runs completed with **2,691 passed, 81 skipped, 3 warnings**,
including the rerun after the database fixture correction. The database run
covered all 44 CI database skips plus two tests already counted offline. Across
the runs, **2,735 distinct tests passed and 37 remained skipped**. The 37 are
30 separate NDX PostgreSQL fixture cases, six private NDX snapshot cases and
one Grafana database case. The three warnings were existing websockets and
multiprocessing deprecations. Ruff and Git diff integrity passed.

Graphify was refreshed with the final code in a separate clone. Its optional
SQL parser was unavailable. The review document is unchanged and the original
checkout remains at the Phase 1F revision with its unrelated edits.

All five reviewer findings reproduced and have local committed corrections.
The code is ready for independent Phase 2C re-review. The approved mid-walk
admission remains durable; the live ask cutoff and explicit mid-walk quote
requirements are the trading behavior changes in this round. Exit pricing
thresholds, risk limits, schema and deployment files are unchanged. Historical
records with unrecoverable or contradictory execution evidence remain review
cases. Merge and live activation remain for the owner after independent review.

## Phase 2D — Independent review of b529b87

The reviewer passed 589 focused tests, accepted all five Phase 2C corrections
and the disposable database verification, and requested three additional fixes.
Phase 2D uses the existing isolated Phase 2 worktree. The three findings
reproduced independently with synthetic broker and read-only report fixtures.

### 05E — Authoritative quotes in all live entry pricing modes

**Confirmed.** Extending the production entry-loop regressions to the ask rule
on b529b87 yielded **4 failed, 8 passed**. Ask submitted with a same-strike
substitute, missing mark, missing bid or all prices missing on the selected leg.
The existing crossed-quote check blocked the missing-ask case. The mid-walk
cases and explicit zero-bid controls passed.

The final OrderManager spread read now checks exact, nonempty selected symbols
and explicit finite, nonnegative bid, ask and mark for every live entry attempt.
The existing uncrossed-market and timestamp checks apply. The admitted mid-walk
still consumes its one walk and stops on an unavailable quote. Ask may retry and
reselect within the configured window. A production-read retry control verifies
that an incomplete first candidate is blocked and the next selected candidate
can submit. The synthetic entry-only candidate and chain fixtures now supply
matching symbols so existing order assertions exercise the intended paths.
An intermediate shared-candidate fixture change activated the exit position
guard in quote-only exit tests. The entry-only factory corrected that fixture
scope before final verification. Paper fills retain the existing spread read.

Commit `82702bffec64572f010b2baa7da5767f8996b93e`.
Focused verification **323 passed** across the entry loop, order manager,
TradeService, live-test boundary and incident replay suites. Red and green logs
are `/tmp/butterfly-phase2d-05e-red.log` and
`/tmp/butterfly-phase2d-05e-focused-final.log`.

### 06E — Contradictory closing broker evidence

**Confirmed.** A production-parser NET_CREDIT fill was used as the control.
All 12 mutations failed on the baseline report, including explicit CANCELED
and PARTIAL status, nonzero remaining quantity, empty or null executions,
inconsistent quantities and an incorrect executed leg quantity total. All
three valid or historically absent/null evidence controls passed.

For a supplied closing fill record, the report requires FILLED status, positive
matching requested and filled quantities, zero remaining quantity and a
nonempty execution list. The positive execution quantities must total four
contracts per filled butterfly. Contradictory records have explicit evidence
issues and cannot establish a completed exit ladder. Absent or null historical
broker evidence keeps its earlier compatibility. An independently proven late
exit retains REVERT priority. Cash-resolution handling remains compatible with
the retained opening evidence.

Commit `fc06f6aede115c47aa368e54fb53ad60c6c6c9fa`.
Focused verification **114 passed** across the pricing report, recovery timing
and accounting suites. Red and green logs are
`/tmp/butterfly-phase2d-06e-red.log` and
`/tmp/butterfly-phase2d-06e-green.log`.

### 06F — Malformed entry report evidence

**Confirmed.** The production report main() ran against a simulated read-only
connection. All 22 initial regressions failed on malformed trade/event
attempts, malformed event JSON or mixed valid adverse records. Some raised
exceptions and others returned a misleading CONTINUE or missed-entry REVERT.
A subsequent structural check reproduced five additional failures for empty
attempt objects, attempts without a price and empty exhaustion event data.

The report validates attempt collection shape, step order, rule, relevant
numeric inputs and recorded fill price. It parses exhaustion data defensively.
Incomplete records produce explicit entry evidence issues in the text report
and the JSON entry_evidence_issues array. Valid entries and genuine missed
walks are retained for the existing statistics and stop rules. Proven missed
entries, adverse mean savings and late exits take precedence over inconclusive
records. Historical ask records, pre-trace exhaustion events carrying a
direction and genuine empty exhaustion attempt lists remain compatible.

Commits `970f6b273e493ade8cb61f5044874b4a8c9fad43` and
`87b13f5aa99f8d74242a6e00e16f5fdc2e027679` (the latter adds the independently
reproduced structural cases). Final focused verification **150 passed** across
the pricing report, recovery timing and accounting suites. Red and green logs
are `/tmp/butterfly-phase2d-06f-red.log`,
`/tmp/butterfly-phase2d-06f-green.log`,
`/tmp/butterfly-phase2d-06f-structure-red.log` and
`/tmp/butterfly-phase2d-06f-structure-green.log`.

The three original findings are confirmed, with no disputed findings. Phase 2D
has no SQL, schema, database query, strategy parameter, risk threshold, routing,
or deployment changes. The Phase 2C disposable database result remains
accepted. The quote check remains scoped to verifying the selected contracts
at the submission boundary. Broader Finding 10 remains outside this round.

### Final Phase 2D verification and recommendation

The initial full offline run on 970f6b2 passed **2,743 tests**, with 81 skips
and three warnings (324.87 s). After the additional five structural regressions
and their correction, the final full offline run on 87b13f5 passed
**2,748 tests, 81 skipped, 3 warnings** (322.47 s). This is 57 additional
passing cases since b529b87. The 81 skips remain 44 CI database cases, 30 NDX
PostgreSQL fixture cases, six private NDX snapshot cases and one Grafana database
case. The prior 46-pass disposable CI database result covers those 44 CI-only
skips. The other 37 remain outside offline verification. The warnings are the
existing websockets legacy and multiprocessing fork deprecations. The full
logs are `/tmp/butterfly-phase2d-full.log` and
`/tmp/butterfly-phase2d-full-final.log`.

Repository-wide Ruff and Git diff integrity checks passed. Graphify was updated
from the final code in `/tmp/butterfly-phase2d-final-graph`, using the existing
offline tool cache. The optional SQL parser remains unavailable. Generated graph
files are kept in the separate clone to preserve the review's narrow diff.

The remaining verification risk is real broker and runtime behavior outside
the offline synthetic cases. Historical records with incomplete or
contradictory execution evidence require owner review. Finding 10 remains open
for its separately scoped contract-selection work. No new database verification
was needed for this round under the owner's accepted Phase 2C evidence.
The original Phase 1 checkout and its unrelated changes were preserved.

**Recommendation:** ready for independent Phase 2D review, with merge recommended
if that review confirms the three corrections. Live activation is a separate
owner decision. No push, merge, deployment or live-system interaction was performed.


## December 22 remediation follow-up

### 08 — Independent account guard · provisioned

Read-only inspection of the active SPX pilot on Helios at approximately 11:12 PT
confirmed the deployment-controlled digest file exists, is root-owned, has
mode 0644 and contains a valid salted digest. The active live container has
the expected guard environment variable and read-only mount. The startup
log contains an `approved_account_verified` event matching the host file.
The deployment directory is owned by the deployment user (mode 0755), who can
replace files in it; the guard is independent of the runtime environment, with
the deployment user as a trusted administrator. No service or file changes
were needed. No account or digest values were recorded.

### 03 — Prospective cohort amendment

The owner approved the narrow early-close correction on December 22 with the
original hypothesis, accounting models, thresholds and endpoint retained.
The original manifest and ledger prefixes are preserved, including 38 trades,
39 completed daily runs and 56 deferred runs. The interim stressed-marketable
P&L of −$3,556.40 was known when the amendment was approved.

The amendment is registered on `cohort/spx-prospective-v2-2026-10-02`, code
`156e177113f25ba189ff60bf7b2f2c43c18435f3`, registration commit `d265682`.
The simulator derives its existing one-hour completeness allowance from the
scheduled cash-market close, including early closes, and uses that close for
minutes remaining. Official settlement evidence remains mandatory. This
matches the previously approved research-core D5 convention. The first
eligible amended session is November 27; the regular-session 15:00 cutoff
remains identical. Record provenance identifies the code revision, and the
updater checks the original manifest hash, preserved ledger prefixes, changed
source hashes and chronological session boundary before appending.

The first catch-up completed November 27 through December 4, giving 45
completed sessions and 44 trades. On December 7, the frozen prior-close
loader deferred because the database also contained a non-trading Sunday
December 6 SPX daily bar. Its 7297.07 close exactly duplicated the official
Friday December 4 close. The owner directed continuation after this finding
and the proposed narrow calendar-data correction.

A second amendment is registered on the same cohort branch, code
`9a93a988c89954bae7bdf1d191c7507f166f2e5e`, registration commit `a54d9d9`,
effective December 7. It selects the actual previous trading day's stored
official close if the latest daily row is on a non-trading day, and retains
the stale-data guard when the required row is missing. It changes the
research loader only. The original and first-amendment ledgers remain
byte-identical, including the December 7 deferral. There were 44 trades,
45 completed records and 57 deferred attempts at registration; the interim
stressed-marketable total of +$39.60 was known. Both registrations bind the
original manifest hash, and the second also binds the first registration
hash. Every appended record identifies its own applicable code revision.
The chronological catch-up completed through December 21. The scheduled
updater verified and pushed commit `c2115da` and properly deferred December 22
because official settlement was not yet available. It will retry that session
when the required evidence arrives.

The interim cohort now contains 56 completed sessions and 55 eligible trades,
including 11 cash settlements and 10 stressed winners. Stressed-marketable
net P&L is +$3,004.60 (expectancy +$54.63, profit factor 1.228). All eligible
trades have executable pricing coverage. The registered endpoint is still
55/120 trades, 11/20 settlements and 10/15 stressed winners, and the top-three
profit concentration gate remains failed (53.0%). The interim edge
classification is no executable edge. These are interim research results.

### 09 and 04 — Receipt-time and fill-aware research

The offline replay introduced by `f4976fa` uses fetch-completion timestamps
for receipt-time decisions, with historically stamped snapshots available for
fixed-decision reproduction. The December 22 correction labels partial or
inconsistent fetch metadata as timing proxies and joins the audit's SPX
metadata with normalized timestamp keys. A decision must wait for the
selected VIX observation's recorded fetch completion, even if its collection
pass preceded the chain's. The original pass labels remain intact. Timing
proxies are sensitivity evidence with unverified availability.

The exploratory December 22 rerun of the 12-session pilot comparison
(`reports/research/spx-fill-aware-replay/20261222-timing-remediation/report.md`)
reproduced the December 18 phase-3 timing ablation: wait-for-complete
−$2,120.24, fixed-clock causal −$1,905.36, and recorded-time −$2,125.24.
Each resolved 12 of 12 sessions under the deterministic mid-cross model.
This is in-sample simulation sensitivity, with timing proxy coverage flagged
in the session artifacts. The run used the working tree at `fab678d8`
with the changed source hashes below.

- `timing.py`: `bb9e0db53478e9146d0adf50a1233e5974693720c937a3def85cb5cb25cde414`
- `evidence.py`: `621edf67a706a8f9fcbcb88b09e4b0ee6691cfcd86628de31ed8fd5b2ced0e03`

The separate fill-aware prospective v1 protocol remains pinned to
`prereg/spx-fill-aware-v1` and requires 15 scoreable automated sessions before
calibration. The December 22 timing correction is exploratory work and does
not change that registration.

### Other tracked findings

PR #121 merged the Finding 10 PM-settlement and exact-held-contract quote
checks (including dated SPXW series, quote freshness and replay identity) and
Finding 11's detached post-entry secondary reporting. Finding 12 now requires
the actual closing minute (including scheduled early closes) or the exact
trade date's stored official close for paper settlement. An unavailable close
leaves the trade open and sets settlement readiness failed, permitting
recovery on startup when evidence is available. Current spot and option-chain
fallbacks are removed. Final-minute paper settlements are explicitly
provisional, use the scheduled close as exit time, and the official-close
reconciler updates the trade and existing daily risk state atomically
without clearing halt flags. The opening helper also requires the actual
09:30 candle. Finding 17 and the remaining Phase 6 assessments remain tracked.

### Verification

The main checkout passed 102 focused simulator/research/cohort/previous-close
tests after the second amendment, and 72 fill-aware tests, including the
private audit-bundle loader. Ruff passed on
the modified main-checkout Python files. The dedicated cohort checkout passed
98 focused tests after the second amendment. Original cohort ledger
integrity was verified after both amendment registrations and after catch-up.
