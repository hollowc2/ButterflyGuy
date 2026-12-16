# ButterflyGuy — Independent engineering and quantitative review

**Review date:** December 15, 2026  
**Repository:** [hollowc2/ButterflyGuy](https://github.com/hollowc2/ButterflyGuy)  
**Reviewed revision:** `97c861a4` — identical application code to `origin/main` at `d3512270`  
**Prospective research ledger:** `efd85ecd`

## Executive summary

ButterflyGuy is a substantially more mature system than a typical independent automated trading project. Its strongest qualities are its conservative handling of uncertain broker orders, extensive operational safeguards, historical data collection, and unusually disciplined research infrastructure.

Its biggest weakness is the gap between **what the strategy appears to earn in simulation and what the deployed system can reasonably be expected to earn through execution**.

My overall assessment is that ButterflyGuy is a credible research platform and a capable supervised experimental trading system. I would not yet consider it ready for unattended real-money operation or increased capital allocation.

Three findings drive that conclusion.

1. **The prospective SPX validation experiment is stalled by a confirmed simulator bug.** The November 27 early-close session has prevented subsequent sessions from entering the registered experiment.
2. **The prospective results currently change sign under execution assumptions.** Across 38 trades, midpoint accounting earned $1,236.60, while marketable accounting lost $2,176.40. Both models have meaningful limitations.
3. **Several live-trading failure paths remain capable of leaving positions unmanaged, incorrectly transferring exit responsibility, or obscuring failed execution.**

The highest-value work is correcting these problems and establishing trustworthy execution evidence. I would defer additional strategy optimization until then.

### Overall assessment

| Area | Assessment | Principal concern |
|---|---|---|
| Architecture | Good | Excessive responsibility concentrated in orchestration methods |
| Broker execution | Good foundation | Incomplete broker-state validation and recovery gaps |
| Risk management | Moderate | Some controls are reactive, and accounting differs across exit types |
| Operational safety | Moderate to good | Shutdown races and incomplete readiness verification |
| Market data | Good foundation | Timestamp semantics and incomplete identity validation |
| Backtesting | Moderate | Material divergence from runtime behavior |
| Research discipline | Very good | Frozen experiment currently blocked, historical selection bias |
| Demonstrated trading edge | Unestablished | Execution sensitivity, concentration and insufficient prospective evidence |
| Testing | Strong breadth | Important cross-component failure scenarios remain uncovered |

---

# 1. System understanding

## 1.1 What ButterflyGuy actually trades

The primary SPX strategy purchases a directional, symmetric, long 0-DTE butterfly.

The position consists of one long lower-strike option, two short center-strike options and one long upper-strike option, all calls or all puts.

The current configuration implements the following process.

| Stage | SPX behavior |
|---|---|
| Direction | Calls when the session opens at or above the previous close, puts otherwise |
| Entry window | 7:00–7:45 a.m. Pacific |
| Volatility | VIX determines available butterfly widths |
| Strike placement | VIX-derived expected move anchors the center |
| Selection | Favor candidates close to the target reward/risk ratio |
| Position sizing | One butterfly |
| Exit | Time-dependent drawdown from peak position value |
| Absolute loss stop | Disabled |
| Remaining positions | Cash settlement at expiration |

Relevant implementation:

- [SPX configuration](configs/config.yaml)
- [Direction filter](src/butterfly_guy/strategy/direction_filter.py)
- [Butterfly construction](src/butterfly_guy/strategy/butterfly_builder.py)
- [Entry selection](src/butterfly_guy/strategy/entry_selection.py)
- [Profit state machine](src/butterfly_guy/position/state_machine.py)

### The economic hypothesis

The strategy is effectively purchasing a relatively inexpensive, narrowly targeted terminal payoff in the direction of the opening gap.

Its profitability depends on several conditions occurring together.

- The opening gap provides useful directional information.
- VIX and the selected width provide reasonable estimates of the remaining move.
- The butterfly is inexpensive relative to its actual probability-weighted payoff.
- Intraday exit management preserves enough large winners.
- Execution costs leave sufficient residual expectancy.

That distinction matters. A butterfly offering a theoretical 10-to-1 reward/risk ratio does not establish that the trade has positive expected value. The maximum payout occurs at a particular settlement price, while most profitable settlements pay less.

The strategy's actual edge must come from the distribution of subsequent prices relative to the option prices paid.

## 1.2 How the system fits together

```text
                    Schwab
                       │
          ┌────────────┴────────────┐
          │                         │
      Market data             Broker account
          │                    and orders
          ▼                         │
       Collector                    │
          │                         │
          ▼                         ▼
     TimescaleDB ◄────────── Reconciliation
          │                         │
          ▼                         │
     TradeService ── RiskEngine ───┤
          │                         │
          ▼                         │
     OrderManager ◄─────────────────┘
          │
          ▼
     PositionService
          │
          ├── Position valuation
          ├── Profit state machine
          ├── Exit execution
          └── Settlement and accounting
                       │
                       ▼
            Metrics and notifications
```

Alongside this runtime are several research systems.

- A database replay engine intended to reproduce runtime strategy behavior.
- Synthetic option-chain generation for modeling and historical research.
- A separate research core supporting variants, paired comparisons and holdout experiments.
- Prospective execution ledgers.
- Specialized studies for execution pricing, monitoring cadence, NDX and XSP.

The division between operational trading and research is sensible. The main architectural problem is that some trading semantics have evolved independently across these systems.

---

# 2. Prioritized findings

I use the following classifications throughout this review.

- **Confirmed** means directly demonstrated by implementation, stored evidence or an isolated reproduction.
- **Conditional risk** means a reachable failure path exists, although I have no evidence it has occurred in production.
- **Research concern** means an assumption remains insufficiently validated.

| ID | Priority | Finding | Classification |
|---|---|---|---|
| 01 | Critical | Incomplete broker responses can silently transfer exit responsibility | Confirmed |
| 02 | Critical | Manual shutdown can race a new live entry | Conditional risk |
| 03 | High | Prospective SPX experiment is blocked by early-close handling | Confirmed |
| 04 | High | Historical execution models materially diverge from current trading | Confirmed |
| 05 | High | Entry walk can restart after its documented stopping condition | Confirmed |
| 06 | High | Live exit pricing report can issue misleading continue verdicts | Confirmed |
| 07 | High | Filled exit persistence failures can be swallowed | Confirmed |
| 08 | High | Live account confirmation is not independent | Confirmed |
| 09 | High | Market data timestamps permit optimistic replay timing | Confirmed mechanism |
| 10 | High | Contract identity is insufficiently validated | Confirmed |
| 11 | Medium-high | Position monitoring starts after secondary entry work | Confirmed |
| 12 | Medium-high | Paper settlement can use an invalid closing observation | Confirmed |
| 13 | Medium-high | Drawdown behavior differs across restart and replay | Confirmed |
| 14 | Medium | Risk accounting mixes gross and net P&L | Confirmed |
| 15 | Medium | Entry advisory locks can leak on exceptional paths | Confirmed |
| 16 | Medium | Startup verification can succeed before trading readiness | Conditional risk |
| 17 | Medium | Configuration and strategy semantics are duplicated | Confirmed |

---

# 3. Live execution and operational safety

## 01. Incomplete broker responses can transfer exit responsibility

**Priority: Critical — Confirmed**

Relevant code:

- [order_manager.py, lines 103–119](src/butterfly_guy/execution/order_manager.py#L103-L119)
- [position_service.py, lines 493–514](src/butterfly_guy/services/position_service.py#L493-L514)
- [position_service.py, lines 1437–1487](src/butterfly_guy/services/position_service.py#L1437-L1487)
- [schwab_client.py, lines 480–490](src/butterfly_guy/data/schwab_client.py#L480-L490)

The broker position parser contains this behavior.

```python
acct = account_snapshot.get("securitiesAccount", account_snapshot)

for pos in acct.get("positions") or []:
    ...
```

An empty or structurally incomplete account response is interpreted as zero positions.

The manual-close detection logic subsequently interprets missing positions as possible operator intervention. That can permanently transfer exit ownership to the operator.

I reproduced the relevant functions in isolation using an empty account response and an empty order list.

```text
Parsed positions = {}

Manual-close result =
(None, "legs are flat but 0 filled closing fly orders were found", True)
```

The final `True` represents operator activity.

Once that is processed, the monitor suppresses automated exit orders. The operator handoff is deliberately persisted across restarts.

That persistence is desirable when an operator actually takes control. It becomes dangerous when the handoff originates from an incomplete broker response.

A related issue exists in `get_orders_for_day()`, which converts a non-list JSON response into an empty list. The deployment flatness checker already rejects that situation, demonstrating inconsistent standards between operational checks and runtime checks.

**Recommendation**

Represent broker position observations as three distinct outcomes.

- Confirmed flat.
- Confirmed positions.
- Unknown or invalid.

Unknown observations should block new entries, retain existing exit ownership and generate a reconciliation alert. Require stronger evidence before permanently transferring an exit to the operator.

Test malformed responses, transiently missing positions immediately after entry, delayed account updates and genuine manual intervention.

This is the first issue I would address.

---

## 02. Manual shutdown can race a live entry

**Priority: Critical — Conditional risk**

Relevant code:

- [stop-live.sh](deploy/spx-live/stop-live.sh)
- [common.sh, lines 212–221](deploy/spx-live/common.sh#L212-L221)
- [activate.sh, lines 53–75](deploy/spx-live/activate.sh#L53-L75)
- [spx_live_db.py, lines 267–302](src/butterfly_guy/scripts/spx_live_db.py#L267-L302)

The failed-activation rollback already implements a strong safety sequence.

1. Halt new entries.
2. Wait for admitted entry attempts to drain.
3. Confirm broker and database flatness.
4. Stop the live process.

The ordinary manual stop path only checks flatness before stopping.

A possible sequence is therefore:

```text
Manual stop confirms broker is flat
Manual stop confirms database is flat
Trading loop admits a new entry
Broker accepts or fills the order
Manual stop terminates the application
```

The position could remain unmanaged.

The exposure window is small, but the consequence is significant. The existing entry advisory lock and halt mechanism already provide most of the required solution.

**Recommendation**

Use the same halt-and-drain sequence for every guarded stop that can occur during an entry window. Preserve the explicit emergency override as a separate operator decision.

Add an integration test that deliberately pauses an entry between admission and submission while requesting shutdown.

This is a straightforward consolidation of an existing safety mechanism.

---

## 03. The prospective validation experiment is stalled

**Priority: High — Confirmed**

This is the most important research infrastructure defect I found.

The dedicated prospective branch is available locally at:

[`cohort/spx-prospective-v2-2026-10-02`, commit `efd85ecd`](https://github.com/hollowc2/ButterflyGuy/tree/efd85ecd1c1c29ef484eef060734831ff6cf92b6/reports/prospective_execution/spx-prospective-v2-2026-10-02)

The December 15 ledger still contains only 39 completed sessions, ending November 25.

November 27 remains deferred.

I inspected the deferred records and found:

| Observation | Result |
|---|---:|
| Recorded bars | 210 |
| First snapshot | 9:30 a.m. Eastern |
| Last snapshot | 12:59 p.m. Eastern |
| Total deferrals for this date | 13 |
| Initial settlement-unavailable deferral | 1 |
| Subsequent incomplete-simulation deferrals | 12 |

November 27 was a scheduled 1 p.m. Eastern early close. This is consistent with the [NYSE holiday calendar](https://www.nyse.com/trade/hours-calendars) and [Cboe SPXW expiration hours](https://www.cboe.com/tradable-products/sp-500/spx-options/spx-specifications).

The recorded window is consistent with a complete regular early-close session.

However, [simulation_engine.py, line 40](src/butterfly_guy/backtest/simulation_engine.py#L40) contains:

```python
MIN_END_OF_DAY_DATA_TIME = dt.time(15, 0)
```

The held-to-close simulation checks that fixed threshold at [line 644](src/butterfly_guy/backtest/simulation_engine.py#L644).

A legitimate 1 p.m. close can never satisfy it.

The prospective updater then intentionally stops at the first deferred session in [run_prospective_execution.py, lines 461–465](src/butterfly_guy/scripts/run_prospective_execution.py#L461-L465).

That integrity guard is working as designed. The underlying completion criterion is wrong.

The separate research core already handles this more appropriately by deriving the cutoff from the scheduled session close in [research/exits.py, lines 279–283](src/butterfly_guy/research/exits.py#L279-L283).

**Recommendation**

Correct the database simulator to use the scheduled session close consistently, including the calculation of minutes remaining.

Because the affected prospective experiment is frozen:

- Preserve its original manifest and recorded ledger.
- Document this as a mechanical correction.
- Establish an explicit amendment or successor experiment according to the original research protocol.
- Demonstrate that normal-session results remain unchanged.
- Reconcile the November 27 session before recognizing subsequent observations.

Do not manufacture later timestamps or silently exclude the affected session.

The current evidence is sufficient to diagnose the blocker without accessing the database or live systems.

---

## 04. The execution models do not represent the same strategy

**Priority: High — Confirmed**

There are several substantially different execution environments.

| Environment | Entry | Exit |
|---|---|---|
| Historical midpoint | Selected mark plus commission | Mark less commission, with a floor |
| Marketable accounting | Composite natural ask | Composite natural bid |
| Stressed accounting | Natural price plus adverse stress | Natural price less adverse stress |
| Current paper | Observed ask within limit | Signal mark |
| Live pilot | Capped adaptive mid-walk | Credit-order mid-walk |
| Cash settlement | Entry-dependent | Intrinsic value |

Relevant code:

- [run_backtest_db.py, lines 127–130](src/butterfly_guy/scripts/run_backtest_db.py#L127-L130)
- [simulation_engine.py, lines 87–93](src/butterfly_guy/backtest/simulation_engine.py#L87-L93)
- [execution_accounting.py](src/butterfly_guy/backtest/execution_accounting.py)
- [research/accounting.py](src/butterfly_guy/research/accounting.py)
- [order_manager.py](src/butterfly_guy/execution/order_manager.py)

The differences go beyond price adjustments.

Entry price affects when the profit state machine becomes armed, which affects exits and whether a trade ultimately settles.

The research core currently calculates the exit decision using:

```python
entry_price = e.cost + costs.commission
```

It subsequently prices that already-decided trade under several accounting models.

See [research/simulate.py, lines 158–183](src/butterfly_guy/research/simulate.py#L158-L183).

This is a valid experiment for isolating execution drag on identical decisions. It is insufficient to reproduce behavior under different actual fills.

For example, a butterfly selected at 2.80 and acquired at 3.10 can touch 2.95 before declining. The midpoint-based decision process may become armed while the actual trade remains below cost.

**Recommendation**

Preserve the existing accounting comparisons and label them explicitly as fixed-decision execution sensitivity.

Add a separate execution-aware replay that:

1. Selects the candidate.
2. Simulates an admissible fill or records no fill.
3. Initializes position management using that fill.
4. Evaluates subsequent observations using runtime-equivalent exit behavior.
5. Models unfilled exits and settlement explicitly.

This is the most valuable simulator improvement available.

---

## 05. The entry walk can restart after its documented stopping condition

**Priority: High — Confirmed**

The approved [entry mid-walk plan](docs/research/entry-mid-walk-plan.md) specifies that the selected butterfly remains locked and that an unpriceable locked butterfly results in no trade that day.

Within a single call, the implementation does stop the walk when a leg becomes unavailable.

See [trade_service.py, lines 578–589](src/butterfly_guy/services/trade_service.py#L578-L589).

It then records `entry_exhausted` and returns `None`.

The outer [entry loop](src/butterfly_guy/scripts/run_live.py#L935-L994) sleeps 15 seconds and may call `attempt_entry()` again.

The lock on the original butterfly and the walk start time are local variables initialized during each invocation.

Consequently:

- A failed walk can restart.
- A different butterfly can be selected.
- The intended maximum walk duration can effectively renew.
- An exhausted attempt and a later successful trade can coexist on the same session.

The existing tests in [test_trade_service.py](tests/test_trade_service.py#L899-L968) establish stopping behavior within one call. They do not establish the documented session-level behavior.

The entry window is also checked before entering the retry loop. Later submissions can occur after its nominal ending time.

**Recommendation**

Differentiate temporary absence of candidates from terminal exhaustion of an admitted walk.

Persist terminal session outcomes where the approved policy requires them to survive process restarts. Recheck the authorized entry window immediately before every broker submission.

---

## 06. The pricing report can incorrectly recommend continuing

**Priority: High — Confirmed**

Relevant code:

- [spx_live_pricing_report.py, lines 79–109](tools/spx_live_pricing_report.py#L79-L109)
- [spx_live_pricing_report.py, lines 136–157](tools/spx_live_pricing_report.py#L136-L157)
- [position_service.py, lines 782–810](src/butterfly_guy/services/position_service.py#L782-L810)
- [position_service.py, lines 877–898](src/butterfly_guy/services/position_service.py#L877-L898)

The approved exit pricing rule calls for reverting when an exit remains unfilled at 60 seconds.

The report only includes trades containing completed exit ladder records and an exit price:

```python
if not steps or trade["exit_price"] is None:
    return None
```

Missing signal timing produces:

```python
"late": seconds is not None and seconds > EXIT_LATE_SECONDS
```

I reproduced both cases using the actual report functions with synthetic records.

| Scenario | Report result |
|---|---|
| Outstanding exit with no completed ladder | `CONTINUE` |
| Completed exit with missing signal timestamp | `CONTINUE` |

There is another complication. Failed exit attempts can be retried, and the pending signal timestamp can be replaced by a later attempt. That can understate total time since the original exit decision.

The report therefore favors completed, measurable executions and can miss precisely the adverse cases the stopping rule is intended to detect.

**Recommendation**

Evaluate exit performance from the first durable exit signal through final broker resolution.

Include failed, unresolved, manually recovered and cash-settled-after-signal cases in explicit categories.

A report lacking sufficient timing evidence should return `REVIEW` or `INDETERMINATE`. Reserve `CONTINUE` for complete evidence.

I would address this before relying on the current pricing report to authorize additional pilot sessions.

---

## 07. A confirmed exit fill followed by a database failure can be swallowed

**Priority: High — Confirmed**

In [position_service.py, lines 905–939](src/butterfly_guy/services/position_service.py#L905-L939), the monitor sets:

```python
exited = True
```

before persisting the closing fill.

This is a sensible precaution against duplicate exit orders.

However, if `close_trade()` subsequently fails, the generic exception handler at [lines 1069–1084](src/butterfly_guy/services/position_service.py#L1069-L1084) treats the failure as secondary work.

The monitoring loop then finishes because `exited` is already true.

The consequences can include:

- A flat broker account with an OPEN database trade.
- Missing realized P&L and stale metrics.
- A failed close recorded as a secondary-work problem.
- Subsequent reconciliation requiring intervention or restart.

The runtime reconciler provides a valuable additional defense. It detects several of these disagreements. The connector between fill confirmation and durable trade closure remains incomplete.

**Recommendation**

Keep the prohibition against resubmitting a confirmed fill.

Separate these three states explicitly:

1. Exit requested.
2. Broker fill confirmed.
3. Database close committed.

After a broker fill, retry only idempotent persistence. Escalate unresolved persistence as a reconciliation failure. Secondary reporting errors should remain best-effort.

---

## 08. The live account confirmation is not independent

**Priority: High — Confirmed**

The live runtime checks that the configured account matches an expected account.

See [run_live.py, lines 851–855](src/butterfly_guy/scripts/run_live.py#L851-L855).

The live Compose configuration sets that expectation using:

```sh
export LIVE_EXPECTED_SCHWAB_ACCOUNT_ID="${SCHWAB_ACCOUNT_ID}"
```

See [docker-compose.spx-live.yml, line 38](infra/docker-compose.spx-live.yml#L38).

This means a mistakenly configured but otherwise valid account can satisfy both sides of the comparison.

The Schwab client correctly refuses to select an arbitrary default account and resolves the configured account explicitly. That is worth preserving.

The additional expected-account check provides less protection than its name implies.

There is a related operational concern. Broker flatness is checked from the paper container, while the live container obtains its configuration separately. The activation script verifies shared token identity, but shared authentication does not independently establish identical selected brokerage accounts.

**Recommendation**

Supply the approved live account identity from a separate deployment-controlled source. Verify it against both the resolved live account and the account used for operational flatness checks.

No account identifiers need to appear in logs or notifications.

---

# 4. Quantitative assessment

## 4.1 Independent reconstruction of historical results

I recalculated the results from the checked-in [frozen SPX v2 baseline](docs/research/spx-v2-baseline-20260313-20260918.txt) and verified its checksum against the stored provenance.

The development period covers March 13 through September 18, 2026.

| Metric | Historical midpoint |
|---|---:|
| Trades | 118 |
| Winners | 23 |
| Win rate | 19.5% |
| Total net P&L | +$21,952.20 |
| Mean trade | +$186.04 |
| Median trade | −$134.20 |
| Average winner | +$1,664.55 |
| Average loser | −$171.92 |
| Standard deviation per trade | $938.76 |
| Profit factor | 2.344 |
| Maximum drawdown | $3,789.80 |

These results are attractive at first glance.

The distribution is considerably more informative than the aggregate return.

### Contribution by month

| Month | Trades | Net P&L |
|---|---:|---:|
| March | 10 | +$6,004.80 |
| April | 20 | +$9,658.20 |
| May | 18 | +$3,645.80 |
| June | 18 | +$4,734.20 |
| July | 22 | +$221.00 |
| August | 20 | −$862.40 |
| September | 10 | −$1,449.40 |

The entire historical profit was generated during the first four months.

July through September produced a combined **−$2,090.80** across 52 trades.

That does not establish that the strategy stopped working. It establishes that the favorable development result was highly concentrated in time.

### Dependence on exceptional winners

I independently removed the largest winning trades from the stored results.

| Largest winners removed | Remaining net P&L |
|---:|---:|
| None | +$21,952.20 |
| 1 | +$17,673.80 |
| 3 | +$10,782.00 |
| 5 | +$4,902.20 |
| 6 | +$2,205.80 |
| 7 | **−$200.60** |
| 10 | −$6,798.80 |

Seven trades out of 118 account for more than the entire net profit.

A positively skewed options strategy should depend on large winners. Their existence alone is not a defect.

The practical implication is that missing even a small number of exceptional trades through entry caps, patient orders, data outages or premature exits can fundamentally change realized performance.

That makes fill probability and missed-winner analysis particularly important.

## 4.2 The strategy depends heavily on expiration

The historical baseline separates into two very different outcome groups.

| Outcome | Trades | Net P&L | Mean |
|---|---:|---:|---:|
| Cash settlement | 23 | +$36,005.20 | +$1,565.44 |
| Intraday exits | 95 | −$14,053.00 | −$147.93 |
| Total | 118 | +$21,952.20 | +$186.04 |

This is probably the most important economic characteristic of the strategy.

ButterflyGuy's historical profitability is dominated by a small number of positions held through expiration.

The current profit management policy has a somewhat counterintuitive consequence.

For a 3.00 entry and a morning peak of 6.00, the configured 60% drawdown threshold permits an exit around 2.40, below entry.

In the late-morning regime, the 90% drawdown threshold permits a 6.00 peak to decline to approximately 0.60.

| Regime | Allowed drawdown | Illustrative exit after a 6.00 peak |
|---|---:|---:|
| Morning | 60% | 2.40 |
| Late morning | 90% | 0.60 |
| Afternoon | 75% | 1.50 |

This is consistent with a policy that allows substantial fluctuations while seeking exceptionally large terminal payoffs.

It also means the profit-management terminology can obscure the policy's actual risk behavior.

### Do the exits destroy value?

**Unresolved.**

The negative contribution from intraday exits does not establish that removing them would improve returns.

Those positions are selected for exit because their prices have already deteriorated. Many may have expired worthless.

The correct comparison is the paired counterfactual value for each exited trade:

\[
\text{Exit contribution}
=
\text{Realized exit proceeds}
-
\text{Settlement value of the same butterfly}
-
\text{Incremental exit costs}
\]

Aggregate that difference across all eligible trades.

The repository already contains substantial exit research. I would make this paired attribution a standard recurring diagnostic for the production strategy.

## 4.3 Prospective evidence is considerably weaker

I located the separate prospective worktree branch instead of relying on the older summary committed to the main application branch.

I independently verified:

- All registered source hashes against the frozen branch.
- All 38 trade record hashes.
- All 39 completed session record hashes.
- All 52 historical deferral record hashes.
- Trade-level arithmetic and aggregate P&L under the three recorded models.

The current completed sample covers October 2 through November 25.

### Prospective results

| Metric | Midpoint | Marketable | Stressed marketable |
|---|---:|---:|---:|
| Trades | 38 | 38 | 38 |
| Net P&L | +$1,236.60 | −$2,176.40 | −$3,556.40 |
| Expectancy | +$32.54 | −$57.27 | −$93.59 |
| Median trade | −$136.20 | −$167.70 | −$207.70 |
| Win rate | 23.7% | 18.4% | 15.8% |
| Profit factor | 1.230 | 0.747 | 0.639 |
| Maximum drawdown | $3,054.60 | $5,880.60 | $6,535.80 |
| Top-three share of gross profit | 76.7% | 78.2% | 79.1% |

Source: [Prospective cohort summary at efd85ecd](https://github.com/hollowc2/ButterflyGuy/blob/efd85ecd1c1c29ef484eef060734831ff6cf92b6/reports/prospective_execution/spx-prospective-v2-2026-10-02/summary.md).

The registered primary model is stressed marketable.

Its results by exit type are:

| Outcome | Trades | Net P&L |
|---|---:|---:|
| Cash settlement | 7 | +$5,454.80 |
| Intraday exits | 31 | −$9,011.20 |

The sample also shows substantial deterioration between chronological halves.

| Period | Stressed P&L |
|---|---:|
| First 19 trades | +$1,089.20 |
| Second 19 trades | −$4,645.60 |

The registered endpoint requires 120 eligible trades, at least 20 settlements and 15 stressed winners. Current progress is 38, seven and six respectively.

**The experiment has insufficient evidence for a final verdict. Its interim results are unfavorable under the registered primary model.**

## 4.4 The prospective marketable model overstates some execution losses

This deserves equal attention.

The marketable model crosses all four contracts individually using their respective bid and ask prices.

I reconstructed the natural entry debit directly from every prospective trade's recorded leg quotes.

Ten out of 38 entries, or 26.3%, exceeded the lesser of the currently applicable width cap and the $4.00 pilot ceiling.

Five exceeded $4.00 outright.

Two trades had negative natural liquidation credits.

### November 20 is particularly revealing

The stored [trade ledger, record 36](https://github.com/hollowc2/ButterflyGuy/blob/efd85ecd1c1c29ef484eef060734831ff6cf92b6/reports/prospective_execution/spx-prospective-v2-2026-10-02/trades.jsonl#L36) records a 40-wide put butterfly.

| Leg | Bid | Ask |
|---|---:|---:|
| Lower | 8.90 | 11.10 |
| Center | 18.80 | 22.70 |
| Upper | 31.30 | 39.60 |

The modeled natural entry is:

\[
11.10+39.60-2(18.80)=13.10
\]

The current live pilot would refuse to submit an entry above 4.00.

The model subsequently values liquidation at a negative 3.40 credit.

| Model | Recorded loss |
|---|---:|
| Midpoint | −$340.20 |
| Marketable | −$1,655.20 |
| Stressed marketable | −$1,695.20 |

The live execution code uses a net-credit closing order with a positive minimum credit. It would not submit this modeled liquidation.

See [exit_pricing.py, lines 21–52](src/butterfly_guy/core/exit_pricing.py#L21-L52).

This does not prove that the trade would have performed better live. It might never have filled, filled later or remained open through settlement.

It demonstrates that the existing stress experiment answers a different question from the one required to evaluate current deployment economics.

The right response is to preserve these observations as execution stress evidence and separately model the actual capped strategy.

I would specifically avoid simply deleting the expensive trades or clipping negative liquidation proceeds after observing their losses. That would introduce another source of favorable selection bias.

Limit prices also cannot be treated as guaranteed fills, as the [SEC's explanation of limit orders](https://www.investor.gov/introduction-investing/investing-basics/glossary/limit-orders) makes clear.

## 4.5 Historical evidence has already been heavily investigated

The repository deserves credit for documenting unsuccessful hypotheses.

Examples include:

- [SPX strategy discovery journal](docs/research/strategy-discovery-journal.md)
- [Registered direction and VIX validation](docs/research/spx-direction-vix-oos-preregistration-2026-10-29.md)
- [Research holdout implementation](src/butterfly_guy/research/holdout.py)
- [Registration decision package](docs/research/registration-decision-2026-09-29.md)

The older 2020–2021 real-options validation is especially relevant.

The recorded results show:

- The original gap-direction baseline lost $10,093 under stressed accounting.
- The VIX-agreement modification performed worse.
- The gap-direction hypothesis failed its registered comparison.
- The low-volatility regime hypothesis passed its individual tests.
- The combined modification failed.

The registered H-TS1 experiment also failed its separate holdout evaluation.

These findings concern different historical periods, execution assumptions and hypotheses. They cannot simply be pooled with the prospective cohort.

They do provide meaningful contradictory evidence against assuming that the attractive 2026 development period represents a durable edge.

### My quantitative conclusion

The plausible sources of profitability remain:

1. Favorable movement distributions during particular volatility regimes.
2. Mispricing of selected directional butterflies.
3. Execution improvement available through complex-order pricing.
4. Successful retention of unusually large settlement winners.

The existing evidence does not reliably distinguish these explanations from favorable historical sampling.

I would classify the strategy as **economically plausible, empirically unproven and highly execution-sensitive**.

---

# 5. Market data and replay integrity

## 09. Recorded timestamps can precede data availability

**Priority: High — Confirmed mechanism, magnitude unmeasured**

The timed collector assigns a snapshot timestamp at the start of the collection pass.

It then fetches:

1. Option chain.
2. Underlying spot.
3. VIX.

The spot and VIX observations are stored with the original pass timestamp.

See [collector.py, lines 250–303](src/butterfly_guy/data/collector.py#L250-L303).

The database replay uses the latest observation whose recorded timestamp is no later than the simulated decision.

See [run_backtest_db.py, lines 909–929](src/butterfly_guy/scripts/run_backtest_db.py#L909-L929).

This is chronologically correct according to the stored labels, but those labels can precede actual receipt of the observations.

A simulated decision stamped 10:00:00 may therefore use a VIX reading fetched later and an option chain obtained earlier in the same pass.

This is a small form of availability-time lookahead.

Its economic significance remains unmeasured. For a strategy that selects near-tied butterflies and trades short-lived options, it deserves investigation.

**Recommendation**

Use the timing metadata already collected.

For execution-sensitive studies, determine when all required information was actually available. Only allow a fill from an observation available after that decision, with an explicit latency convention.

Retain the existing historical snapshot convention for frozen reproductions.

## 10. The identity of the traded contracts is insufficiently protected

**Priority: High — Confirmed**

The project has correctly recognized the distinction between standard and PM-settled index options.

However, [chain_utils.py, lines 32–50](src/butterfly_guy/data/chain_utils.py#L32-L50) returns a single listed contract without validating settlement type:

```python
if len(options) == 1:
    return options[0]
```

I supplied a synthetic single AM-settled SPX contract to the function. It was accepted.

The selection logic handles the common case where multiple contracts exist at the same strike, but it assumes singleton responses are appropriate.

Cboe's [SPX specifications](https://www.cboe.com/tradable-products/sp-500/spx-options/spx-specifications) distinguish the expiration and trading schedules of SPX and SPXW.

Additional issues follow from matching subsequent observations by strike rather than exact symbol.

- [Position valuation](src/butterfly_guy/services/position_service.py#L1929-L1956) extracts quotes by strike and direction.
- [Execution repricing](src/butterfly_guy/execution/order_manager.py#L346-L430) identifies the required strikes.
- [Locked entry repricing](src/butterfly_guy/services/trade_service.py#L95-L132) replaces leg quotes while retaining the original candidate symbols.

A changed or incomplete chain response could therefore supply pricing from a different series than the one held or ordered.

The monitoring path also defaults missing quote fields to zero and lacks the same explicit freshness checks applied immediately before pilot submission. A bad observation can affect the trailing peak or trigger a signal even when a subsequent broker-order quote is fresh.

**Recommendation**

Validate exact contract identity at every stage after selection.

The held position's three broker symbols should become authoritative. Reject mismatched series, missing required fields and ambiguous observations before updating the profit state machine.

## 11. Position monitoring starts too late after entry

**Priority: Medium-high — Confirmed**

After entry is persisted, [TradeService](src/butterfly_guy/services/trade_service.py#L825-L931) performs:

- Metrics updates.
- Decision logging.
- Entry ladder logging.
- Intraday chart data retrieval.
- Chart generation.
- Discord notification delivery.

Only after these complete does it return the position to [run_live.py](src/butterfly_guy/scripts/run_live.py#L945-L959), which starts the monitoring task.

Notification failures are caught, which is good. Slow notifications still delay monitoring.

A position can therefore be open while chart rendering or a remote HTTP request is still pending.

This matters because the SPX strategy can react to a single observed peak and subsequent drawdown.

**Recommendation**

Start the position monitor immediately after the durable entry, broker-intent linkage and essential risk accounting succeed.

Queue reporting work afterward. The exit notification system already demonstrates a suitable pattern.

Measure the interval between broker fill time and the first successfully processed position observation.

## 12. Paper settlement can silently use inadequate evidence

**Priority: Medium-high — Confirmed**

[final_regular_session_close_from_candles()](src/butterfly_guy/services/position_service.py#L297-L318) returns the latest available regular-session candle.

It does not require that candle to be near the actual close.

I reproduced a case in which the only available candle was at 10:12 a.m. Eastern. The helper accepted it as the final regular-session close.

The paper settlement path can then use that value.

A second problem arises if no appropriate candles are available. The fallback obtains a current spot quote, including when attempting to value an older recovered trade.

See [position_service.py, lines 1404–1435](src/butterfly_guy/services/position_service.py#L1404-L1435).

In contrast, provisional live settlement already requires the closing observation to be within the final minute of the scheduled session.

See [lines 1235–1245](src/butterfly_guy/services/position_service.py#L1235-L1245).

A similar issue exists in the session-open helper, which accepts the first available candle after market open, even when earlier candles are missing.

That can reverse a gap-direction decision.

**Recommendation**

Apply consistent temporal validation to both opening and closing evidence.

When an authoritative closing observation is unavailable, mark the result provisional or incomplete. Avoid treating a current spot price or arbitrary historical candle as established settlement.

Given the strategy's dependence on settlement outcomes, settlement accuracy is particularly important.

## 13. Restarting can change the exit decision

**Priority: Medium-high — Confirmed and reproduced**

The live profit state machine treats an observation exactly equal to entry as sufficient to arm drawdown management.

See [state_machine.py, lines 242–262](src/butterfly_guy/position/state_machine.py#L242-L262).

However, the position service only persists a peak when it rises above the entry price.

See [position_service.py, lines 1018–1027](src/butterfly_guy/services/position_service.py#L1018-L1027).

The historical simulator also requires a peak strictly above entry.

See [simulation_engine.py, lines 600–607](src/butterfly_guy/backtest/simulation_engine.py#L600-L607).

I reproduced the difference with the actual isolated state machine.

| Event | Uninterrupted runtime | Restarted runtime |
|---|---|---|
| Entry price | 2.00 | 2.00 |
| Observed mark | 2.00 | 2.00 |
| Restart | No | Yes |
| Subsequent mark | 0.75 | 0.75 |
| Morning drawdown exit | Triggered | No signal |

This is a genuine behavioral discrepancy.

**Recommendation**

Choose one explicit definition of activation at breakeven and apply it consistently.

Persist the activation state if touching breakeven is intended to arm the exit. Add parity fixtures that replay identical observations uninterrupted, after restart and through the simulator.

---

# 6. Risk management

## 14. Risk accounting mixes gross and net results

**Priority: Medium — Confirmed**

The project has several good risk controls, including:

- Daily and weekly loss checks.
- Position-size and trade-count limits.
- Buying-power checks.
- Explicit broker account selection.
- Persisted trading halts.
- Startup restoration of committed exposure.
- Manual account reconciliation.

The accounting convention varies across exit paths.

| Exit type | Accounting used in trade P&L |
|---|---|
| Paper intraday | Modeled fees included |
| Paper expiration | Modeled entry fees included |
| Live intraday | Difference between broker execution prices |
| Live manual close | Difference between broker execution prices |
| Live cash settlement | Broker net transactions, including fees |

The live intraday calculation in [position_service.py, line 902](src/butterfly_guy/services/position_service.py#L902) is:

```python
pnl = exit_price - trade.entry_price
```

The later fee reconciliation worker writes posted fee information into metadata. The weekly risk query continues to sum the original trade P&L.

See:

- [exit_notifications.py, lines 194–220](src/butterfly_guy/services/exit_notifications.py#L194-L220)
- [db/queries.py, lines 722–738](src/butterfly_guy/db/queries.py#L722-L738)

At the currently configured modeled SPX fee of $1.22 per contract, an executed round trip costs $9.76 per one-lot butterfly.

This can turn a small gross gain into a net loss and influence rolling loss limits.

The prospective experiment also uses its frozen $0.65 commission assumption. That is appropriate for reproducibility, but should be disclosed when comparing its results against current execution costs.

### Daily loss limits deserve clearer semantics

[RiskEngine.can_trade()](src/butterfly_guy/risk/risk_engine.py#L47-L143) checks realized P&L and recovered committed exposure.

It does not generally evaluate the proposed trade's maximum possible debit loss against the remaining daily budget.

The current one-lot, $4.00 SPX pilot is partially protected by its separate debit cap. The general risk engine does not independently enforce this property.

The distinction is more significant for NDX paper trading, where permitted widths have debit caps as high as 12 points against a configured $500 daily loss limit.

**Recommendation**

Maintain a clearly defined gross execution result and net economic result.

Use a consistent, explicitly documented measure for risk decisions, including conservative pending fee estimates until posted evidence arrives.

Clarify whether each loss threshold is a pre-trade exposure budget or a post-loss circuit breaker.

I am not recommending changes to the configured dollar limits.

---

# 7. Reliability and software engineering

## 15. Entry advisory locks are not released on every exceptional path

**Priority: Medium — Confirmed**

[TradeService._acquire_entry_lock()](src/butterfly_guy/services/trade_service.py#L228-L260) acquires a database connection before attempting the advisory lock.

If the lock query raises, the connection can remain checked out.

More importantly, after successfully obtaining the lock, the second risk evaluation occurs before the main protected execution block.

See [trade_service.py, lines 687–706](src/butterfly_guy/services/trade_service.py#L687-L706).

A database error or cancellation during that evaluation can bypass the existing release paths.

The lock is session-scoped, so a leaked connection can retain the lock and block later entry attempts or operational drains.

**Recommendation**

Use a narrowly scoped asynchronous context manager or a single outer `try/finally` covering acquisition, risk recheck, admission, execution and persistence.

Preserve the existing behavior that prevents cleanup exceptions from masking more important broker errors.

The existing lock-related tests are useful. Extend them to include acquisition failures, risk-query failures and task cancellation.

## 16. Startup verification can succeed before trading readiness

**Priority: Medium — Conditional risk**

The application exposes separate endpoints.

- `/health` indicates that the metrics server responds.
- `/ready` indicates operational readiness.

See [metrics.py, lines 190–204](src/butterfly_guy/core/metrics.py#L190-L204).

The activation verifier checks `/health` and looks for the `live_trading_starting` log message.

See [common.sh, lines 223–246](deploy/spx-live/common.sh#L223-L246).

That message is emitted early in startup. Database initialization, broker reconciliation and other work occur afterward.

The periodic health script does inspect readiness, which mitigates the problem.

An activation can still report success while an initialization step is delayed or stuck.

**Recommendation**

Make successful activation depend on a bounded successful readiness check after startup reconciliation.

Keep `/health` for basic process liveness.

A similar principle applies to monitoring. A running container and responsive HTTP server provide limited evidence that position observations are actually advancing.

## 17. The architecture has accumulated avoidable complexity

**Priority: Medium — Confirmed**

Some of the largest runtime modules are:

| Module | Approximate lines |
|---|---:|
| `services/position_service.py` | 1,968 |
| `scripts/run_live.py` | 1,552 |
| `execution/order_manager.py` | 1,321 |
| `services/trade_service.py` | 1,237 |
| `backtest/prospective_execution.py` | 1,206 |
| `data/providers.py` | 880 |
| `db/queries.py` | 858 |

File length alone is not a particularly useful quality metric.

The more significant problem is that the largest methods combine multiple state transitions with database writes, exception handling, metrics, operational warnings, network calls and research telemetry.

### PositionService

The main monitor handles:

- Manual intervention.
- Quote recovery.
- Quote outage escalation.
- Position valuation.
- Profit decisions.
- Order execution.
- Exit persistence.
- Settlement.
- Notifications.
- Research evidence collection.

The main monitoring method spans approximately 790 lines.

### TradeService

The entry method spans approximately 690 lines, combining strategy selection, risk rechecks, broker admission, persistence, metrics and notifications.

These large methods make it difficult to establish which failures should be fatal and which should be recoverable. Findings 05, 07, 11 and 15 are examples of that difficulty.

### SimulationEngine

Two substantial simulation paths independently implement similar position-management loops.

The database runner also temporarily replaces module-level chain-loading functions to inject database data.

See [run_backtest_db.py, lines 1067–1092](src/butterfly_guy/scripts/run_backtest_db.py#L1067-L1092).

Global monkey-patching makes exception safety and concurrent simulations harder to reason about.

**Recommendation**

Avoid an architectural rewrite.

Extract only the boundaries that already have different failure semantics:

- Entry admission and lock ownership.
- Broker fill persistence.
- Secondary reporting.
- Settlement evidence selection.
- Shared position decision evaluation.

Pass chain data directly into the simulator where practical.

The project would benefit more from a few smaller functions with explicit inputs and outputs than from additional frameworks or services.

---

# 8. Additional findings

These are worth addressing opportunistically.

| Finding | Evidence | Recommendation |
|---|---|---|
| Reward/risk maximum is soft | [butterfly_selector.py](src/butterfly_guy/strategy/butterfly_selector.py#L74-L84) falls back to the original candidate pool if every candidate exceeds the maximum | Clarify whether this is a preference or a hard eligibility constraint |
| NDX can use stale VIX | [trade_service.py](src/butterfly_guy/services/trade_service.py#L416-L447) conditions VIX freshness on width buckets, which NDX lacks | Apply freshness requirements whenever VIX determines selection |
| Cross-width ranking can discard configured settings | [width_selection.py](src/butterfly_guy/strategy/width_selection.py#L23-L29) constructs a selector with defaults in its normal path | Pass the effective strategy settings consistently |
| XSP recovery's floor-wing exception is not restricted to wings | [position_quote_recovery.py](src/butterfly_guy/services/position_quote_recovery.py#L61-L91) applies the condition to every leg | Require an outer leg explicitly. Recovery is currently opt-in and disabled in the checked-in config |
| Entry fill evidence can be overwritten by exit evidence | Both services use `broker_fill_evidence`, and [close_trade()](src/butterfly_guy/db/queries.py#L320-L342) merges metadata at the top level | Retain distinct entry and exit evidence fields |
| Multiple open positions are only partly recovered | [run_live.py](src/butterfly_guy/scripts/run_live.py#L1375-L1404) adopts the first row, while database uniqueness applies per underlying and day | Refuse unsupported multi-row recovery explicitly |
| Simulator exit price floor differs from paper fills | [simulation_engine.py](src/butterfly_guy/backtest/simulation_engine.py#L91-L93) floors the result at 0.05 | Preserve historical behavior under a named profile and reconcile current runtime behavior separately |
| Entry and exit price conventions use different mark sources | [data/schemas.py](src/butterfly_guy/data/schemas.py#L41-L43) uses provider marks, while some ladder calculations use bid/ask midpoints | Record and label each distinct price convention |

---

# 9. Assessment of individual trading products

## SPX

SPX should remain the focus of development.

It has the best evidence base, strongest operational controls and most substantial execution research.

The immediate objective should be learning whether the existing strategy remains economically viable under actual eligible fill conditions.

I would resist adding directional filters, volatility indicators or further exit variants until that question is resolved.

## NDX

The separate width configuration is justified. Its larger nominal index level and different option market make simple SPX scaling questionable.

There is a significant methodological issue with the volatility anchor. The current strategy uses VIX to anchor NDX decisions even though VIX is derived from SPX options.

That can be a useful proxy, but it introduces basis risk.

I would require the existing NDX research and native-quote fidelity work to establish whether the proxy is adequate before considering deployment.

The relevant starting points are:

- [NDX configuration](configs/config_ndx.yaml)
- [NDX research development](docs/research/ndx-strategy-development.md)
- [NDX prospective provenance](docs/research/ndx-strategy/NDX-02-prospective-provenance.md)

**Recommendation:** Keep NDX experimental.

## XSP

The independent research record is unusually clear about negative findings.

The [November independent XSP study](docs/research/xsp-independent-research-2026-11-12.md) and subsequent [quiet-day study](docs/research/xsp-quiet-flies-2026-11-12.md) provide good reasons to avoid repeating similar parameter searches.

XSP also has challenging cost economics. At the frozen $0.65 per-contract fee assumption, a one-lot round trip costs $5.20 before spread costs.

Against a 0.30-point entry debit, that represents approximately 17.3% of the initial premium.

Small differences in execution can dominate the strategy's expected payoff.

**Recommendation:** Preserve XSP's independent status and existing negative research conclusions. I found no compelling new evidence that warrants reopening those rejected experiments.

---

# 10. What ButterflyGuy does particularly well

Several design decisions deserve preservation.

## Durable broker order intents

Persisting order intent before submission and retaining broker order identity addresses one of the most difficult problems in automated trading.

The project correctly recognizes that application state and broker state cannot be updated atomically.

[OrderManager](src/butterfly_guy/execution/order_manager.py) and [broker intent queries](src/butterfly_guy/db/queries.py#L480-L662) establish a good foundation for reconciliation.

## Avoiding blind order resubmission

The Schwab client distinguishes ordinary retryable requests from order placement.

See [schwab_client.py, lines 315–344](src/butterfly_guy/data/schwab_client.py#L315-L344).

An ambiguous submission is treated seriously. The code does not simply repeat an order because the HTTP response was lost.

This is a critical property to retain.

## Post-cancellation reconciliation

The order manager explicitly checks whether an order filled during cancellation and refuses to proceed when its final state remains uncertain.

This is significantly stronger than implementations that treat a cancel request as proof that an order can no longer execute.

## Separate live and paper environments

The supervised SPX pilot has its own Compose project, database, chain journal, deployment lifecycle and monitoring.

That independence makes concurrent comparison possible and reduces the risk of contaminating paper evidence.

## Guarded trade closure and settlement corrections

The database uses guarded updates to prevent duplicate trade closure.

The provisional settlement correction updates both trade accounting and the corresponding risk adjustment in one SQL statement.

See [queries.py, lines 357–390](src/butterfly_guy/db/queries.py#L357-L390).

This is a good example of keeping a critical invariant close to the database.

## Research governance

The repository has implemented several practices frequently missing from systematic trading projects:

- Frozen experiment manifests.
- Source and configuration hashes.
- Explicit holdout consumption.
- Paired comparisons.
- Block bootstrap inference.
- Multiple execution assumptions.
- Parameter-neighborhood investigations.
- Documented negative results.
- Calendar-first prospective accounting.
- Preservation of deferred observations.

The [research core](docs/research/research-core.md) is one of ButterflyGuy's strongest assets.

## Recognition of monitoring-cadence bias

The project correctly identified that alternative exits cannot be evaluated reliably when high-frequency monitoring stops at the original exit.

The [monitoring cadence results](docs/research/monitor-cadence-exit-design-results.md) explicitly acknowledge this limitation.

Continuing to record post-exit observations is a meaningful improvement. It enables better counterfactual research without altering trading behavior.

---

# 11. Tests that would deliver the most value

The repository contains extensive automated testing and CI infrastructure.

The largest remaining opportunities concern interactions between components.

| Priority | Test scenario | Required invariant |
|---|---|---|
| Critical | Account snapshot temporarily returns incomplete JSON | Exit ownership remains unchanged |
| Critical | Shutdown begins during entry admission | No unmanaged broker position |
| High | Position appears late after confirmed entry | No false operator handoff |
| High | Broker exit fills and database close fails | No duplicate order, durable recovery required |
| High | Early-close session reaches its scheduled final minute | Eligible settlement is evaluated |
| High | Initial walk becomes unpriceable | Session-level stopping policy is respected |
| High | Exit remains outstanding past 60 seconds | Pricing report cannot return a clean continue verdict |
| High | Same strike returns a different option series | Observation is rejected |
| High | Monitor restarts after touching breakeven | Identical subsequent exit decision |
| Medium | Risk query fails while advisory lock is held | Connection and lock are released |
| Medium | Paper settlement receives only morning candles | Result remains unresolved |
| Medium | Entry chart or notification takes 30 seconds | Position monitoring starts independently |
| Medium | Actual broker fees are posted | Risk and reporting reconcile consistently |

I would prioritize deterministic fixtures and fault injection over increasing general test coverage percentages.

A particularly useful shared fixture would contain one complete synthetic session with explicit input timestamps, fills, missing data, restarts, cancellation outcomes and settlement evidence.

Feed that same fixture into runtime decision logic and replay logic. Compare the decisions and accounting event by event.

---

# 12. Recommended development roadmap

## Phase 1 — Close the remaining live safety gaps

Address findings 01, 02, 05, 06, 07 and 08.

The acceptance criteria should be concrete:

- Incomplete broker data cannot establish flatness.
- Operator exit ownership requires credible evidence.
- All guarded shutdown paths drain admitted entries.
- Confirmed fills cannot disappear into secondary-error handling.
- Entry policy is enforced across successive loop iterations.
- Incomplete pricing evidence cannot produce a favorable verdict.
- Account approval is independently verifiable.

I would complete these items before expanding real-money operation.

## Phase 2 — Restore trustworthy research evidence

Address the early-close defect first.

Then reconcile:

- Entry and exit price conventions.
- Fee assumptions.
- Actual fill-dependent position decisions.
- Missing-data behavior.
- Opening and settlement timestamps.
- Monitoring cadence.
- Restart behavior.

Preserve all existing frozen results, including unfavorable outcomes.

## Phase 3 — Measure the economics of the current strategy

I would concentrate the quantitative work on four questions.

### A. What is the actual cost of obtaining a position?

Measure:

- Selection mark versus first admissible limit.
- First limit versus actual fill.
- Fill probability.
- Time to fill.
- Missed trades.
- Subsequent value of missed opportunities.

### B. Does the exit policy add value?

Compare every eligible exit against holding the identical butterfly to settlement.

Include the additional execution costs.

### C. Does execution improvement preserve the large winners?

Patient limit orders can improve average entry price while disproportionately missing rapidly appreciating butterflies.

For this particular payoff distribution, that possibility is especially important.

### D. Is performance robust across independent market conditions?

Continue prospective evaluation under a fixed policy. Retain chronological splits, settlement contribution, concentration and drawdown reporting.

Avoid interpreting repeated inspection of the established development window as fresh validation.

## Phase 4 — Simplify incrementally

Once the behavioral tests exist:

- Shorten the entry and position orchestration methods.
- Consolidate repeated decision semantics.
- Remove global simulation monkey-patching.
- Convert misleading configuration options into explicit, documented behavior.
- Separate durable execution outcomes from optional reporting.

There is no compelling case for a language rewrite, microservice migration, distributed event bus or machine-learning subsystem.

---

# 13. Final judgment

ButterflyGuy has reached the point where the marginal value of additional engineering sophistication is declining.

The project already has most of the infrastructure necessary to answer the important trading questions.

The central unresolved issue is whether its favorable terminal payoff distribution survives realistic entry selection, brokerage execution, missed fills, fees and changing market conditions.

The checked-in evidence currently supports the following conclusions.

| Question | Conclusion |
|---|---|
| Can the system collect useful options data? | Yes |
| Can it construct and manage butterfly positions? | Yes |
| Are its primary broker safeguards thoughtfully designed? | Yes |
| Is the supervised pilot operationally mature? | Substantial progress, with important remaining gaps |
| Is historical profitability demonstrated under some assumptions? | Yes |
| Is durable executable profitability established? | No |
| Is increased capital allocation supported by the reviewed evidence? | No |
| Is further development justified? | Yes |

**My recommendation is to preserve the core strategy for measurement, correct the confirmed execution and research defects, and resist further parameter optimization until the existing strategy has been evaluated under credible execution conditions.**

The most valuable outcome of the next development cycle would be a trustworthy answer about the strategy's economic viability, even if that answer is unfavorable.

---

## Review methodology and limitations

This was a strictly read-only review of the local repository, its Git history and available research branches.

I examined the runtime, broker integration, execution lifecycle, strategy, risk management, position monitoring, database queries, settlement logic, deployment scripts, research systems, stored experiment evidence and relevant tests.

I also performed isolated, in-memory reproductions of selected functions using synthetic inputs and independently recalculated historical and prospective accounting results from existing records.

I did not:

- Modify files or repository state.
- Run the application, deployment scripts or trading services.
- Connect to Schwab or any live trading infrastructure.
- Access credentials or token contents.
- Query production databases.
- Execute the full test suite, which can create caches and test artifacts.
- Reconstruct historical trades from raw production option chains.
- Fetch or synchronize remote Git branches.

The findings establish code behavior and the characteristics of the available evidence. They do not certify the current deployed environment or establish that every identified failure has occurred in production.

The working tree remained clean throughout the review.
