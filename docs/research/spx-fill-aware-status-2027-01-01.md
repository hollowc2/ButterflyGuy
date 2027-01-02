# SPX fill-aware v1 — status, January 1, 2027

**Verdict: pending (5 of 15 scoreable automated sessions + 2 operator manual-close
sessions accounted for; 10 automated sessions remaining).** The registered protocol
(`prereg/spx-fill-aware-v1`, tag `97da4bc656f4b8848ca8cea34d045c227e6fe65d`), both
execution scenarios, all pass thresholds, and the 15-automated-session decision gate
are unchanged.

## Cohort summary (7 eligible sessions through 2026-12-31)

| Auto # | Date | Disposition | Live | T `touch_only` | M `mid_cross_deterministic` | Entry Parity |
|---:|---|---|---|---|---|---|
| 1 | 2026-12-21 | Automated | `100011` CALL 40W `7360/7400/7440`, net −$19.40 | DIFF 40W `7355/7395/7435`, net +$75.24 | DIFF 40W `7355/7395/7435`, net +$75.24 | MATCH (3/3) |
| 2 | 2026-12-22 | Automated | `100012` PUT 40W `7200/7240/7280`, net −$139.40 | DIFF 30W `7215/7245/7275`, net −$159.76 | DIFF 20W `7245/7265/7285`, net −$79.76 | MATCH (1/1) |
| 3 | 2026-12-23 | Automated | `100013` PUT 30W `7260/7290/7320`, net −$199.40 | SAME, net −$204.76 | SAME, net −$199.76 | MATCH (1/1) |
| 4 | 2026-12-28 | Automated | `100014` PUT 30W `7315/7345/7375`, net −$159.40 | DIFF 25W `7320/7345/7370`, net −$144.76 | DIFF 25W `7320/7345/7370`, net −$124.76 | MATCH (1/1) |
| — | 2026-12-29 | Manual close *(a/b only)* | `100015` PUT 20W `7360/7380/7400`, manual +$1,060.42 | DIFF 30W `7340/7370/7400`, net +$160.24 | DIFF 30W `7340/7370/7400`, net +$160.24 | MATCH (1/1) |
| 5 | 2026-12-30 | Automated | `100016` CALL 25W `7410/7435/7460`, `cash_settled` −$219.61 *(prov.)* | SAME, `dd_morn` net −$134.76 | SAME, `dd_morn` net −$139.76 | MATCH (1/1) |
| — | 2026-12-31 | Manual close *(a/b only)* | `100017` PUT 40W `7190/7230/7270`, manual +$1,665.24 | SAME, **unresolved (`unknown`)** at `12:59:57` | SAME, `dd_aft` net +$30.24 | MATCH (1/1) |

- `2026-12-24` had a finalized 5-second recorder archive but no live-pilot activation;
  it remains outside the cohort.
- `2026-12-28` through `2026-12-31` were run via `deploy/spx-prospective/run_fill_aware.py`
  from the verified immutable `prereg/spx-fill-aware-v1` tag bundle, with
  `provenance.json` sidecars and read-only `retrieval-manifest.json` SHA-256 records.
- `2026-12-30` live fees are `$4.61` (`fee_status="provisional"`, 3 opening leg
  transactions, `actual_fees_usd=null`, no closing leg on OTM expiration) with a
  provisional final 1-minute settlement close; criterion (d) below is therefore
  provisional until refreshed from confirmed settlement evidence.
- Unresolved outcomes: 1 under `touch_only` (`2026-12-31`, manual-close session,
  last-tick exit signal with `official_close: null` in the recorder manifest); 0 across
  the 5 automated sessions.

## Interim preregistered metrics (diagnostic only; gate is at N = 15 automated)

