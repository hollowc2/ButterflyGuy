# SPXW Time Warp — registered replay results (2026-12-07)

**Decision: does not merit prospective paper observation.** The registered `tw|trail` policy
passes completion (D1) and fails D2–D4: it loses money overall, after removing the top five
sessions, and in all three chronological thirds. The second fly does worse than a
same-budget single fly, and Ernie's trail does worse than holding to settlement. Both
differences have 90% intervals below zero at executable prices. Even at midpoint, no arm of
the two-fly trade is positive.

Specification: [SPEC.md](SPEC.md), registered at `60b5dd2` before any return was computed
(spec SHA-256 `a9d85b0b…`, pinned in code). One run: `run-01`. Research only. No bot, config,
image, service, timer or credential was touched.

## Headline (1,381 entered sessions, 2020-01-02 → 2026-09-25 entries)

Conservative = natural fills, $1.22/contract fees, $0.05 stress per fly per traded
transaction. Per $ = net P&L / combined initial debit.

| Arm | Pricing | Completion | Net | Mean | Per $ debit | Win | PF | Max DD | Top 5 | Net ex top 5 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Time Warp, trail** | conservative | 99.9% | −$108,017 | −$78.33 | **−0.384** | 20.5% | 0.35 | $108,811 | $8,175 | −$116,192 |
| Time Warp, hold | conservative | 100% | −$67,279 | −$48.72 | −0.239 | 16.0% | 0.73 | $70,862 | $9,010 | −$76,289 |
| Time Warp, trail | $0.20 stress | 99.9% | −$157,637 | −$114.31 | −0.560 | 15.2% | 0.23 | $158,030 | | |
| Time Warp, hold | $0.20 stress | 100% | −$104,149 | −$75.42 | −0.370 | 15.8% | 0.63 | $106,757 | | |
| Time Warp, trail | midpoint | 99.9% | −$15,962 | −$11.58 | −0.069 | 33.9% | 0.85 | $17,734 | $8,405 | −$24,367 |
| Time Warp, hold | midpoint | 100% | −$4,612 | −$3.34 | −0.020 | 16.4% | 0.98 | $21,081 | $9,176 | −$13,787 |

Chronological thirds, trail conservative: −$39.9k / −$36.1k / −$32.0k. Hold: −$18.8k / −$21.9k / −$26.6k.
Average combined debit is $204 at the natural and $168 at mid. Two trail exits had no
valid closing quote within 3 minutes and are counted unresolved, not settled.

Largest winners: the best session made $1,850 (trail) or $1,869 (hold). The top five make
$8–9k, set against a $67–108k net loss. The distribution has the right-skewed shape Ernie
describes, but the tail does not pay for the body.

## Registered comparisons (matched dates, session bootstrap, 90% interval)

| Comparison | Pricing | n | A per $ | B per $ | Δ per $ [90%] | Δ $/session [90%] |
|---|---|---:|---:|---:|---:|---:|
| TW trail − TW hold | conservative | 1,379 | −0.384 | −0.239 | −0.145 [−0.231, −0.060] | −29.5 [−47.2, −12.1] |
| TW trail − TW hold | midpoint | 1,379 | −0.069 | −0.021 | −0.049 [−0.152, 0.055] | −8.1 [−25.4, 9.1] |
| TW − single (side-avg), trail | conservative | 1,287 | −0.383 | −0.307 | −0.075 [−0.120, −0.029] | −14.7 [−24.0, −5.2] |
| TW − single (side-avg), hold | conservative | 1,291 | −0.269 | −0.134 | −0.136 [−0.240, −0.027] | −27.7 [−49.5, −5.1] |
| TW both-filled − single, hold | conservative | 1,043 | −0.246 | −0.112 | −0.134 [−0.246, −0.020] | −33.0 [−58.0, −7.4] |
| TW − single (side-avg), hold | midpoint | 1,291 | −0.059 | +0.033 | −0.092 [−0.218, 0.038] | −16.1 [−37.9, 6.6] |
| TW − single (trend side), hold | conservative | 1,331 | −0.247 | −0.110 | −0.137 [−0.275, −0.007] | −27.9 [−56.6, −0.8] |

**The second fly.** Splitting the budget into two flies at 5% of max profit is worse than one
fly at 10%. Each 5% fly sits further OTM (median 64–69 points against 39–52), pays a similar
absolute spread for a smaller chance of reaching the tent, and doubles the fees. The
single fly is itself negative at executable prices (−$0.13 per $ held). It is slightly
positive only at midpoint (+$0.03 per $ side-averaged, +$0.07 per $ trend side). The
trend-side midpoint gain is just $17k over 1,370 sessions and is gone after removing the top 10.
That is the same midpoint-only pattern the 2026-11-12 study rejected.

