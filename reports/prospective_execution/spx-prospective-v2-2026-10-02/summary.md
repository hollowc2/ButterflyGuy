# Prospective execution validation — spx-prospective-v2-2026-10-02

- Asset: SPX
- Cohort label: prospective
- Prospective start: 2026-10-02
- Generated: 2026-12-11T02:33:10.951762+00:00
- Primary result: **stressed_marketable** (corrected midpoint is a comparison baseline only)

## Sessions

- Sessions recorded: 39
- No signal: 1
- Incomplete data: 1
- Session completion coverage: 97.5%
- Deferred sessions: 2026-11-27
- Eligible trades: 38
- Cash-settled trades: 7

## Accounting models

| Model | Trades | Net P&L | Expectancy | PF | Win% | Median | Max DD | Avg MFE | MFE cap | Top-3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| stressed_marketable | 38 | $-3,556.40 | $-93.59 | 0.639 | 15.8% | $-207.70 | $6,535.80 | $476.05 | 34.7% | 79.1% |
| marketable | 38 | $-2,176.40 | $-57.27 | 0.747 | 18.4% | $-167.70 | $5,880.60 | $504.59 | 33.5% | 78.2% |
| corrected_midpoint | 38 | $1,236.60 | $32.54 | 1.230 | 23.7% | $-136.20 | $3,054.60 | $566.85 | 30.7% | 76.7% |

## Coverage

- stressed_marketable: eligible=38 priced=38 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- marketable: eligible=38 priced=38 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- corrected_midpoint: eligible=38 priced=38 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0

## stressed_marketable by half

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| first_half | 19 | $1,089.20 | $57.33 | 1.351 | 26.3% |
| second_half | 19 | $-4,645.60 | $-244.51 | 0.310 | 5.3% |

## stressed_marketable by settlement

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 7 | $5,454.80 | $779.26 | 8.790 | 71.4% |
| intraday_exit | 31 | $-9,011.20 | $-290.68 | 0.014 | 3.2% |

## stressed_marketable by direction

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| CALL | 20 | $-1,214.60 | $-60.73 | 0.695 | 15.0% |
| PUT | 18 | $-2,341.80 | $-130.10 | 0.601 | 16.7% |

## stressed_marketable by month

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 21 | $2,979.40 | $141.88 | 1.901 | 28.6% |
| 2026-11 | 17 | $-6,535.80 | $-384.46 | 0.000 | 0.0% |

## stressed_marketable by exit_reason

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 7 | $5,454.80 | $779.26 | 8.790 | 71.4% |
| drawdown_afternoon | 8 | $-1,696.60 | $-212.07 | 0.071 | 12.5% |
| drawdown_late_morning | 5 | $-3,676.00 | $-735.20 | 0.000 | 0.0% |
| drawdown_morning | 18 | $-3,638.60 | $-202.14 | 0.000 | 0.0% |

## Registered endpoint

- eligible_trades: 38/120 (not met)
- cash_settled_trades: 7/20 (not met)
- stressed_winners: 6/15 (not met)
- Endpoint reached: no

## Decision gates

- session_data_complete: fail
- stressed_net_pnl_positive: fail
- stressed_expectancy_positive: fail
- stressed_profit_factor_above_one: fail
- marketable_positive_in_both_halves: fail
- executable_entry_coverage: pass
- top3_within_limit: fail
- drawdown_within_limit: pass
- Entry coverage: 100.0%
- Edge classification: **no_executable_edge**

Conclusion is provisional until the registered endpoint is reached.