| Criterion | Pass threshold (N = 15) | **T** (`touch_only`) | **M** (`mid_cross_deterministic`) |
|---|---|---|---|
| (a) Trade-action agreement *(all 7)*\* | ≥ 12/15\* | **7/7** (100%) | **7/7** (100%) |
| (b) Same-fly entry fill *(3/7 matched)* | fill ≥ 80%; mean ±$0.05; med \|err\| ≤ $0.10 | fill 3/3; mean **+$0.050**, med \|err\| **$0.150** | fill 3/3; mean **+$0.017**, med \|err\| **$0.000** |
| (c) Same-fly automated exit *(2/5 auto)* | reason ≥ 80%; med \|Δt\| ≤ 60 s | reason **1/2**, `\|Δt\|` = 131.5 s (n=1) | reason **1/2**, `\|Δt\|` = 131.5 s (n=1) |
| (d) Automated net P&L error *(5 auto, **provisional**)*\*\* | MAE ≤ $50; mean ±$25 | **MAE $43.97**, mean **+$33.68**, med \|err\| $20.36 *(prov.)* | **MAE $53.83**, mean **+$53.68**, med \|err\| $59.64 *(prov.)* |

*\*Protocol note on criterion (a) denominator:* Before the N = 15 gate, the owner should
explicitly confirm how criterion (a)'s `≥ 12/15` threshold denominator applies when
operator manual-close sessions contribute to (a) and (b) but not to (c) and (d).  
*\*\*Provisional status of criterion (d):* Cumulative criterion (d) is **provisional**
because `2026-12-30` currently carries `fee_status="provisional"` (`$4.61` opening fees,
`actual_fees_usd=null`) and a provisional final 1-minute settlement close; it must be
refreshed from confirmed settlement evidence before the N = 15 verdict.

For comparison, concurrent live paper (`butterfly_spx_app`) vs live across the same 5
automated sessions had **MAE $40.12** and **mean +$27.64** *(likewise provisional on
`2026-12-30`)*.

## Root-cause findings from the 7-session parity audit

