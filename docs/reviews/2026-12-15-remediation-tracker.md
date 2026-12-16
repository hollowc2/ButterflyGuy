# Independent review 2026-12-15: remediation tracker

**Review:** [2026-12-15-independent-code-review.md](2026-12-15-independent-code-review.md).
It is saved unchanged from the reviewer's (Codex) final response in its 2026-12-15 session.
It was never written to the repository before this tracker.
**Reviewed revision:** `97c861a4` (application code identical to `main` `d351227`).
**Remediation branch:** `fix/independent-review-phase-1`, from `main` `d351227`.
Local only: not pushed, merged or deployed.

Each finding was checked against the source independently before any change. The review is
an input, not an authority.

## Classification summary

| ID | Review priority | Our severity | Classification | Phase | Status |
|---|---|---|---|---|---|
| 01 | Critical | High | Confirmed (one claim overstated) | 1 | **Fixed** |
| 02 | Critical | High (conditional) | Confirmed | 1 | **Fixed** |
| 03 | High | High (research) | Confirmed | 4 | Open (research-governance decision) |
| 04 | High | High (research) | Confirmed | 5 | Open |
| 05 | High | High | Confirmed | 2 | Open |
| 06 | High | High | Confirmed | 2 | Open |
| 07 | High | Medium-high | Confirmed (consequences partly mitigated) | 1 | **Fixed** |
| 08 | High | Medium | Confirmed. Requires owner decision | 1 | **Deferred to owner** |
| 09 | High | Medium | Confirmed mechanism, magnitude unmeasured | 3 | Open |
| 10 | High | Medium | Partially confirmed | 2 | Open |
| 11 | Medium-high | Medium-high | Confirmed | 2 | Open |
| 12 | Medium-high | Medium | Confirmed (paper only) | 3 | Open |
| 13 | Medium-high | Medium | Confirmed. Requires owner decision on the canonical rule | 3 | Open |
| 14 | Medium | Medium | Confirmed | 5 | Open |
| 15 | Medium | Medium | Confirmed | 1 | **Fixed** |
| 16 | Medium | Medium | Confirmed (mitigation overstated) | 1 | **Fixed** |
| 17 | Medium | Low | Confirmed (assessment, no defect) | 6 | Open |
| A1–A8 | — | Low–Medium | See §Additional findings | 6 | Open |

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
- **Status:** Fixed.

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
- **Status:** Fixed.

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
- **Status:** Fixed.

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
- **Status:** Deferred to owner; no code change.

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

## Phases 2–6: verified, not implemented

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
| A5 | Exit fill evidence overwrites entry evidence | Both write top-level `broker_fill_evidence`; `close_trade` merges `metadata ‖ $7` | Confirmed; evidence loss, no trading impact |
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