**The trail.** Arming at +75% and giving back 75/50/30% of peak profit converts sessions
that would have settled in the tent into small exits. Every traded exit also pays the
0DTE closing spread, a second spread and a second fee. Trail minus hold is negative even at
midpoint. This is the same mechanism that sank Ernie's T2/T3 giveback on the morning fly
(PLAN.md) and H-TR1.

## Where the money goes

Per entered session, conservative vs midpoint: the entry spread costs about $36.5 (natural vs
mid on 1.85 flies), stress and exit spread bring the total to $45 (hold) or $67 (trail),
and fees add $4.9–7.8. Without any of that, held to settlement at midpoint, the trade is
about **−$3 per session**. The market prices these far-OTM 1DTE flies about fairly, so
every friction lands as a loss.

## Descriptive subgroups (exploratory; nothing is selected from them)

Time Warp, conservative, per $ of debit:

| Group | n | Trail | Hold |
|---|---:|---:|---:|
| Prior VIX close < 17 (his Zombieland) | 563 | −0.381 | −0.344 |
| Prior VIX ≥ 17 | 818 | −0.386 | −0.163 |
| Overnight (1 calendar day) | 1,055 | −0.374 | −0.172 |
| Weekend / holiday (2–4 days) | 326 | −0.419 | −0.466 |
| Pre-daily expiries (< 2022-05-16) | 328 | −0.466 | −0.248 |
| Daily-expiry era | 1,053 | −0.362 | −0.236 |
| Both sides filled | 1,077 | −0.364 | −0.228 |
| Call only / put only | 214 / 90 | −0.498 / −0.590 | −0.296 / −0.363 |

Every calendar year 2020–2026 is negative under both exits (hold −$5.7k to −$15.9k per year).
The low-VIX regime where Ernie says Time Warp belongs is the **worst** hold regime. Multi-day
(weekend) holds are worse than one-night holds, despite his σ√T argument.

## Against Ernie's stated expectations

He reports about 50% per-fly and 70–80% per-day hit rates (stream 07:31–07:59). The replay's
per-session win rate is 20.5% conservative and 33.9% at midpoint (trail). Held per-fly win
rates are 9–10%. His record includes discretionary sizing, VIX-dependent widths (today's put
side was 30 wide), fills at or below mid, and pre-market or overnight exits. None of these
can be replayed on 1-minute RTH quotes. Nothing here audits his account. The finding is that
the rule as stated, executed mechanically at observed prices, has no edge in seven years
of SPXW quotes.

## Verification

- `tests/test_time_warp.py`: 9 synthetic fixtures (ratio definition, OTM selection, leg sides
  and sizes, zero-bid wings, arming and time-windowed trail, unresolved exits, fees and stress,
  one-side fills and arm weighting). The tests pass, as do the existing `test_one_dte_eod.py`
  tests and Ruff.
- Independent re-derivation (`tools/research_studies/time_warp_check.py`, written without
  importing the study module): 90 seeded fly-lots (60 random, 30 trail exits), re-read from raw
  parquet and the Cboe close. 88 of 90 match exactly on entry natural and mid, arming
  minute, signal minute, exit credit, settlement value and P&L. The two mismatches are one fly
  (2021-03-11 single put): a floating-point tie, mark 3.675 against threshold 1.75 × 2.10 = 3.675,
  where the study's float sum fell 7e-16 short and armed 26 minutes later. An unregistered
  rerun with 1e-9 tolerance on arm/stop comparisons is in
  `run-01-checks/diag-tie-tolerance.json`. Time Warp trail changes by −$90 (−$108,107),
  hold is unchanged, single-avg trail changes by −$436, and every decision criterion is identical.
- Coverage audit (`coverage/`, pre-registration): see SPEC.md.

## Reproduction and evidence

Local and gitignored (vendor licence): `reports/research/spx-time-warp-20261207/`

- `coverage/coverage.jsonl`, `coverage/coverage-manifest.json`
- `run-01/sessions.jsonl` holds every session with its plan, fills, legs, trail state and P&L.
- `run-01/journal.csv` holds the session × arm × exit rows. `run-01/summary.json` holds all metrics.
- `run-01/manifest.json` records git SHA, spec hash, source/input hashes for 2,864 quote
  files, versions and the command.
- `run-01-checks/` holds the independent accounting and the tie diagnostic.

