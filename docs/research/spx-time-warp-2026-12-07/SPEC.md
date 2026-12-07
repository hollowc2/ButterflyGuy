# SPXW Time Warp replay — registered specification (2026-12-07)

Status: **frozen before any Time Warp return was computed.** The run code refuses to start
unless this file's SHA-256 matches `REGISTERED_SPEC_SHA256` in
`tools/research_studies/time_warp.py` and both are committed. One replay is registered. Any
change after it has run is a new, separately labelled run.

Research only. Nothing here touches the SPX, NDX or XSP bots, their configs, images, services,
timers, credentials or Helios.

## Question

The 2026-11-12 study ([spx-1dte-eod-2026-11-12.md](../spx-1dte-eod-2026-11-12.md)) rejected
single overnight call flies. This replay isolates two things on Ernie's two-fly Time Warp:

1. **What the second fly adds**: two OTM flies at 5% of max profit each, against a
   same-budget single OTM fly at 10% of max profit, on matched dates.
2. **What independent trailing adds**: Ernie's trail, against holding both flies to
   settlement, on the same two-fly entries.

## Sources and what they establish

Primary: the 0DTE channel livestream "How to Review a Year of 0DTE Fly Trades"
(<https://www.youtube.com/watch?v=JwHuKLhThK4>, aired 2026-12-07 15:02 ET, Season 4 Ep 063).
YouTube had no captions yet, so the audio was transcribed locally with Whisper `small.en`.
Timestamps are stream offsets, and the transcript's wording and numbers are approximate. The
transcript is not committed.

| Rule | Status | Evidence |
|---|---|---|
| Call fly above spot and put fly below, opened the session before expiry (Friday → Monday is 3DTE) | Verified | Description; stream 06:43–07:07 |
| Each fly's debit is 5% of **that fly's** max profit, where max profit = width − debit; "never total cost or the fly's width"; combined 10% | Verified | Description + glossary |
| Strikes are chosen by the ratio, not by the expected move | Verified | 30:05–30:26 "forget the expected move… it's all about the ratio" |
| Entry during the 15:00–16:00 ET show; today's fills ~15:44–15:47 ET | Verified | 40:01–46:46 (stream start 15:02 ET) |
| Management starts once open profit reaches ~75% of the risk taken ("on touch") | Verified, spoken | 23:42–23:48 |
| Trailing stop ~75% in the morning, ~50% from mid-morning, ~30% past noon; wide early, tightening | Verified, spoken | 23:50–24:16; description |
| Losers are not stopped | Prior transcripts | PLAN.md (`tTM9Uo7dydE`, `gJxOV24LsOE`) |
| If one side does not fill he abandons it | Prior transcripts | PLAN.md TW section |
| 20 wide in Zombieland | Prior transcripts | PLAN.md TW section |

Today's own trade deviated: VIX ≈ 23, 20-wide call fly filled at $1.15 (6.1% of max profit),
two 30-wide put flies at $1.55 (5.4%), and he sized the side he liked larger (42:33, 46:28).
He paid above the quoted mid on both. His claimed record (≈50% per-fly hit rate, 70–80% per
day, R totals) is self-reported and is not used as a benchmark.

### Interpretations (not verified)

- **"Touch"** means the fly's mid mark first reaches debit × 1.75 (+75% of the debit). The
  description's phrase "managed on touch" could also mean price touching the fly. That
  reading is not registered.
- **Trail basis** is peak open profit: exit when mark ≤ peak − g × (peak − debit). A
  value-based reading (mark ≤ (1 − g) × peak) would exit at a loss after arming, which
  contradicts "take the profit in hand". This matches the earlier T2 interpretation in PLAN.md.
- **Time windows**: morning before 10:30 ET (g = 0.75); mid-morning 10:30–12:00 (g = 0.50);
  from 12:00 (g = 0.30).
- **Width** is fixed at 20 for every regime. His VIX-zone widths and side-sizing are
  discretionary and not modelled.

## Frozen rules

**Sessions.** Every `spxw_1dte` catalog date with status `ok`: 2020-01-02 → 2026-09-25 entries.
The listed expiration must be the next Cboe SPX session. Entries on scheduled early-close
days are excluded: the event calendar, plus 2020-11-27, 2020-12-24 and 2021-11-26, which
predate it. Expiry-day early closes (13:00) are kept and settle at the official close.

**Decision and entry.** At the 15:45 ET snapshot, compute the zero-carry put/call-parity
forward (`one_dte_eod.proxy`, unchanged). Enter at the 15:46 snapshot, strictly later.

**Selection (per fly, at 15:45, by mid).** 20-wide +1/−2/+1 flies, body on a 5-point strike,
all three legs quoted and two-sided valid. Every strike must be OTM: call lower wing ≥
forward; put upper wing ≤ forward. Pick the fly whose mid ratio debit/(20 − debit) is
closest to target, and the farther-OTM fly on a tie. If the closest ratio is outside target
× [0.5, 1.5], that fly has no candidate.

- Time Warp: call side and put side, target 0.05 each.
- Same-budget single: call side and put side, target 0.10 (Ernie's ordinary single-fly rule).
  Combined budget is about the same: 2 × 20/21 = 1.90 against 20 × 0.1/1.1 = 1.82 at mid.

**Fill (conservative).** At 15:46, each selected fly is a limit order at the debit whose ratio
is target × 1.5 (Time Warp $1.395 and single $2.609). It fills only if the 15:46 natural
debit (wing asks − 2 × body bid) is > 0 and ≤ that limit, with ask size ≥ 1 on the wings and
bid size ≥ 2 on the body. It fills **at the natural**, never better. The limit cap is set
before returns: the audit showed natural ≈ 6.1–6.4% median for a 5%-mid fly.

**One side fills.** The filled fly is kept and run alone, and the other order is abandoned.
Neither side fills: no trade (`no_fill_any`).

**Exits (each fly independently).** Expiry-day 1-minute `spxw_0dte` quotes, 09:31 up to the
close. Mark = sum of signed leg mids, requiring every leg two-sided valid.

- **Trail (primary):** see the interpretations above. Signals run up to close − 2 minutes.
  Exit at the first valid closing natural credit (wing bids − 2 × body ask; ask size ≥ 2 on
  the body; a wing bid of 0 is sold for $0 without size) within 3 minutes after the signal
  and before the close. If no valid quote appears, the fly is **unresolved**. No fallback.
  A fly that never arms or never fires settles.
- **Hold (simple comparator):** both flies to the official SPX close (Cboe `SPX_History.csv`),
  value max(20 − |S − body|, 0).

**Costs.** Fees are $1.22 per contract per transaction, the all-in Schwab SPXW rate in
`configs/config.yaml`: $4.88 per fly to open and $4.88 to close if traded. Cash settlement
adds no fee. Stress is $0.05 per fly per traded transaction (sensitivity $0.20). The
midpoint sensitivity enters at the 15:46 mid, exits at the fill-minute mid (or settlement),
with fees and no stress. It uses the same fills and exit signals, so it changes only prices.

**Arms (one lot per fly).**

| Arm | Content |
|---|---|
| `tw` | Sum of the filled Time Warp flies (1 or 2) |
| `single_avg` | Mean of the call and put single flies; both must fill. A side-agnostic single fly with no direction skill |
| `single_trend` | The single on the side of sign(forward 15:45 − forward 09:35) (secondary) |
| `tw_call`, `tw_put` | Each Time Warp side alone (descriptive) |

## Metrics and comparisons

Per arm × exit × pricing: entered sessions, completion rate (all filled flies resolved),
net dollars, mean, **net P&L per dollar of initial debit** (Σ P&L / Σ debit), win rate,
profit factor, terminal-outcome max drawdown (session order), top 1/5/10 winners and net
excluding the top 5/10, chronological thirds, and trail-exit share.

Registered comparisons, all on matched dates with a session bootstrap (5,000 reps, seed
20261207, 90% interval):

1. `tw|trail` vs `tw|hold` (same entries).
2. `tw` vs `single_avg`, for trail and for hold. This is also repeated on the subset where
   both sides filled.
3. `tw` vs `single_trend` (secondary).

Descriptive subgroups for `tw` are year, prior-session VIX close < 17 vs ≥ 17,
overnight vs multi-day, pre-daily-expiry era (< 2022-05-16) vs daily, and fill pattern.
They are labelled as exploratory; none selects a policy.

## Decision rule (registered)

The setup **merits prospective paper observation** only if `tw|trail` at conservative
pricing meets all of:

- D1: completion ≥ 95% of entered sessions;
- D2: net > 0;
- D3: net excluding the top 5 sessions > 0;
- D4: net > 0 in at least 2 of 3 chronological thirds.

Otherwise it does not. Comparison 2 decides whether the **two-fly** form adds anything over a
single fly. Comparison 1 decides whether the trail adds anything over holding. Either can
only argue for a different form; neither rescues a failure. Positive midpoint-only results
do not count. The owner has said not to build new shadows. A pass is reported as a
recommendation, and nothing is scheduled.

## Data status and limits

- All dates are post hoc development evidence. 2024-07-01 → 2026-03-12 is the spent H-TS1
  holdout (readable since 2026-10-03). The November study already inspected 1DTE entries for
  2023-01 → 2024-06 and 2026-03 → 2026-09. 0DTE expiry days were used across many studies.
  No result here is an unseen test.
- Coverage audit (`reports/research/spx-time-warp-20261207/coverage/`): 1,476 catalog
  entries; 12 early-close entries excluded and 2 missing a decision forward; 1,462 audited, all
  with settlement and with no missing expiry-session minutes. Time Warp fills: both sides 1,077, call only
  214, put only 90, none 81. 2020 is weak (34 no-fill days, wide put markets); 2023 is
  near-complete.
- Before 2022-05 SPXW expired Mon/Wed/Fri, so 1DTE entries exist only on the day before an
  expiry. That era has a different weekday mix.
- 1-minute NBBO snapshots; quote age within the minute is unknown. Component prices are not
  complex-order fills. Ernie fills near or below mid with hanging limits, so the natural is
  deliberately pessimistic and the midpoint optimistic.
- No overnight or pre-market exits (SPX options quotes 09:30–16:15 only). His "woke up in
  profit and closed" mornings start at 09:31 here.
- One-lot dollars; no funded-account return. Drawdown is terminal-outcome only.
