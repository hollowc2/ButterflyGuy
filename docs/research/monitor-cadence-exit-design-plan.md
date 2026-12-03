# Monitor cadence, exit confirmation and leg fetch: plan and pre-registration

Status: **APPROVED by the owner 2026-11-16 (stop point 1), with the proposed decision rule
in section 4. This commit is the pre-registration.** Section 6's results are added after the
Tuesday 2026-11-17 probe; its criteria were fixed here and it failed two of them (section 6). No confirmation-set trade exists yet.

Task brief: `docs/research/monitor-cadence-exit-design-prompt.md` (main checkout). Times are
Pacific unless marked; the DB and crontab are UTC.

## Amendment 1 (owner-approved 2026-11-16, before any post-exit trade existed)

**Why:** the Aug–Nov development set cannot score any arm that changes an exit. Polls end at
the recorded exit, so every later exit was valued on 1-minute snapshots
(`monitor-cadence-exit-design-results.md`). No post-exit trade had been recorded or read when
this amendment was made.

**New split.** Both sets use only qualifying post-exit trades, as defined under "Confirmation
set" in section 1:

- `trade_date` ≥ 2026-11-17;
- `direct` access mode;
- an as-live match;
- post-exit coverage with no gap over 30 s.

They are taken in trade-date order:

| Set | Trades | Role | Expected (one trade a session) |
|---|---|---|---|
| Development | 1–30 | Step 1 selection | about end of December 2026 |
| Confirmation | 31–60 | Step 2 confirmation, run once | about mid-February 2027 |

Both sets refuse 1-minute data.

**Everything else is unchanged:** the grid (section 2), pricing (section 3), metric, selection
rule and confirmation rule (section 4). Step 1's "if none qualifies, stop" applies to the new
development set.

**Former development set:** the Aug–Nov 2026 trades become the exploratory *pilot* set. They
are reported, never used for a decision.

**Plumbing:** it ships now and does not wait for the study. Every default reproduces today's
behavior.

## Phase 0 findings this plan relies on

- **Cadence is set by the data path, not just `poll_interval = 2`.** Polls are sleep 2 s +
  work. Direct chain work is about 0.6 s, so the cadence is 2.6 s (trade 415, 3.6% exact
  repeats). Gateway-era paper SPX ran at 2.06 s median, but 75–78% of polls in Oct–Nov
  repeated the previous poll exactly: the gateway answered from a 4 s cache, so new
  information arrived every ~4–6 s. Aug–Sep repeat share was 19–35%.
- **The live pilot adds about 0.7 s to every 5th poll** (the operator-close check reads the
  account and orders). Paper does not.
- **PR #80 went live 2026-11-16 15:20 PT.** `post_exit_leg_quotes` has 0 rows. Paper SPX
  runs `direct` from the next session (Tue 11-17) on.
- **Live exit pricing is not mid.** `execute_exit` (live) anchors on the median of recent fly
  bids and starts at bid + (steps − 1) × 0.10 = **bid + 0.30**, stepping down. Trade 415:
  bid 1.00 → limit 1.30, filled ~1.1 s after the signal (mid 1.85). Paper exits fill at the
  signal mark.
- **Load at the busiest hour (11:00 PT 11-16):** SPX live pilot ~40.5 Schwab req/min
  (chain 22.4, account 8.1, orders 8.1, quotes 2); gateway upstream ~17/min (NDX + XSP);
  ~57/min combined. The repo does not record Schwab's limit.

## 1. Data and split

### Extraction (reproduces the 2026-11-16 inputs exactly)

Run against the Helios DB; it reproduced 109 trades, 1,084,359 poll rows and 112,379 minute
rows. `post_exit.csv.gz` uses the polls query on `post_exit_leg_quotes` (no peak/drawdown).

```sql
-- trades.csv.gz
select id, trade_date, direction, wing_width, lower_strike, center_strike, upper_strike,
       entry_price, entry_time, exit_price, exit_time, exit_reason, pnl, peak_value, quantity,
       -- Amendment 3: entry fill model and the entry observation's mark and ask
       metadata->>'paper_fill_model' as paper_fill_model,
       (metadata->'entry_execution_diagnostics'->>'observed_mark')::float
           as entry_observed_mark,
       (metadata->'entry_execution_diagnostics'->>'observed_ask')::float
           as entry_observed_ask
from butterfly_trades t
where underlying = 'SPX' and status = 'CLOSED'
  and exists (select 1 from monitoring_leg_quotes q where q.trade_id = t.id)
order by id;

-- polls.csv.gz
select trade_id, ts, strike, option_type, bid, ask, mark, spot_price, fly_mark,
       peak_value, drawdown_pct
from monitoring_leg_quotes where underlying = 'SPX' order by trade_id, ts, strike;

-- minute.csv.gz (collector snapshots of the three legs, entry to 16:00 ET)
select t.id as trade_id, s.snapshot_time as ts, s.strike, s.bid, s.ask, s.mark, s.spot_price
from butterfly_trades t join option_chain_snapshots s
  on s.underlying = 'SPX' and s.expiration = t.trade_date and s.option_type = t.direction
 and s.strike in (t.lower_strike, t.center_strike, t.upper_strike)
 and s.snapshot_time >= t.entry_time
 and s.snapshot_time <= (t.trade_date + time '16:00') at time zone 'America/New_York'
where t.underlying = 'SPX' and t.status = 'CLOSED'
  and exists (select 1 from monitoring_leg_quotes q where q.trade_id = t.id);
```