```bash
uv run --no-sync python tools/research_studies/time_warp.py audit \
  --out <new dir> --data-root /mnt/Repos/Trading/Butterflyguy --workers 6
uv run --no-sync python tools/research_studies/time_warp.py run \
  --out <new dir> --data-root /mnt/Repos/Trading/Butterflyguy --workers 6
uv run --no-sync python tools/research_studies/time_warp_check.py \
  --run <run dir> --data-root /mnt/Repos/Trading/Butterflyguy --out <file>
uv run --no-sync pytest tests/test_time_warp.py -q
```

## What this does not cover

Unregistered readings remain untested: "touch" as price reaching the fly, a value-based
trail, VIX-dependent widths, fills inside the spread, and pre-market exits. None was
run. Running them now would be tuning on inspected data. The only route to new evidence is
measured complex-order fills for far-OTM 1DTE flies, because even the midpoint result leaves
no margin. Given the owner's research-only preference, nothing is proposed for scheduling.

## Addendum — Time-Warp-specific early profit-taking (exploratory, post hoc)

The owner noted that Time Warp profit management should be specific to the trade, with profits
often taken early (in the stream: "saw it make about three bucks, so I just got out" at 10:00).
Nine rules were fixed in `tools/research_studies/time_warp_exits.py` and committed at
`95366b3` before running. They use run-01's exact fills, each fly managed independently, at
the same costs. All nine are reported; none is selected. Evidence:
`exits-exploratory-01/`.

32% of Time Warp flies can be closed at a profit (natural credit > debit) at some minute by
10:00 ET, so early profits are common. Taking them does not pay:

| Rule (per fly) | Early exits | Net | Per $ | Win | 2020–22 | 2023–26 | Mid net | Mid per $ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| hold (= run-01) | 0% | −$67,279 | −0.239 | 16% | −$20.3k | −$47.0k | −$4,612 | −0.020 |
| close at 09:45 | 100% | −$153,251 | −0.545 | 14% | −$58.3k | −$94.9k | −$31,648 | −0.137 |
| close at 10:00 | 100% | −$163,020 | −0.579 | 15% | −$61.2k | −$101.8k | −$30,825 | −0.133 |
| close at 12:00 | 100% | −$143,876 | −0.511 | 21% | −$55.2k | −$88.6k | −$28,426 | −0.123 |
| if in profit at 09:45, else hold | 40% | −$89,386 | −0.318 | 22% | −$32.0k | −$57.4k | −$9,021 | −0.039 |
| if in profit at 10:00, else hold | 37% | −$97,565 | −0.346 | 22% | −$35.4k | −$62.2k | −$16,098 | −0.070 |
| take +50% of debit, else hold | 62% | −$120,097 | −0.426 | 19% | −$48.0k | −$72.1k | −$28,935 | −0.125 |
| take +100%, else hold | 53% | −$115,200 | −0.409 | 26% | −$47.0k | −$68.2k | −$27,555 | −0.119 |
| take +200%, else hold | 41% | −$98,150 | −0.348 | 41% | −$39.9k | −$58.2k | −$16,460 | −0.071 |

"Early exits" is the share of sessions with at least one fly closed before settlement.

- **No overnight effect.** Closing everything at 09:45 loses 14% of the entry mid even at
  midpoint (−$23 per session). The flies are worth less at the open than at 15:46, which
  contradicts the premise that the move happens overnight.
- **Every early rule is worse than holding**, in both periods and at midpoint as well as at
  executable prices. The closer to hold a rule stays, the less it loses.
- **The individual wins are real but small.** Banking +50% on one fly (≈ +$50 after costs)
  rarely covers the other fly's full loss (≈ −$110), so session win rates stay at 19–26%.
  Hold keeps the rare tent settlements (up to +$1.9k) that are the only source of large wins.

Conclusion unchanged: no exit rule tested here makes this entry positive. Any profit-taking
rule here comes after a −$0.02 per $ midpoint hold, and the 0DTE closing spread is paid on
top of the entry spread.

## Addendum — holding both flies to expiry, data quality, and how Ernie works orders (2026-12-07)

Follow-up questions from the owner the same evening. Nothing here is a new registered result.

### "What about always letting both sides expire?"

This is the registered `tw|hold` arm in run-01. It is the least bad Time Warp policy tested, and
it still fails D2–D4.

