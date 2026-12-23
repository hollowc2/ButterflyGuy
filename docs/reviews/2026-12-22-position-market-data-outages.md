# Held-position market-data investigation — December 22, 2026

## Finding and proposed decision

XSP paper trade 470 lost usable three-leg valuation five times when the 718 put's quote event aged past the gateway's 300-second limit. The immediate cause is established: the gateway retained the old event time, ButterflyGuy excluded the stale contract, and the position manager refused to evaluate the incomplete butterfly. Both Schwab REST paths returned the same old event and the same $0.00 bid / $0.01 offer. The behavior strongly favors an illiquid, deep out-of-the-money option with infrequent quote updates, or Schwab's presentation of such a quote. The evidence cannot discriminate a genuinely quiet exchange book from a per-contract Schwab feed/cache defect. A market-wide delivery failure is inconsistent with the fresh companion legs during these episodes.

Keep the event-time freshness policy for authoritative quotes. Develop a bounded, explicitly degraded held-position valuation path for validated low-value long wings, with a separate path for recovering genuinely fresh quotes and maintaining independent exit intent and broker reconciliation. Evaluate this in shadow and then XSP paper before considering any live use. The existing experimental recovery path requires corrections before activation. No service, config, strategy, order or database changes were made during this investigation.

## December 22 evidence

Trade 470 was a one-lot XSP 718/723/728 put butterfly, entered at 07:00:17 Pacific (15:00:17 UTC) for 0.52 points. Its recorded accepted peak was 0.82. At 13:00 Pacific it cash-settled for zero using the recorded final regular-session one-minute close of 731.59, for a recorded loss of 0.52 points ($52). There was no intraday exit signal recorded.

The following intervals are measured from the first degraded poll to the recovered poll in the container's structured logs. All times are Pacific Standard Time, December 22.

| First failed poll | Usable valuation returned | Seconds | Failed polls | Last 718 quote event before failure |
|---|---|---:|---:|---|
| 10:49:17 | 10:52:50 | 213.6 | 95 | 10:44:16.168 |
| 11:07:42 | 11:12:57 | 315.2 | 142 | 11:02:41.320 |
| 11:20:19 | 11:20:54 | 34.3 | 15 | 11:15:18.818 |
| 11:27:42 | 11:33:44 | 361.8 | 162 | 11:22:41.456 |
| 11:38:44 | 11:40:52 | 128.0 | 57 | 11:33:43.214 |
| **Total** | | **1,052.9** | **471** | |

These five intervals account for 17m 32.9s, or 4.88% of the roughly six-hour holding period. There were another 22 short interruptions whose initiating error was `gateway upstream rate limited`, totaling 77.5 seconds with a maximum of 6.3 seconds. Across both causes, the 27 recovery records total 1,130.4 seconds (18m 50.4s, 5.24% of holding time) and 496 failed polls. Five sustained failures reached the three-poll alert threshold, producing six prolonged-outage reminders. This count describes monitoring interruptions. Incident-delivery deduplication can group flapping recovery into a single alert.

### Quote evidence

The 353 exact-leg shadow samples cover 15:00:18–20:59:20 UTC. Of 352 responses, 333 had both sources usable, 16 had both unusable, and three had usable targeted quotes when the chain was unusable. One targeted request failed. In all 16 stale-wing samples:

- The 718 quote was $0.00/$0.01 with `stale` as its quality flag on both sources. The chain and targeted quote event times matched exactly. The 723 and 728 quotes were usable and targeted quote ages were below 30 seconds.
- The stale 718 targeted quote age reached 605.6 seconds. For example, at 19:32:47 UTC both sources retained 19:22:41.456 UTC for 718 while the other two legs had events less than two seconds old on the targeted response. The price remained at the penny floor.
- A nearby example in the operational log at 19:12:43 UTC has a 602.3-second-old 718 event, a 40.0-second-old center event and a 4.5-second-old upper event. The chain was received only a few seconds earlier.

