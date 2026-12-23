# SPX regime adaptation — follow-up study, December 22, 2026

**Decision: refine the mechanism; insufficient evidence for an adaptive strategy promotion.**

The private [complete report](../../reports/research/spx-regime-adaptation-next-20261222/report.html) and [reproducible study](../../reports/research/spx-regime-adaptation-next-20261222/plan.md) extend the December 21 work. The four market datasets and previous study artifacts were hash verified. The analysis uses 174 booked 2026 entries to isolate exit changes, 190 eligible Schwab uniform-replay sessions, 585 older development and 357 previously inspected older validation sessions, plus 128 overlapping 2026 vendor sessions. All evidence is retrospective. The four execution models use one lot, $1.22 per contract per executed side, spread crossing, $0.05 per-contract stress and a delayed-exit model. The study also includes a bounded positive-credit execution sensitivity and capped touch-only entry experiment.

## What changed in H2

| Booked-entry phase | Trades | Median maximum stressed exit credit / debit | Central half of tent visited | Settles at half width or more |
| --- | ---: | ---: | ---: | ---: |
| H1 | 55 | 1.61× | 36.4% | 8 |
| H2 | 59 | 2.28× | 22.0% | 3 |
| H3 | 60 | 2.06× | 38.3% | 7 |

H2 offered moderate intraday gains frequently. The deeper and more valuable visits that support large payouts were less frequent. Across the booked sample, TIGHT saved 59 opportunities by $122 on average and sacrificed 15 by $637. Older history shows 201 saves averaging $133 against 40 sacrifices averaging $799. At the earlier signal, the older sacrifices had 3.12× average peak versus 2.71× for saves, and their near-wing visitation rates overlapped. Their later move toward the center averaged 26.6 versus 10.5 points. A valuable late second move remains difficult to predict at the earlier exit decision.

The first H2 RMS10 alarm fired July 8, after 11 usable observations while booked H2 P&L was +$134. Prior RMS20 and landing-rate alarms fired July 20 and July 29. The new prior-ten-session median favorable-excursion warning (<0.5 implied sigma) also fired July 29, after $1,658 of H2 losses. It did not improve later-history forecast calibration. September 21's +2.803σ close cleared the original RMS10 warning the next morning; clipping large displacements at 1.5σ would have left the warning active. The original RMS10 remains a useful retrospective warning comparator with weak next-session predictive evidence.

## Exit results

Stressed incremental dollars versus paired E0, same booked entries for the 2026 phases and uniform entries for earlier windows.

| Policy | Booked H2 | Booked H3 | Booked all | Older development | Older validation |
| --- | ---: | ---: | ---: | ---: | ---: |
| TIGHT | +$2,516 | −$800 | −$2,382 | −$251 | −$4,940 |
| RMS10_TIGHT | +$1,596 | +$45 | +$1,641 | +$2,412 | −$8,422 |
| RMS10_LATE | +$1,080 | +$55 | +$1,135 | +$1,189 | −$5,417 |
| RMS10_AFTER | +$741 | +$185 | +$926 | +$2,177 | −$3,440 |
| FAV10_TIGHT | +$100 | +$175 | +$625 | +$1,718 | −$1,416 |
| PATH | +$600 | +$255 | +$230 | −$3,032 | −$2,760 |
| RMS10_PATH | +$435 | $0 | +$435 | −$571 | −$4,623 |

PATH releases a tight trailer permanently after the underlying reaches the near wing or the peak reaches 3× debit. It preserves October 30, 2026's $2,212 winner. It truncates October 30, 2025's $1,969 eventual winner at −$150, before the first near-wing visit. The older RMS10_TIGHT failure is −$6,009 overall. With a positive-credit execution window, its booked improvement falls to $1,006 and the older loss remains −$6,014. FAV10_TIGHT's older +$302 net increment becomes −$264 with delayed exits and −$788 after removing the three largest favorable paired differences.

Older E0 loses $43,427 stressed; holding every position saves $32,964, of which roughly $19,142 comes from reduced modeled execution drag and $13,822 from midpoint outcomes. Booked 2026 holding loses $4,867 relative to E0 stressed. This reflects fundamentally different opportunities and execution economics. The SVI measurement study failed the adequacy and forward quote-quality gates, so these replays retain canonical marks.

## Placement and executable debit

| Older arm | Mark-qualified | Capped touches | Mark-selected stressed net | Capped stressed net | Capped net / initial debit risk |
| --- | ---: | ---: | ---: | ---: | ---: |
| E0 | 695 | 429 | −$43,427 | −$33,016 | −23.5% |
| 20% closer | 425 | 235 | −$39,338 | −$23,799 | −31.4% |
| One width tier narrower | 835 | 245 | −$74,950 | −$19,158 | −30.3% |
| Closer and narrower | 800 | 183 | −$77,084 | −$16,688 | −37.6% |

The touch-only experiment locks the first mark-qualified fly for at most 120 seconds at an increment-valid cap, reserving stress and respecting the original per-width price limits and a common $500 all-in one-lot ceiling. It preserves unavailable entries and quote uncertainty. Apparent older benefits of narrower flies fall below matched random trade-count and risk-dollar reduction benchmarks.

Capped RMS20_CLOSER improves uniform recorded H2 by $2,018 with H1/H3 unchanged. Its all-period improvement is −$177 after the three largest favorable contributions are removed. Older capped improvement is $1,491 (versus $1,517 expected from matched random same-action switching), and development and later evaluation disagree. The observed improvement fails the robustness criteria. The tested combined closer/narrower switch also fails. No combined entry/exit policy was justified.

## Decision and next evidence

Retain the standard E0 reference. Reject the tested time-specific switches, path release and narrower variants for promotion. Preserve the original RMS10_TIGHT and capped RMS20_CLOSER as research comparators. The smallest prospective offline shadow experiment is 60 consecutive eligible sessions with complete five-second quote capture, continuing until at least 20 RMS10-active observations and ten baseline ≥$500 winners, with a 120-session stop if coverage is insufficient. Freeze the comparisons, retain all missed entries, and score positive-credit execution, delayed exits, paired net and baseline winner retention. An owner decision would be required for any activation.

The [private HTML report](../../reports/research/spx-regime-adaptation-next-20261222/report.html) includes full chronological and phase comparisons, conditional distributions, activation dates, representative paths and all 17 exit policies plus six placement policies under two entry models. Complete per-session feature, event, trade and paired policy journals, reproducibility commands, hashes, exclusions and verification logs live in the private study directory. Baseline parity reproduced 1,050 comparable prior trade outcomes under each of four prior fixed exit arms and four cost models. All placement touch limits and cash flows were independently reconciled. 95 focused tests passed. The current study's scripts did not modify runtime configuration, trading services, historical study evidence or the prospective cohort registry.