Phase 2 commits this as a small extraction script so later runs are reproducible.

### Matching

A trade is usable only if the as-live replay (`PeakTrailer` with the current config, raw
polls, confirmation 1) reproduces the recorded exit: **same reason and within 10 s**, or
both cash-settled. Mismatches are excluded and counted.

Current match rate: 82 of 109. By month: Jun 3/18, Jul 10/21 (older exit config), Aug
20/20, Sep 18/18, Oct 21/21, Nov 10/11.

### Development set (already seen)

Matched SPX trades with `trade_date` 2026-08-01 to 2026-11-16: **69 trades**. Caveats:

- After a recorded exit, a later-exiting arm continues on **1-minute** collector data, so
  its delayed exit can land up to 60 s late. Each arm reports the trades where this
  happened, and results are shown with and without them.
- Most Oct–Nov dev polls are gateway repeats. Results are reported for Aug–Sep and Oct–Nov
  separately.

### Confirmation set (not yet recorded)

Paper SPX trades with `trade_date` ≥ 2026-11-17, `direct` access mode, and an as-live
match. Trade coverage rules:

- A trade that exits needs post-exit polls from the exit to 16:00 ET with **no gap > 30 s**.
  Otherwise it is excluded and counted. The confirmation replay **refuses** minute data.
- A cash-settled trade is covered by its monitor polls (the monitor runs until the close).
- Any live-pilot trade (if live resumes) is reported separately, not pooled: its cadence
  and exit pricing differ.

**Minimum: the first 30 qualifying trades**, analysed once. At about one trade per session,
that is around the end of December 2026. The power section explains the number.

## 2. Candidate grid

Thresholds stay at today's regime values (0.60 / 0.90 / 0.75) in every arm. Nothing in the
evidence justifies moving them, and moving them jointly would multiply the grid.

### Definitions (shared by research and live once shipped)

- **Time-based confirmation, T seconds:** exit at the first poll where the value has been
  beyond the threshold on every poll since the first breach poll, and
  `ts − first_breach_ts ≥ T`. A poll back inside the threshold resets it. T = 0 is today's
  rule. It does not depend on cadence.
- **Quality peak, window W seconds:** the peak is updated from the causal median of fly
  marks over the last W seconds instead of the raw mark. The current value stays raw.