The independent minute collector retained 57 snapshots between 18:44 and 19:41 UTC with both other legs present. In 41 snapshots the 718 passed freshness, always with bid zero and ask 0.01. Those 41 observations contain 21 distinct quote event timestamps, bid size zero, ask size 2–202, and cumulative trade volume 159–162. In the other 16 snapshots the 718 was recorded in `chain_snapshot_meta.omitted`, also at 0/0.01. The associated index was 730.32–731.50 in those 16 snapshots, over 12 points above the 718 put strike. This independently corroborates a low-value wing that periodically receives new quote events even at unchanged prices. The retained bid/ask and size observations cannot establish what happened between captures.

This distinction matters because a REST receipt and a quote event measure different things. The OPRA specification allows quote timestamps to advance even when best bid/offer prices are identical, so constant prices alone cannot establish exchange inactivity. An independent exchange-data capture or a second source is needed to adjudicate the upstream cause. [OPRA recipient specification, Appendix D](https://cdn.opraplan.com/documents/OPRA_Pillar_Output_Specification.pdf#page=80).

## Source trace and the existing recovery mechanism

1. SchwabGateway's `upstream.py` uses `_quote_time` for both REST option quotes and chain contracts, applies `DEFAULT_OPTION_CONTRACT_STALE_AFTER_SECONDS = 300`, and re-evaluates freshness on cached chain reads. Quote-event age is distinct from last-trade age and response receipt age. These semantics are appropriate for labeling old executable-price evidence.
2. [ButterflyGuy providers](../../src/butterfly_guy/data/providers.py) omit stale or missing-timestamp contracts while retaining their diagnostic metadata. [PositionManager](../../src/butterfly_guy/position/position_manager.py) raises `PositionQuotesUnavailableError` if any held strike is absent, preserving the last complete value internally.
3. [PositionService](../../src/butterfly_guy/services/position_service.py) catches the failure, alerts on the third failed poll, sleeps and continues before the profit state machine, position recording and peak updates. Recovery alerts use a 120-second healthy hold. Prolonged alerts occur at 60 seconds, 300 seconds and subsequent 300-second intervals. The default sleep is two seconds plus processing time.
4. [PositionDataSettings](../../src/butterfly_guy/core/config.py) defaults `recover_held_quotes` to false and restricts activation to XSP paper. The mounted production XSP config was inspected directly and enables `shadow_held_quotes` only. Logs explicitly reported targeted recovery disabled. The experimental [XSP protection configuration](../../configs/research/config_xsp_protection.yaml) combines recovery with a different profit policy and should be treated as a separate strategy experiment. The last recorded activation evidence was December 15. The reason and timing of the later config selection were not independently established.

[HeldQuoteRecovery](../../src/butterfly_guy/services/position_quote_recovery.py) requests all three exact symbols at most once every 30 seconds, with a three-second timeout. Its normal acceptance requires a complete response and clean quote events and receipts at most 30 seconds old. Commit `6a33d17` added a floor exception following XSP trade 344 on October 12: 0/0.01, at most one hour event age, at most 30 seconds receipt age, and no quality flag other than stale. Accepted floor quotes can be reused for 120 seconds.

Applying the currently implemented acceptance conditions retrospectively to the 16 recorded stale-wing targeted samples (using their audit receipt times) accepts all 16. Thus the floor exception would likely restore valuation for many of these polls. Strict fresh-only recovery would restore none of those 16. There is no continuously recorded targeted stream to determine exactly how many seconds a 30-second attempt schedule and cache would recover. A chain request that raises before extraction also bypasses the current recovery call, so the 22 upstream rate-limit interruptions would require different handling.

The current helper has significant safety gaps:

- The exception's condition can apply to the short center as well as either long wing, as already identified in December 15 review item A4. A stale center enters the value with a coefficient of −2.
- A floor quote can enter the per-strike cache while other legs fail validation. The cache is based on the observation's monotonic storage time and does not recheck original event expiry, newer contradictory evidence, a fresh intermediate non-floor quote or the underlying approaching the strike. `floor_fill` runs before another targeted read and can avoid revalidation for up to 120 seconds.
- Targeted recovery converts all three marks to midpoints while ordinary chain valuation uses the supplied mark. A 0/0.01 midpoint has a relative spread of 200%, so it can trip the existing 100% max-leg-spread gate even when the aggregate spread is informative. Source changes can contaminate peak and drawdown comparisons. The same unmodified floor receipt can repeatedly appear current to position logic if provenance is lost.

These are reasons to repair and verify the recovery contract before enabling it, independently of any profit-policy changes.

## Effect on exits and safety

The deployed XSP policy is `peakvaluetrailer`, with a minimum peak of 1.25 times entry, regime-dependent drawdowns and three confirmation polls. Absolute-loss stop is disabled and the end-of-day exit window is zero. A separate fixed profit-target exit is absent from this policy. All five stale-wing outages occurred in the afternoon regime.

For trade 470 the accepted peak of 0.82 exceeded the 0.65 required peak. An 85% drawdown would trigger at a mark of 0.123 or less, but the trailing exit requires a mark of at least 0.25, a positive natural bid and the other spread-quality checks. At this peak those two mark conditions cannot simultaneously hold. This policy constraint exists even with complete observations.

Using the observed penny floor conditionally, the 16 same-response targeted samples imply midpoint marks of 0–0.04, natural bids of 0–0.01 and natural asks of 0.02–0.07. The 16 minute snapshots with the omitted wing reintroduced at its delivered mark imply values of 0–0.05 and a maximum natural bid of 0.01. All are below the configured trailing quality floor. These are conditional reconstructed observations and do not establish actual executable prices during the gaps. There is no evidence that the stale-wing interruptions caused a missed configured exit on this trade. The recorded zero settlement cannot be attributed to the interruptions.

In general, the early `continue` suspends peak acceptance, profit-state transitions, drawdown confirmation, any enabled absolute stop and even clock-based exit intent because `evaluate()` is skipped. A brief profit opportunity, protective threshold or deadline can pass during a genuine outage. Existing confirmation state can also span a gap, which warrants explicit reset rules. Live monitoring performs periodic manual-close reconciliation before valuation, and an order already working at the broker may still fill. An interrupted exit episode, however, can be delayed by the monitor's dependency on valuation. [OrderManager](../../src/butterfly_guy/execution/order_manager.py) independently fetches spread evidence and has a bounded wait for a fresh live exit quote. That protection remains important. Cash settlement logic runs after the monitoring loop, so expiry accounting can still complete without an intraday valuation. The defined-risk structure limits contractual loss to debit plus costs for a correctly filled fly, while outages can still cost the entire debit or unrealized gains.

## Historical frequency and cross-product impact

All retained production position audit events were examined through December 22. The primary paper database recovery records start September 9; richer XSP/NDX shadow records start October 8. Counts include temporary chain problems and stale/missing legs, with every recovery record counted, including one-poll failures. They exclude unrecorded outages and may omit intervals ending at process shutdown or expiry without recovery.

| Product / database | Trades since Sep 9 | Recovery records (affected trades) | Unavailable records (affected trades) | Duration recorded | Approx. union of measured intervals | Longest measured interval |
|---|---:|---:|---:|---:|---:|---:|
| XSP paper | 66 | 300 (41) | 110 (12) | 179 | 2h 1m 39.9s | 43m 4.3s |
| NDX paper | 58 | 117 (34) | 26 (13) | 75 | 55m 59.5s | 20m 43.6s |
| SPX paper | 71 | 33 (16) | 3 (2) | 1 | 3.0s measured | 3.0s measured |
| SPX live pilot (Nov 16–Dec 22) | 14 | 1 (1) | 0 | 1 | 3.3s | 3.3s |

For XSP and NDX measured duration coverage starts October 8. NDX's reported duration sum is 3,510.8 seconds, but overlapping recovery intervals reduce its approximate union to 3,359.5 seconds. The union uses recovery time minus reported monotonic duration as an approximate start and merges overlaps per trade. Older events lack duration; in particular SPX paper trade 293 on September 17 had a 400 Bad Request from Schwab's chain route and 612 failed polls, with 107m 22.6s between its unavailable and recovered records. The SPX paper duration total is therefore severely incomplete. SPX trade 375 had two October 27 failures from incomplete call/put chain maps. Neither is a documented penny-floor wing case.

Specific related cases:

- XSP trade 341 on October 9 had three intervals of 304.2, 88.5 and 157.9 seconds and 18 failed targeted attempts for an unchanged 788 call at 0/0.01. Trade 344 on October 12 had six recovered intervals exceeding a minute, including a 43m 4.3s interval, and prompted the floor exception. The existing [diagnostics record](../position-market-data-diagnostics.md) documents the October incidents.
- NDX trade 353 on October 15 lost valuation for 1,243.6 seconds on a 29430 put at 0/0.10. Trade 362 on October 20 recorded a 1,074-second recovery duration on a 29090 put at 0/0.10. Trade 418 on November 17 had 197.1 seconds on a 27340 call at 0/0.20. Trade 431 on November 25 had stale 25150 and 25350 puts at 0/0.15. Some other NDX stale quotes carried substantial nonzero bids (including 117.40/130.10), demonstrating why a general stale-price exception would be unsafe.
- In the separate active SPX live database, trade 100010 on December 18 had one failed poll lasting 3.3 seconds, subsequently closed manually. No unavailable or prolonged-outage audit event was present across the 14 recorded live trades. December 22 live trade 100012 closed at 07:17:15 Pacific through its drawdown exit, and the retained container logs showed no position market-data degradation that day. SPX lacks the same enabled targeted-shadow telemetry in the inspected configs. These findings describe the retained active live audit history, with limited ability to classify individual stale contracts.

### Historical recovery coverage

| Shadow sample metric (Oct 8–Dec 22) | XSP | NDX |
|---|---:|---:|
| All samples | 11,561 | 12,221 |
| Responses received | 11,552 | 12,201 |
| Chain unusable with comparable usability fields | 435 | 49 |
| Entire targeted response usable among those | 11 (2.5%) | 2 (4.1%) |
| Matched stale-chain leg observations | 437 | 57 |
| Stale on both with identical event time | 416 (95.2%) | 53 (93.0%) |
| Targeted leg usable | 2 | 4 |
| Stale-chain leg at 0/0.01 | 436 | 0 |

The shadow route adds little strict fresh-quote coverage in the observed stale cases, consistent with both REST endpoints sharing upstream quote state. Separately, the active recovery audit contains 358 attempts: 175 labeled recovered, 182 unusable and one request failure. The 171 October 9/12 attempts preceded the successful floor-exception evidence; from October 15 through December 15, 175 of 187 attempts were labeled recovered (93.6%). That later regime includes the floor exception and cannot be interpreted as 175 fresh exchange-event recoveries. Counts represent attempts rather than unique outages or independently verified fills.

## Recommended design

1. **Keep two independent ages.** Preserve per-symbol quote-event time, receipt time, provider/source, bid/ask and flags. Keep the 300-second gateway stale label and strict requirements for entry, center legs, ordinary valuable wings and executable pricing. At the portfolio level distinguish complete authoritative quotes, a constrained degraded estimate, and unavailable or invalid data. Never refresh event time based on HTTP success, last trade, another contract or a stream heartbeat.
2. **Recover fresh held quotes first.** Use the exact recorded OCC identities, expiry, direction, strike and multiplier; require a coherent three-leg sample and reject missing, duplicated, crossed, future-dated or otherwise invalid quotes. Allow bounded recovery for chain transport failures too, subject to shared request budgeting and backoff under 429. Prioritize held-position and broker-status reads over discretionary collection. Avoid retry amplification when both endpoints share the same data or rate limit.
3. **Repair the floor-wing candidate before paper use.** Initially restrict the exception to a single long outer XSP leg at exactly 0/0.01, confirmed far OTM using fresh index evidence, matching recent observations/targeted results, and two independently fresh companion legs. Require stale-only flags, a valid event, valid quote shape, short receipt and cache limits. Choose and pre-register the distance, event-age and receipt limits using recorded development evidence; the existing one-hour event limit is too broad to assume safe merely because it exists. Do not promote partial responses into cache. Invalidate on a contradiction, meaningful underlying movement, approach to the strike, changed price/size/status, source or session discontinuity, any missing/invalid identity, or original event-age expiry. Revalidate on a bounded schedule even when a cached value exists.
4. **Use explicit uncertainty for degraded valuations.** If the floor assumption is justified, show conditional low/high values using a 0–0.01 long-wing contribution and the fresh companion leg prices. At one contract, the conditional interval width from that wing is one dollar, but an unobserved repricing could exceed it. Treat the interval as an estimate with provenance, never guaranteed executable credit. Use one consistent mark convention across sources for signal comparisons. Keep peak confirmation, drawdown and spread quality conservative when estimates straddle decision thresholds. In shadow and paper quantify the effect of floor-relative spread quality on the complete fly; any change to quality thresholds or profit policy needs a separate strategy review. Never let a low-value model estimate authorize a live order.
5. **Add independent quote evidence.** Within the existing gateway-owned stream session, shadow subscribe to the exact held options using level-one options bid, ask, sizes, quote time and status fields. Handle per-symbol partial updates, sequence gaps, reconnects and initialization without advancing timestamps of untouched legs. Compare to chain and targeted REST and, where possible, independent consolidated options quote evidence. The Schwab client documents this subscription capability; streaming coverage needs to be measured. Respect existing gateway stream ownership. [schwab-py streaming documentation](https://schwab-py.readthedocs.io/en/latest/streaming.html).
6. **Separate exit intent from order pricing.** Continue wall-clock deadlines, persisted pending-exit state and broker-order reconciliation during data outages. Record when a protective exit may have been missed; alert and escalate sustained unavailable valuations for operator action, especially near an enabled deadline. On fresh recovery re-evaluate immediately and require new confirmation samples after gaps. A live order requires fresh validated executable pricing, the existing bounded limit ladder, and broker/account/position guards. If an independently verified broker complex-order quote is available, evaluate it as a distinct execution source. Otherwise keep the existing supervised/manual escalation and cash-settlement procedure. Avoid arbitrary-price liquidation or individual-leg unwinds based on stale marks.

## Testing and approval plan

1. Freeze today's 353 shadow observations, 66 relevant operational log lines, stored minute snapshots/omissions and monitoring observations as a development fixture. Reproduce the five stale-wing intervals, 22 rate-limit intervals and final trade state. Include October 9/12 XSP, October 15/20 NDX, November 25 NDX and September 17 SPX as regression cases. Preserve distinct event, receipt and decision times. Historical missing polls stay missing.
2. Extend `tests/test_position_quote_recovery.py`, `tests/test_position_data_diagnostics.py`, `tests/test_market_data_providers.py`, `tests/test_position_monitoring.py` and `tests/test_state_machine.py`. Cover 299/300/301-second boundaries, expiry cap and cache aging, receipt age, zero bid, midpoint/mark difference, missing/future event, invalid and crossed prices, wrong symbol/expiry/type, center rejection, partial response and cache invalidation, spot crossing toward the strike, stream gaps/reconnect, rate limit/backoff, stale/valid legs with different arrival times and bounded cancellation. Confirm unavailable inputs cannot advance peaks, authorize orders or count as new confirmations. Existing floor-recovery tests cover some validity and cache-time cases but omit these key contradictions.
3. Replay the retained observations through baseline, strict-fresh recovery and the repaired candidate with the same entry/exit policy. Report recovered usable-poll coverage, union outage duration, stale false-acceptance against fresher/independent observations, mark and spread changes, peak/signal discrepancies, request counts, rate limits and simulated execution availability. Test the strategy clock and pending exit during gaps, including expiry and restart, with broker mocks for working/fill/cancel/operator states; verify no duplicate or unpriced order. Trade 470 is a mechanistic regression rather than an economic optimization target.
4. Shadow the revised candidate for at least three complete paper sessions and extend until both calm penny-wing and meaningful price-change cases are captured. Require zero accepted malformed/short-center/contradicted quotes, zero timestamp renewal from receipt, zero unauthorized orders, bounded request load, and a material reduction in the measured floor-wing unavailable duration relative to the unchanged baseline. Proposed quantitative target for the paper trial is at least an 80% reduction in floor-only suspension time, with event-level comparison against independent evidence before permitting degraded observations to affect decisions. If eligible observations are insufficient, extend the evidence window.
5. Seek approval to enable XSP paper recovery alone, keeping the strategy policy separate. Review the shadow and subsequent paper results and rollback procedure before any adoption for NDX or SPX. Live authorization would require a separate review of independently validated quote quality and executable exit behavior, including the SPX pilot's existing protection and reconciliation tests. No rollout was authorized by this investigation.

## Evidence provenance and reproduction

Read-only queries and container logs collected on Helios between 23:49 and 23:54 UTC December 22. Host checkout `fb9f392c`; XSP container image `sha256:a42251af502f1fcea6bce6cd4321ed7eb4b08e95eb3311c9b3db3d363845b8b6`. Local code reviewed at ButterflyGuy `fab678d` (existing working-tree changes present) and SchwabGateway `95d0d2f`. The gateway freshness policy was corroborated by deployed event ages; the inspected gateway source was the local checkout. No raw exchange feed or independent intraday options quote stream was retained for adjudicating the upstream event cause.

Preserved temporary extracts (local analysis copies):

| Path | Rows | SHA-256 |
|---|---:|---|
| `/tmp/xsp470-outages.log` | 66 | `241707bc0f037384f228cb74e867da22f98ce3fded028bf74c353899f48733dc` |
| `/tmp/xsp470-shadow.jsonl` | 353 | `be8fec110ad2857206f697747947f6daac9274dbc56bf8a7d4cbddd8bd26f769` |

Durable source is `butterfly_timescaledb`, databases `butterfly_guy` and `butterfly_guy_spx_live`. The following read-only SQL reproduces the core counts and evidence (run against each applicable DB):

```sql
BEGIN READ ONLY;
SELECT underlying, event_type, count(*), min(ts), max(ts),
       count(DISTINCT data->>'trade_id') AS affected_trades,
       count(data->>'outage_seconds') AS duration_recorded,
       sum((data->>'outage_seconds')::numeric) AS seconds,
       max((data->>'outage_seconds')::numeric) AS max_seconds
FROM decision_log
WHERE ts < '2026-12-23 00:00+00'
  AND event_type LIKE 'position_market_data%'
GROUP BY 1, 2 ORDER BY 1, 2;

SELECT ts, event_type, data FROM decision_log
WHERE underlying = 'XSP' AND data->>'trade_id' = '470'
  AND (event_type LIKE 'position_market_data%'
       OR event_type = 'position_held_quote_shadow')
ORDER BY ts;

SELECT underlying, count(*) AS samples,
       count(*) FILTER (WHERE data->>'chain_all_usable' = 'false') AS chain_unusable,
       count(*) FILTER (WHERE data->>'chain_all_usable' = 'false'
                        AND data->>'targeted_all_usable' = 'true') AS targeted_recovers
FROM decision_log
WHERE event_type = 'position_held_quote_shadow'
  AND ts < '2026-12-23 00:00+00'
GROUP BY 1;

SELECT d.underlying, count(*) AS stale_leg_samples,
       count(*) FILTER (WHERE t->>'reason' = 'stale_quote'
                        AND c->>'event_timestamp' = t->>'event_timestamp') AS same_stale_event,
       count(*) FILTER (WHERE t->>'reason' = 'usable') AS targeted_usable,
       count(*) FILTER (WHERE (c->>'bid')::numeric = 0
                        AND (c->>'ask')::numeric = 0.01) AS penny_floor
FROM decision_log d
CROSS JOIN LATERAL jsonb_array_elements(data->'chain_legs') c
JOIN LATERAL jsonb_array_elements(data->'targeted_legs') t ON c->>'symbol' = t->>'symbol'
WHERE event_type = 'position_held_quote_shadow'
  AND ts < '2026-12-23 00:00+00' AND c->>'reason' = 'stale_quote'
GROUP BY 1;

SELECT snapshot_time, o AS omitted_contract
FROM chain_snapshot_meta
CROSS JOIN LATERAL jsonb_array_elements(omitted) o
WHERE underlying = 'XSP' AND expiration = '2026-12-22'
  AND snapshot_time BETWEEN '2026-12-22 18:44+00' AND '2026-12-22 19:41+00'
  AND (o->>'strike')::numeric = 718 AND o->>'option_type' = 'PUT'
ORDER BY snapshot_time;
COMMIT;
```

The historical log extraction uses `docker logs --since 2026-12-22T14:00:00Z butterfly_xsp_app` filtered to `position_market_data_(degraded|unavailable|outage_prolonged|recovered)` and `cash_settle_complete`. The trade and monitoring results come from `butterfly_trades.id=470` and `monitoring_leg_quotes.trade_id=470` (27,336 recorded leg rows); the minute evidence comes from `option_chain_snapshots` and `chain_snapshot_meta`, with XSP, expiry 2026-12-22, PUT and strikes 718/723/728. All trade-price figures are option points unless stated in dollars.