1. **Selection logic parity is 100%; timing evidence supports an entry-startup lag
   hypothesis for the 4 fly mismatches.**
   - `butterfly_guy.research.entry_parity` matched **7/7 sessions (9/9 entry steps)**
     on live's captured chains (`MATCH / MATCH`).
   - Live's `entry_loop` (`src/butterfly_guy/scripts/run_live.py`) uses an unaligned
     `await asyncio.sleep(15)` polling loop, causing first chain reads to land at
     `07:00:06.7–07:00:20.3 PT` (median **+11.77 s** lag relative to the 5-second
     recorder's `07:00:02.6–07:00:04.9 PT` first tick).
   - Evaluating the 5-second archive within ±3 s of live's `chain_fetched_at` selects
     live's **exact fly on 7/7 sessions (100%)**. Note, however, that some matching
     recorder ticks arrived *after* live's chain fetch, and live also performs balance
     and data fetches after wakeup—so the 7-session timing evidence supports the
     entry-lag hypothesis rather than isolating wakeup sleep as the sole delay source.
2. **Matched-fly exit and fill parity is tight and inclusively bracketed by `[T, M]` on
   the 4 matched automated drawdown exits.**
   - Replaying live's exact fly and entry fill through the 5-second archive matches peak
     mark within `$0.005–$0.045` and exit reason on **4/4** automated drawdown exits
     (Dec 21, 22, 23, 28), with median signal timing `|Δt| = 25.9 s` (`1.2 s`, `50.4 s`,
     `131.5 s`, `1.4 s`).
   - Live exit credits were **inclusively bracketed by `[T, M]`** on those **4 matched
     automated drawdown exits** (`T` mean `−$0.10/sh`; `M` mean `+$0.06/sh`), hitting
     exact endpoints on two sessions (**Dec 22 live `$2.25 == M`** and **Dec 23 live
     `$0.65 == T`**). On Dec 29 (manual close), matched-fly replay reproduced the
     absence of an intraday exit signal while remaining `unknown` without an
     `official_close`.
   - Arming semantics (`strict_gt_entry` vs frozen `live_ge_breakeven`) produced
     **identical results on all 7 sessions**.
3. **2026-12-30 exit divergence was a 2.5¢ single-tick arming miss.**
   - After live's `$2.15` entry, the 5-second archive crossed above `$2.15` on only one
     tick all day (`$2.175` at `07:00:33.0 PT`). Live logged zero `state_transition`
     events (`cash_settled` at `$0.00`), while Paper and both 5-second replays armed and
     exited `drawdown_morning` at `07:28:22 PT`.
4. **2026-12-31 `touch_only` `unknown` exposed a missing-`official_close` gap.**
   - Because recorder manifests finalize at `21:00 UTC` with `official_close: null`,
     any position still open at `16:00 ET` (such as a last-tick exit signal under
     `touch_only`, or a true `cash_settled` trade like matched-fly Dec 29) remains
     `unknown` unless `official_close` is supplied separately.

## Recommended path forward and next steps

1. **Keep `prereg/spx-fill-aware-v1` strictly frozen through N = 15 automated sessions
   (10 remaining).** Do not modify the frozen tag, thresholds, or profile mid-study.
   Continue scoring every `OBSERVE=0` session via `deploy/spx-prospective/run_fill_aware.py`
   and `entry_parity` after closeout, refresh `2026-12-30` from confirmed settlement
   evidence so criterion (d) is no longer provisional, and before the N = 15 gate have
   the owner explicitly confirm how criterion (a)'s `≥ 12/15` denominator applies when
   manual-close sessions contribute to (a) and (b) but not to (c) and (d).
2. **Execute the two pricing-report review gates that have already triggered** (from
   `2026-12-31-evidence/pricing-report.txt`):
   - **Exit mid-walk `REFIT` (triggered at 10 mid-walk exits on Dec 28):** refit exit
     fill-probability parameter `p` and re-run Step 1 from `docs/research/exit-ladder-pricing-plan.md`
     using the 10 completed live exits.
   - **Entry mid-walk `REVIEW` (14 walk entries, +$11.43 mean saving, 0 misses):**
     after 1 more live entry (the 15-entry checkpoint set on Dec 23), formally confirm
     mid-walk as the entry default.
3. **Fix the two highest-leverage live/replay parity gaps (for production + future v2,
   without touching frozen v1):**
   - **Align `entry_loop` wakeup to `10:00:00 ET` (`07:00:00 PT`)** instead of an
     unaligned 15-second sleep in `src/butterfly_guy/scripts/run_live.py` (with an
     optional fixed delay only if intentionally desired). Reducing the `4–18 s`
     wakeup jitter at the noisy `10:00 ET` open should tighten live, paper, and
     5-second replay selection convergence (though live still performs post-wakeup
     balance/data fetches). If the `entry_loop` wakeup change rolls out during v1,
     record the exact rollout date and report pre- and post-rollout timing and
     selection agreement separately.
   - **Supply `official_close` to post-close EOD settlement replay** (either a
     separate `official-closes.json` lookup or manifest-sidecar backfill after the
     official SPX close posts, without mutating finalized archive hashes) so held
     positions never end `unknown` when they reach `16:00 ET`.
4. **Investigate `regime_v3` `2026-12-31` evaluator failure and automate post-close
   fill-aware ingestion & closeout evidence sync.** In
   `reports/research/spx-regime-adaptation-prospective-v3/daily-ingestion.jsonl`, both
   `2027-01-01` ingestion runs failed with `TypeError: 'tuple' object is not an iterator`
   in `prospective.py:1166` (`run_exit`, inside the currently materialized frozen
   checkout `/home/corey/.local/state/butterflyguy/spx-regime-v3-frozen`). Refreshing
   the official close alone will not clear `regime_v3`; clearing `regime_v3` health
   requires investigating and re-materializing the updated frozen runner alongside
   `2026-12-31` official-close ingestion. Separately, consider adding a small read-only
   helper to pull live closeout evidence + run `run_fill_aware.py` + `entry_parity`
   automatically after each live session so sessions cannot be omitted.
5. **For research studies today (before v1 hits N = 15):** treat **`[T, M]`** as an
   inclusive execution band (`touch_only` conservative lower bound,
   `mid_cross_deterministic` optimistic upper bound) specifically supported by the
   **4 matched automated drawdown exit comparisons** so far (including endpoint matches
   on Dec 22 `$2.25 == M` and Dec 23 `$0.65 == T`), rather than generalizing it across
   unmatched flies, manual closes, or cash-settled expirations before N = 15 completes.
