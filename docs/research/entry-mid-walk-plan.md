# Live order pricing: mid-walk entries and standing mid-walk exits

Written and **approved by the owner 2026-12-05** ("that all sounds great ... lets plan for a
live day monday"). The rules below are fixed before any mid-walk entry exists. The first
session that uses them is Mon 2026-12-07.

## Why

Live entries pay the ask. The `ask` rule bids the fly's composite ask and adds
`price_ladder_step` per retry, capped at `max_cost_per_width`. Every live entry has filled
at its first limit:

| Trade | Date | Mark | Ask | Paid | Over mark |
|---|---|---|---|---|---|
| 100002 | 2026-12-02 | 2.85 | above the 3.00 cap | 3.00 | $15 |
| 100003 | 2026-12-03 | 3.62 | 3.80 | 3.80 | $18 |

Manual fills on 2026-10-19 showed that orders at the platform mid fill within 9 s
(`live-fill-calibration`). The exit side already has a mid walk (R3, `exit_pricing:
mid_walk`, `docs/research/exit-ladder-pricing-plan.md`). Its first live exit (100003,
drawdown_morning) filled at step 0 at 2.05 against a 1.85 bid, 2.8 s after the signal.

## The entry rule (`execution.entry_pricing: mid_walk`)

- **Lock the fly.** Step 0 selects the fly as before. Later steps price that same fly from
  each fresh chain and never re-pick. The width pick is a near-tie (snapshot-to-snapshot RR
  noise ≈ 0.6 against a median top-two gap of 0.39), so re-picking would reset the walk's
  anchor for no gain.
- **Limits.** Step `i` bids `mid + min(i, n−1)/(n−1) × (ask − mid)`, with
  `n = price_ladder_steps` (4). That is mid, a third and two-thirds of the way to the ask,
  then the ask, held at the ask after that. Each limit is rounded down to the complex-order
  increment (SPX $0.05). It is never above the ask, `max_cost_per_width`, or the live-test
  $4.00 debit.
- **Timing.** Each attempt waits `entry_walk_interval_seconds` (15). No new attempt starts
  once `entry_walk_timeout_seconds` (120) have passed since the walk began.
- **Unpriceable fly.** If a locked leg drops out of the chain or crosses, the walk stops
  (`entry_walk_fly_unpriceable`) and there is no trade that day.
- **Recording.** Each attempt records `entry_pricing`, `locked` and the composite fly
  `bid` (previously always null).
- **Code.** `core/entry_pricing.entry_limit` and `services/trade_service.py`. The image
  default stays `ask`.

**Paper is unchanged.** Paper SPX/NDX/XSP keep `entry_pricing: ask` and fill at the
observed ask (`ask_entry_v1`). Paper cannot know whether a mid bid would have filled, and
monitor-cadence Amendment 3 scores entries on that basis. Live fills are the measurement.

## The known risk

The 2026-10-28 limit-entry study found strong adverse selection: patient limits at or below
mid fill mostly on days the fly is falling. The walk bounds that risk in two ways. It lasts
at most two minutes, and it always ends at the ask, so a day is never skipped because a mid
bid did not fill. The remaining loss case is a fly whose ask rises past the width cap during
the walk. That is a trade the `ask` rule would have made.

## Measures and stop rules (entries)

They are computed by `tools/spx_live_pricing_report.py` after each session, over every
mid-walk entry in `butterfly_guy_spx_live`.

- **Saving per entry** = (the `ask` rule's first limit for the step-0 quote, i.e. the ask
  under the width cap) − the fill, in dollars. A fill that waits while the fly rises shows
  up as a negative saving.
- **Missed trade**: an `entry_exhausted` walk whose step-0 ask was under the cap. The `ask`
  rule would have bid it, and every live ask limit so far has filled at once.
- **Revert to `ENTRY_PRICING=ask`** on any missed trade, or if the mean saving is below $0
  after 5 walk entries.
- **Review after 10** walk entries. The owner decides whether the walk stays the live
  default. **Reviewed 2026-12-23:** 10 entries, mean saving +$9.50, zero missed trades;
  the owner chose to keep `mid_walk` as the live default. Re-check at 15 entries while
  retaining the revert rules above.

## Exits: mid walk is the standing live rule

This is Amendment 2 to `exit-ladder-pricing-plan.md`. That plan made R3 the default only
after 10 pilot exits. The owner moved it to now, after 1. Changes:

- Live sessions default to `EXIT_PRICING=mid_walk` (and `ENTRY_PRICING=mid_walk`).
  `deploy/spx-live/common.sh` adds both overlays and verification requires both. A
  session.env value of `EXIT_PRICING=bid_ladder` or `ENTRY_PRICING=ask` reverts that side,
  and verification then requires the variable unset. Rehearsals run the image defaults only.
- The pilot stop rules still apply. Revert to the bid ladder if an exit is still unfilled
  at +60 s, or if 2 of the first 5 exits fill later than the bid ladder would have under
  FM-touch. The report flags the first. The second needs the post-exit quote path and is
  checked by hand from the session evidence.
- After 10 mid-walk exits, refit p and re-run Step 1 as planned. Trade 100003 is exit 1.
  Exit steps now record their `rule`. Exits from 2026-12-02 on without one ran mid_walk.
- The image and config default stays `bid_ladder`. Paper exits fill at the signal mark and
  are unaffected.