- **Leg filter:** reject a poll if any leg is crossed, missing, or its spread exceeds
  max(0.50, 4 × the median of that leg's previous 30 accepted spreads). Rejected polls
  change neither peak nor value. Same as the 11-16 study.

### Primary candidates (adoption is possible)

| Arm | Rule |
|---|---|
| A0 | Current: T = 0, raw peak, no filter |
| C1 | T = 5 s |
| C2 | T = 10 s |
| C3 | T = 20 s |
| C4 | Quality peak W = 10 s, T = 0 |
| C5 | Quality peak W = 10 s, T = 10 s |
| C6 | Leg filter, T = 0 |

### Diagnostics only (reported, never adopted from this study)

- Decision cadence by subsampling the recorded polls: 5, 10, 15, 30, 60 s, with T = 0.
  These set the price of slowing down. The 2 s poll stays unless a slower cadence is
  needed for load, and today's load does not require it.
- Count-based confirmation: 2 and 3 polls. They behave differently on gateway repeats and
  on direct data, which is why time-based confirmation is the candidate.
- Causal median of 10 s applied to both peak and value.

## 3. Exit pricing

Every arm is valued three ways at its exit poll; settlement is the same in all three.

| Model | Exit price | Role |
|---|---|---|
| Mid | Fly mark at the exit poll | Paper convention; upper bound |
| Natural | lo_bid + up_bid − 2 × ce_ask | Lower bound |
| **Ladder (primary)** | **min(mid, natural + 0.30)** | **What the live ladder's first step submits; ranking model** |

The ladder model is derived from `execute_exit`, not fitted. Three real exit fills exist:
two manual exits at mid on 10-19 and trade 415 at exactly natural + 0.30. When ten or more
bot exits exist, it gets refitted. Commission is $1.15 per contract on every model.

## 4. Primary metric and decision rule (fixed in advance)

**Metric:** the paired per-trade P&L difference, arm minus A0, in $ per 1-lot, under the
ladder model. Confidence intervals use the block bootstrap in `research/evaluate.py` (block
5, 5,000 resamples, seed 20261117).

**Step 1, selection on the development set.** Among C1–C6, keep arms whose dev mean is ≥ 0
under **all three** pricing models. Select the one with the highest ladder-model dev mean.
If none qualifies, stop: keep current values and ship only the plumbing. The confirmation
set is then not needed for this decision.

**Step 2, confirmation of the single selected arm (k = 1).** On the first 30 qualifying
confirmation trades, adopt the arm only if all of the following hold:

1. the paired mean is ≥ 0;
2. the lower one-sided 90% bound is > −$20 per trade (non-inferiority margin);
3. the worst single-trade difference is ≥ −$300;
4. the mean under the natural model is ≥ 0.

Otherwise keep current values and ship the plumbing.

### Why this rule, and not "lower 90% bound > −$2"

The dev-set per-trade SD of the paired difference is about $107 for C-type arms (conf2: 107,
med5: 106, conf3: 150) and about $33 for cadence arms.

| n trades | SE at SD 110 | Min. detectable effect (80% power, one-sided α 0.10) |
|---|---|---|
| 20 | $24.6 | $52 |
| 30 | $20.1 | $43 |
| 60 | $14.2 | $30 |

Effects of a few dollars per trade are undetectable at any reachable sample: +$5 at SD 110
needs about 2,200 trades. Under the "lower bound > −$2" rule with 20 trades, an arm with a
true +$5 effect passes about 16% of the time, so the rule is close to "never adopt".

The proposed rule is honest about that. It asks the confirmation set to show the arm is
**not clearly harmful**: a true −$20 arm passes about 10% of the time. The case for adopting
a rule must also come from mechanism, such as robustness to one-poll spikes like trade 415
and cadence independence, not from a P&L win. **If you prefer the strict rule, say so; it
changes nothing else in the plan.**

## 5. Secondary diagnostics (per arm, descriptive)

- exits changed vs A0, and the median and max change in holding time;
- how often a one-poll spike sets the peak (raw vs arm);
- signal-to-submit and signal-to-fill time, where broker data exists;
- per-regime breakdown (morning / late morning / afternoon) and Aug–Sep vs Oct–Nov;
- trades continued on minute data (dev only);
- request load: SPX monitor requests/min = 60 / cadence per held position. The rules add
  none.

## 6. Fetch design: three leg quotes vs full chain

Probe: `get_option_chain` vs `get_quotes` for three SPXW legs, 20 back-to-back pairs.
Pre-set criteria to switch the monitor's default to `quotes` on direct mode:

1. median latency ≤ chain median, with payload smaller;
2. same-moment parity: bid and ask equal or within $0.05 on ≥ 95% of leg pairs;
3. per-leg quote time no older than the chain's on ≥ 95% of pairs;
4. no added request load (one request per poll either way).

### Probe result (run 2026-11-17 09:31–09:37 PT): criteria 2 and 3 FAIL, default stays `chain`

The probe ran 1.5 h late; the 08:03 PT trigger did not fire. Conditions: VIX 25.1, SPX
~7,350, puts 7330/7350/7370, paper trade 417 open (paper exits, no broker order working).
41 read-only requests, none failed. Raw output and analysis script:
`reports/research/spx-monitor-cadence-exit/probe/` (gitignored).

| Criterion | Chain | Quotes | Result |
|---|---|---|---|
| 1. Latency, median (p90, max) | 0.59 s (0.69, 2.76) | 0.33 s (0.65, 0.66) | PASS |
| 1. Payload, median | 652 KB (540 contracts) | 4.6 KB | PASS |
| 2. Bid and ask within $0.05 | n/a | 7 / 60 leg pairs (12%) | FAIL |
| 3. Quote time no older than chain's | n/a | 30 / 60 (50%) | FAIL |
| 4. Requests per poll | 1 | 1 | PASS |

Other facts: no missing symbols or quote times (0 / 60). Both sources have the same leg
spread (median $0.20) and define mark = (bid + ask) / 2 on 60 / 60 legs. Age at receipt
(receipt time minus quote time) has median 178 ms for quotes vs 438 ms for chain.

**Why 2 and 3 fail: the probe's design, not shown to be the data.** The two requests in
a pair start 0.3–0.6 s apart, and at VIX 25 these legs moved more than $0.05 between
consecutive chains in 57 of 60 cases. No pair had quote times within 150 ms of each other,
so the probe cannot separate source differences from market movement. The fly mark
difference (chain − quotes) has median $0.00 and mean +$0.015 over 20 pairs, 13 of them
within $0.05: no sign of bias, which is what timing noise predicts. Criterion 3 is a coin
flip by construction: whichever request lands second carries the newer quote. These are
explanations, not a pass; the criteria were fixed in advance and are not reinterpreted here.

**Consequence:** no leg-quote fetch PR. The monitor keeps the chain. A redesigned probe
(both requests fired concurrently, run on a quiet session, compared on the fly mark) would
need a new pre-registered criterion and owner approval before it runs.

### Probe 2 pre-registration (owner approved a re-test 2026-11-17 ~09:45 PT)

Written and committed before the run. Same session, same three legs chosen from the spot
at start. 24 pairs, 15 s apart, 48 read-only requests (same load as probe 1). In each pair
the chain and quotes requests are **fired concurrently**, the quotes request starting 0,
0.15 or 0.30 s after the chain request (cycled), since the chain takes ~0.25 s longer.

The monitor may switch its default to `quotes` on direct mode only if **all** hold:

1. **Same-moment leg parity:** among leg pairs whose two quote times are within 100 ms,
   bid and ask both within $0.05 on ≥ 95%. Needs ≥ 15 such leg pairs; fewer means
   **inconclusive**, and the default stays `chain`.
2. **No fly bias:** across all pairs, the mean fly-mark difference (chain − quotes) lies
   within ±$0.03, and |difference| ≤ $0.10 on ≥ 90% of pairs.
3. **Freshness:** median quote age at receipt (receipt time − quote time) for quotes is
   ≤ the chain's.
4. **Completeness:** no missing leg or missing quote time in any quotes response.
5. Criterion 1 of probe 1 (latency, payload) still holds.

Probe 1's results stand as recorded. Probe 2 is the last chain-vs-quotes test for this
study. If it fails or is inconclusive, the chain stays and the question is closed.

### Probe 2 result (run 2026-11-17 09:43–09:49 PT): criterion 1 FAILS, chain stays, question closed

VIX ~25.8, SPX ~7,340, puts 7320/7340/7360, 24 pairs, 48 requests, none failed.

| Criterion | Result | |
|---|---|---|
| 1. Leg parity, quote times within 100 ms | 14 / 22 leg pairs (64%), needed 95% of ≥ 15 | **FAIL** |
| 2. Fly-mark bias | mean −$0.017; 22 / 24 pairs within $0.10 | pass |
| 3. Age at receipt, median | quotes 179 ms vs chain 443 ms | pass |
| 4. Missing legs or quote times | 0 / 72 | pass |
| 5. Latency / payload, median | quotes 0.31 s, 4.6 KB vs chain 0.63 s, 652 KB | pass |

**What the mismatches look like (descriptive, does not change the verdict):**

- At quote-time gaps of 0–12 ms, all 9 leg pairs matched exactly.
- All 8 mismatches came at gaps of 50–95 ms. Each was a single $0.10 tick, and the legs
  moved together within a pair (pairs 4 and 9: all three legs).
- That pattern fits the market moving between two snapshots rather than the sources
  disagreeing. The 100 ms window was too wide for a VIX 25 session.

Neither probe found evidence that `get_quotes` serves different prices. But the
pre-registered test was not passed, and keeping the chain costs only ~0.3 s and ~650 KB per
poll. **Decision: the monitor keeps the chain; no leg-quote fetch PR.** The fallback design
above is not built.

**Fallback:** if any held leg is missing or has no quote time in a quotes response, that
poll fetches the chain, as today. Two consecutive fallbacks raise the existing
market-data-degraded path.

**Unchanged:** the full chain stays for the collector, entry, settlement fallback and
`exit_mark_parity_report`.

**Gateway mode** has `/v1/quotes` (`get_available_quotes`, with `event_timestamp`, `stale`
and `missing_symbols`). NDX and XSP are out of scope unless you ask, so gateway mode keeps
the chain.

## 7. Backtest implications

**December 1 clarification:** the numerical cadence-cost claim below is superseded
by the [pilot results](monitor-cadence-exit-design-results.md#why-the-development-set-cannot-score-these-arms).
The apparent cost and its opposite-signed subsampling result depend on truncated
post-exit paths. Neither is a measured cost of slower polling. Do not apply a
-$15/trade adjustment in new research.

- **Simulating the rules on 1-minute history:** T > 0 confirms at the next bar if the value
  is still beyond the threshold, a 60 s delay instead of T. The quality peak uses the bar
  value, so W ≤ 60 s is a no-op.
- **Documented bias:** 1-minute decisions cost about −$15/trade vs the recorded polls
  (95% CI −21 to −9). Minute backtests of any arm carry a bias of that order. They are fit
  for ranking entry rules, not exit-confirmation rules.
- **Recommendation:** do not switch `run_backtest_db` to `monitoring_leg_quotes`. After
  Phase 3, add an opt-in research dataset that replays monitor polls for SPX sessions since
  2026-08 (as-live matched), for exit-rule studies only.

## What happens next

| Step | When | What |
|---|---|---|
| Probes 1–2 | Done 2026-11-17 09:31 and 09:43 PT | Both failed pre-set parity criteria; monitor keeps the chain (section 6) |
| Phase 2 pilot analysis | Done 2026-11-16 | Replay extended; Aug–Nov pilot run; no arm scorable (results doc) |
| Phase 3 PR 1 | Now (Amendment 1) | Config plumbing (poll interval into config, defaults unchanged) |
| Development run | After 30 qualifying post-exit trades (~end Dec) | Select one arm, or stop |
| Confirmation run | After trades 31–60 (~mid-Feb 2027) | Run once on the selected arm |

## December 1 implementation readiness and continuation plan

This dated addendum records the owner's request to continue research and formulate
a plan while deferring deployment until after the market settles. It does not
change the approved arm grid, selection criteria, confirmation split, trading
configuration or order routing. Research outcomes do not authorize activation.
Following the independent review, the proposed changes to inclusion and settlement
requirements below were held for owner review and are now governed by **Amendment 2**
(owner-approved 2026-12-01 20:41 PT). Calling them implementation repairs did not
exempt them from amendment review.
The approved plan before this addendum is preserved with the
[readiness manifest](../../reports/research/spx-monitor-cadence-exit/readiness-20261201T1659Z/manifest.json).

### Findings established before further evaluation

The read-only **16:59:05 UTC / 08:59:05 Pacific** coverage audit covers completed
paper sessions with trade dates in **[2026-11-17, 2026-12-01)**. It found eight
closed paper SPX trades. Six intraday exits have complete three-leg post-exit
observations through the calendar close, with maximum internal gaps of
4.58–9.24 seconds. The two cash-settled trades have monitor observations ending
about 1.2 seconds before their calendar close; they do not require post-exit polls.
November 27 is an early-close session. These are coverage candidates, not eight
certified qualifying trades: direct-mode provenance and as-live matching have
not yet been established for each trade. Access mode is absent from the queried
per-trade metadata; cadence or date alone does not attest it.

Today's paper trade 440 and live trade 100001 are recorded separately and still
have incomplete sessions. Their ongoing post-exit recordings cannot establish
full-session eligibility yet. Live pilots remain outside the paper development
and confirmation cohorts. Thus the completed-paper **upper bound is eight of 30**;
do not run an economic selection on this partial cohort. No C1–C6 outcomes or
rankings were computed during this audit.

Offline reproductions identified the following prerequisites:

1. **Calendar close is wrong on early-close days.** `session_bounds()` currently
   uses 16:00 ET for every date. For November 27 it returns 21:00 UTC instead of
   the calendar's 18:00 UTC, a three-hour discrepancy. This is a research-helper
   implementation defect, not evidence of a live strategy defect.
2. **Truncated cash-settled paths can falsely qualify.** A synthetic offline
   cash-settled fixture with ten morning observations passes the cash-settlement
   coverage/reason gates. `replay()` values settlement at the last morning spot
   without an official close. This is a reproducible research-helper defect;
   its output is not an observed trade or usable P&L evidence.
3. **The ladder model is a capped proxy, not the submitted live limit.** With mark
   1.60 and bid 1.50, `exit_prices()` returns 1.60 for its ladder benchmark. The
   shared runtime `exit_limit('bid_ladder', ...)` returns 1.80, matching today's
   recorded first limit and eventual fill. Keep the frozen capped benchmark
   clearly labeled; do not replace it silently with assumed fills at a limit.
4. **Signal matching and execution latency must remain separate.** Today's live
   signal preceded the recorded fill by 13.236 seconds. A correct signal would
   fail the study's ten-second signal-to-recorded-exit comparison for this live
   trade. This does not justify loosening the registered paper match gate.
   Live diagnostic matching should use the persisted signal timestamp, with
   submission/fill latency reported separately.

The existing study tests passed **11/11**. They do not cover the early-close and
truncated-settlement defects above; those failing reproductions are preserved in
the readiness evidence. No research or runtime implementation was changed here.

The [September exit-policy study](spx-exits-2026-09-12/REPORT.md) rejected the
existing `profitprotector` defaults after they damaged cost-adjusted expectancy
and removed a major winner. Today's peak gain was 0.25 points; its existing
breakeven activation is 1.00 point, so it would not have armed. Do not reopen
that rejected default or tune a lower activation from this one inspected trade.
The [exit-ladder study](exit-ladder-pricing-results.md) separately selected R3
from exploratory stand-in signals. That historical candidate does not authorize
changing today's routing or assuming an R3 fill on this trade.

### Ordered work and acceptance gates

**Phase 1 — repair and validate research mechanics locally.** Own changes in
`tools/research_studies/monitor_replay_study.py` and its focused tests. Begin with
failing tests for November 27's actual close, missing final/official settlement,
truncated cash-settled monitoring, an arm that holds to expiry after A0's
intraday exit (valued at the official close, not the last post-exit spot), and a
live signal separated from its later execution. Reuse `core.time_utils.market_close_time`. Require complete lifecycle
coverage, same-session authoritative settlement evidence and no future quotes.
An unresolved held position stays unresolved; do not invent an end-of-data exit.
For paper fills, retain embedded entry commissions and charge each modeled exit
once. Keep actual live fees and hypothetical counterfactual exit fees separate.
Pass the existing study tests plus these regressions before any economic run.
Implement the inclusion/settlement changes only after Amendment 2 is approved.

Retain the registered midpoint-capped ladder model as a versioned benchmark.
Use the existing shared pricing/fill-model research for separately labeled
execution diagnostics, with the actual step timing, bid medians and tick rounding.
Any change to the primary economic model or inclusion rules needs a recorded
protocol amendment before selection; do not overwrite earlier results.

**Phase 2 — freeze the eligible paper dataset.** After each session finishes,
preserve raw held-leg and post-exit observations, session close data, trade inputs,
source/config hashes and direct-mode deployment attestation. Reject missing or
duplicate legs; disclose crossed/nonfinite quotes and timestamp gaps. Validate
calendar-aware coverage and A0 baseline matching first. Produce an inclusion and
exclusion ledger with explicit reasons, including pending provenance. Use stable
trade-date/ID order. The first 30 qualifying paper trades are development; the
next 30 remain the single confirmation cohort. Readiness checks publish counts
only while the development cohort is incomplete.

**Phase 3 — perform the registered selection once eligible.** Freeze unchanged
entry instruments and inputs, thresholds 0.60/0.90/0.75, one-lot accounting and
the original C1–C6 grid: 5/10/20-second confirmation, a ten-second causal peak
median, their registered combination and the leg filter. Use full-cadence data
through every simulated exit; refuse minute continuation. Preserve every arm,
including losses, and report paired net differences under all three declared
models, blocked uncertainty, tail losses, hold changes and any unavailable
outcomes. Apply section 4's fixed selection rule; if none qualifies, stop.
Evaluate only the selected arm once on qualifying trades 31–60 using the fixed
confirmation criteria. Do not expand the grid or retune after viewing results.

**Phase 4 — post-market reporting-release review, separately from strategy.** The
local fee/reporting fixes may be prepared for review independently of waiting
for 30 research trades. First complete the disposable-database integration tests.
After the market session and scheduled 13:45 Pacific close-out, verify the actual
close-out record, broker/database flatness, terminal intents, posted fees and
preserved final-session captures. Record current and intended images, exact
service ownership, health checks and rollback. Follow the Helios deployment
runbook and obtain explicit approval of the named reporting release before any
restart or deployment. Do not combine unvalidated strategy or routing changes
with that release. Nothing is scheduled or authorized to deploy automatically.

**Current research decision: insufficient evidence.** Eight completed paper trades
is an upper bound below the registered minimum, provenance/matching gates remain,
and two replay-mechanics defects need correction. The next executable research
step is Phase 1's offline regressions and repairs; the next post-market evidence
step is a fresh, non-overwriting capture after session close and verified close-out.

## Amendment 2 — owner-approved 2026-12-01 20:41 PT (2026-12-02 04:41 UTC)

**Status: in force.** Corey approved it on 2026-12-01 at 20:41 PT
(2026-12-02 04:41 UTC), writing: "i approve 2   1 trade is enough". It was drafted and
approved before any C1–C6 development outcome was computed. At approval, no
research helper or inclusion rule had yet been changed to apply it. The six arms, thresholds and economic
acceptance criteria remain as registered unless explicitly amended below.

1. **Calendar close.** Replace literal 16:00 ET inclusion/coverage bounds with the
   calendar close returned by `core.time_utils.market_close_time(trade_date)`.
   This includes 13:00 ET on November 27 and December 24, 2026. An intraday exit
   needs complete three-leg post-exit observations through that close, including
   the exit-to-first and last-to-close boundaries, with no gap over 30 seconds.
   Do not require observations after the actual close or use future observations.
2. **Settlement evidence and cash-settled lifecycle.** Every settlement in this
   study, baseline or counterfactual, is valued from same-session authoritative
   closing evidence for the trade date: the official index close (the
   `daily_bars` close that `reconcile_paper_settlements.py` already uses).
   `daily_bars` stores no source or load-time column, so the accepted evidence
   is defined here: the `daily_bars` row for (trade date, `SPX`), read only after
   the next session's collector has loaded it. The frozen eligibility ledger
   records, per trade date, that row's close, the table/key it came from and
   the time it was read. An arbitrary final intraday or post-exit spot is not
   settlement. This is a **trade-date eligibility requirement applied to every
   candidate trade, whatever A0's exit, and decided before any arm is scored**: an
   arm that holds past A0's intraday exit to expiry needs the same official close
   as a trade A0 held to settlement. Missing, stale, contradictory or unverified
   closing evidence means **exclude and count the whole trade** for the baseline
   and every arm; never exclude per arm, which would make inclusion depend on arm
   outcomes. Cash-settled trades additionally need complete three-leg
   held-position monitoring through the actual close, with no gap over 30 seconds
   including entry/close boundaries. Preserve unresolved rows; do not synthesize
   a terminal exit. The reporting/risk ledgers remain untouched.
3. **Direct-access attestation.** Qualify only paper trades whose monitor and
   post-exit recording path is attested as direct throughout the required window.
   Accept recorded provider observations or immutable deployment evidence tying
   effective nonsecret provider settings, source/image hashes, service/database
   ownership and restart/configuration history to that interval. Checked-in YAML,
   trade date, polling cadence or an entry-only quote does not establish this.
   Missing/conflicting attestation means exclude and count as provenance
   unavailable. Do not infer direct mode from November 17 onward by date alone.
   **Recorded provider observation (from its deployment onward):** each
   monitor start appends `{access_mode, provider, monitor_started_at}` to the
   trade's `metadata.market_data_access` list. Held and post-exit quotes come
   from that same provider for the life of the process. A trade qualifies on
   this evidence only if the list is nonempty and every entry is `direct`;
   gaps from restarts are already caught by the 30-second coverage rule. A
   `gateway` or `unknown` entry excludes the trade. An empty list falls back to
   deployment evidence and otherwise excludes the trade.
   **Earlier trades (no stamp):** attest each recording window from the paper
   release and deployment records: the effective `SCHWAB_ACCESS_MODE` and
   container start times covering entry through the close. The result per trade
   is recorded in the eligibility ledger before outcomes are scored. The
   December 1 audit found access mode absent from all candidates' per-trade
   metadata, so these trades depend on that deployment evidence.
   **Deployment-evidence inventory (read-only, 2026-12-02 ~04:00 UTC; outcomes
   not viewed).** Paper SPX ran four containers over the nine completed
   candidates (trades 417–440). Each window below has no container restart, and
   every session's entry through close falls inside one window:

   | Container start (UTC) | Evidence through | Trades | Access-mode evidence |
   |---|---|---|---|
   | 11-17 00:36:51 | 11-18 21:52 (370d110 `paper.before`) | 417, 420 | Release record `.rollbacks/spx-a283610-20261116`: `SCHWAB_ACCESS_MODE_SPX=direct` |
   | 11-19 02:40:17 | 11-19 22:08 (bd870ae `paper.before`) | 422 | Same record: `SCHWAB_ACCESS_MODE=direct` |
   | 11-19 22:09:06 | 11-20 21:07 (fe051d6 `paper.before`) | 426 | Same record: `SCHWAB_ACCESS_MODE=direct` |
   | 11-23 22:52:27 | 12-02 03:40 (replaced by the reporting release) | 428, 432, 435, 437, 440 | Inferred, not recorded on the container: compose default `${SCHWAB_ACCESS_MODE_SPX:-direct}` (unchanged since 2026-08-24); `.env` has no SPX override and was last modified 11-23 15:45, before the start. Its replacement renders identically except the image, and shows `direct`. |

   The XSP and NDX containers ran gateway mode in the same period; that does not
   affect SPX. This inventory supports direct access for all nine. It does not
   by itself qualify any trade: coverage, settlement and as-live matching are
   still decided in the frozen eligibility ledger. The fourth window's evidence
   is configuration-derived. At approval, the owner accepted that evidence as
   sufficient ("1 trade is enough", taken as answering that question).
4. **Cohort boundary.** Recompute the ordered eligibility ledger under the approved
   amendment before scoring outcomes. Freeze each included/excluded trade ID,
   reason and input hash. The first 30 eligible paper trades develop, the next 30
   confirm, ordered by trade date and ID. Calendar/provenance changes can move this
   boundary; freeze it once, not after viewing arm results. Keep live pilots
   separate and publish only readiness counts while the cohort is incomplete.
5. **Ten-bot-exit refit trigger.** The read-only December 1 18:15:41 UTC inventory
   finds **two attested unique FILLED SPX bot EXIT intents** across the paper/live
   databases: trade 415 on November 16 and trade 100001 on December 1. Order IDs
   were deduplicated internally and are not exported. October's manual tests are
   not bot exits. This is an inventory of preserved evidence, not a claim about
   undocumented broker history. It does not meet the existing ten-exit trigger.
   Recheck this inventory immediately before any development outcome is viewed.
   At ten or more attested exits, complete and freeze the required execution-model
   refit **before** development results are viewed. Record calibration inputs,
   spread buckets, unavailable observations, assumptions and model hashes; quotes
   after fill detection are not execution-time NBBO. If the refit cannot be
   supported, selection stays blocked pending evidence or a further owner-approved
   amendment. Do not waive the trigger or refit after selecting an arm. A changed
   primary pricing model must be explicitly versioned and approved; retain the
   original midpoint-capped benchmark and its earlier results unchanged.

The inventory and release-config hash verification are preserved in
[`lifecycle-review-20261201T1810`](../../reports/execution_audits/spx-live-2026-12-01/lifecycle-review-20261201T1810/).
After approval, first add offline failing regressions for these amended rules and
repair only the research helper. No economic run, strategy/routing activation,
deployment or service restart is authorized by this amendment.

## Note: paper entry fill model changed mid-study (logged 2026-12-02)

Owner asked on 2026-12-02 to log the following. The owner then chose option 2,
which is now **Amendment 3** below.

- **What changed.** From the `ask_entry_v1` deployment onward, paper SPX entries
  fill at the observed ask plus fees, not at mid. Trades before it are tagged
  `mark_v1`. The deployment time is in the release record. Paper exits still fill
  at the signal mark. Modeled fees also rose from $1.15 to $1.22 per contract,
  but `tools/research_studies/monitor_replay_study.py` keeps its own `COMMISSION`
  constant at 1.15.
- **Why it matters here.** Each trade's `entry_price` is now about $0.17 higher
  (the 87-trade mean of ask − mark). Drawdown exits arm only once the fly has
  been at or above its entry price, and `min_peak_profit_ratio` scales with
  entry. So the baseline exits of `ask_entry_v1` paper trades can fire later or
  not at all compared with a `mark_v1` trade on the same path. The replay
  (`decide(..., entry=tr.entry_price)`) carries the same shift into every arm.
- **Scope.** Arms are compared on the same trade, so each paired difference is
  internally consistent. The levels and arming behavior differ across the
  boundary, though. The development and confirmation cohorts may therefore
  straddle two entry fill models.
- **Options left open.**
  1. Record `paper_fill_model` per trade in the frozen eligibility ledger and
     report results by model.
  2. Replay `ask_entry_v1` trades from their recorded `observed_mark`, so every
     trade uses the mid-entry rule the study registered.
  3. Restrict the cohorts to one model.

## Amendment 3 — owner-approved 2026-12-02 20:43 PT (2026-12-03 04:43 UTC)

**Status: in force.** Corey chose option 2 of the note above, writing "ok go with
option 2". It was approved before any C1–C6 development outcome was computed. At
approval the study held 10 `mark_v1` candidate trades and no `ask_entry_v1` trades.
Everything not named here stays as registered and as amended by Amendments 1 and 2.

1. **Study entry price.** Every trade is scored from the registered mid entry.
   For an `ask_entry_v1` paper trade, the study entry is the mark recorded at the
   entry observation plus the trade's embedded entry fee:
   `round(entry_observed_mark + entry_price − entry_observed_ask, 2)`. Other trades
   use the recorded `entry_price`, which already is mark plus fee. The study entry
   feeds every arm, A0 included: the peak floor, drawdown arming and P&L.
2. **Missing entry observation.** An `ask_entry_v1` trade without a recorded entry
   mark or ask is excluded as a whole and counted as `entry_mark_missing`, before
   any arm is scored.
3. **Matching is unchanged.** The as-live check (same reason, within 10 s) still
   replays A0 with the **recorded** entry price, because it validates the replay
   against what the bot ran. Only scoring uses the study entry. Coverage stays
   anchored on the recorded exit. A mid-entry A0 that exits later than the bot did
   is scored on the full-cadence post-exit polls, never on minute data.
4. **Exit fees.** Each modeled intraday exit is charged once, at the fee its fill
   model ran with: $1.15 per contract for `mark_v1` (and unrecorded models) and
   $1.22 for `ask_entry_v1`. Settlements carry no exit fee. Embedded entry fees
   are kept, as before.
5. **Side reports, never used to select or confirm an arm.**
   - *By fill model:* each arm's ladder paired difference split into `mark_v1` and
     `ask_entry_v1` trades. Both groups are scored from the study entry, so this
     shows whether the two periods behave differently, not the effect of the entry.
   - *At the recorded entry:* for `ask_entry_v1` trades only, the arm's ladder
     paired difference scored from the mid entry and again from the ask the bot
     actually paid (`ask_entry_at_recorded_entry`).
6. **Extraction.** `trades.csv.gz` adds `paper_fill_model`, `entry_observed_mark`
   and `entry_observed_ask` (section 1's SQL). The frozen eligibility ledger
   records each trade's fill model and study entry.

**What it does not answer.** Live entries pay the ask, so live drawdown arming
starts from a higher entry than this study models. A fly that peaks between the
mid and the ask arms in the study but not live. Selection stays on the mid entry
as registered. The recorded-entry side report shows whether an arm's advantage
holds when scored from the price actually paid; it informs, but does not change,
the decision.