| Both flies held to settlement | Conservative | Midpoint |
|---|---:|---:|
| Net, 1,381 sessions | −$67,279 | −$4,612 |
| Per session | −$48.72 | −$3.34 |
| Per $ of debit | −0.239 | −0.020 |
| Session win rate | 16% | 16% |
| Max drawdown | $70,862 | $21,081 |
| Net ex top 5 sessions | −$76,289 | −$13,787 |

Every calendar year 2020–2026 loses (−$5.7k to −$15.9k). VIX < 17 is worst (−0.344 per $ vs
−0.163 at VIX ≥ 17), and weekend holds are worse than single nights (−0.466 vs −0.172). A
same-budget single fly held to settlement loses less on matched dates (−0.134 vs −0.269 per $).
The spread is the loss: holding pays it once, about $36.5 per session, against a midpoint
result of about −$3 per session.

### "Is the data the problem?"

The hold arm depends on just two inputs, the 15:46 1DTE NBBO and the official Cboe SPX close.
Script: `tools/research_studies/time_warp_data_quality.py`. Output: `data-quality-01.json`
(2,458 filled Time Warp flies).

- **Entry mid is fair:** settlement payout per $ of entry mid is 1.03 (90% session bootstrap
  0.92–1.14). By year it ranges 0.92–1.17. Calls are 1.06, puts 1.00. Per $ of natural it is
  0.85.
- **The 15:46 snapshot is clean.** The fly mid moves a median $0.05 per minute. The mean of
  15:44/45/47/48 minus 15:46 is +$0.003, so we didn't catch a biased minute. 0.04% of flies have
  a zero-bid leg, and 27% have a leg with displayed size < 10, which is still enough for a 1-lot.
- **Settlement:** the official Cboe close (what PM-settled SPXW settles on) minus the expiry
  day's last-minute parity forward has a median of −0.17 points (n = 793 with a valid forward).
  The scatter (|gap| p95 6.4 points) is consistent with the final-minute move and quote width.
  The independent re-derivation above matched 88 of 90 fields.
- **The real cost:** the median entry mid is $0.95 and the median natural − mid is $0.20, so
  about 20% of the price. After $4.88 per fly in fees, breakeven needs fills about $0.02
  *below* mid on every fly.

Conclusion: the data isn't the cause. The flies are priced fairly, and the spread plus fees is
the loss.

### How Ernie works his orders (2026-12-07 stream, about 42:30–50:50)

He enters on Fidelity's web tool, one fly per order, with the put side first.

| Order | Quoted on stream | His limit | Result |
|---|---|---|---|
| Put fly ×2, 30w 7075/7105/7135, Tue expiry | "they want $1.70", "check that price… $1.50" | $1.55 | filled ≈ 30 s |
| Call fly ×1, 20w 7295/7315/7335, Tue expiry | "they want $1.05" | $1.15 ("I know I can get filled on that very easily") | filled ≈ 30 s |
| Put fly ×2, 50w, Fri expiry | "market wants $2.55… or $2.30 right now" | $2.20 no fill, then $2.30 (ceiling "not more than $2.50") | filled ≈ 50 s |

- **His practice on this stream:** he starts near mid, gives up on below-mid tries within
  seconds, pays mid + $0.05–0.10 (roughly 25–50% of the half-spread) and keeps a mental ceiling
  near the ask. This conflicts with the older PLAN note ("hanging limit orders below mid").
- **The call-fly line is unclear:** the $0.10 over the quoted price may be a misreading by
  him or by Whisper. Only the vendor NBBO at about 15:44–15:46 on 2026-12-07 can settle it.
  The archive ends 2026-09-25 and the Theta Terminal wasn't running. Schwab wasn't used, to
  avoid any load on the live and paper bots.
- **Effect on the replay (arithmetic, not a run):** the hold arm at mid + $0.05 per fly is about
  −$4.6k − $12.3k ≈ −$17k, roughly −0.07 per $. The registered natural is pessimistic for him,
  but no plausible fill level makes the trade positive. On 0DTE flies, the 2026-10-28
  limit-entry study found below-mid limits fill mostly on the days that go badly.

**Closed December 22, 2026 — owner decision.** Time Warp is removed from the active research
backlog. The three-fill comparison is deferred as an optional execution diagnostic because the
local archive lacks December 7 quotes and the Theta Terminal is offline. If revisited, obtain
SPXW quotes for December 7, 15:40–15:50 ET, for the two December 8 expiry flies and the
December 11 expiry put fly (exact strikes still needed). Compare the reported fills with the
synthetic spread bid, ask and mid. The comparison remains unverified and does not change the
registered rejection. Reopening the strategy would require representative execution evidence
and a fresh evaluation design.
