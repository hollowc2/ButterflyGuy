# Prospective execution validation — spx-prospective-v2-2026-10-02

- Asset: SPX
- Cohort label: prospective
- Prospective start: 2026-10-02
- Generated: 2026-12-22T19:27:59.309101+00:00
- Primary result: **stressed_marketable** (corrected midpoint is a comparison baseline only)
- Registered early-close amendment effective 2026-11-27 (code 156e177113f25ba189ff60bf7b2f2c43c18435f3)

## Sessions

- Sessions recorded: 45
- No signal: 1
- Incomplete data: 1
- Session completion coverage: 97.8%
- Deferred sessions: 2026-12-07
- Eligible trades: 44
- Cash-settled trades: 9

## Accounting models

| Model | Trades | Net P&L | Expectancy | PF | Win% | Median | Max DD | Avg MFE | MFE cap | Top-3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| stressed_marketable | 44 | $39.60 | $0.90 | 1.004 | 18.2% | $-207.70 | $6,535.80 | $524.80 | 47.1% | 63.7% |
| marketable | 44 | $1,619.60 | $36.81 | 1.172 | 20.4% | $-167.70 | $5,880.60 | $553.08 | 45.4% | 63.1% |
| corrected_midpoint | 44 | $5,407.60 | $122.90 | 1.900 | 25.0% | $-136.20 | $3,054.60 | $615.86 | 42.1% | 61.6% |

## Coverage

- stressed_marketable: eligible=44 priced=44 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- marketable: eligible=44 priced=44 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- corrected_midpoint: eligible=44 priced=44 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0

## stressed_marketable by half

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| first_half | 22 | $2,944.20 | $133.83 | 1.881 | 27.3% |
| second_half | 22 | $-2,904.60 | $-132.03 | 0.612 | 9.1% |

## stressed_marketable by settlement

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 9 | $10,036.60 | $1,115.18 | 15.334 | 77.8% |
| intraday_exit | 35 | $-9,997.00 | $-285.63 | 0.013 | 2.9% |

## stressed_marketable by direction

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| CALL | 23 | $1,521.40 | $66.15 | 1.339 | 17.4% |
| PUT | 21 | $-1,481.80 | $-70.56 | 0.766 | 19.1% |

## stressed_marketable by month

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 21 | $2,979.40 | $141.88 | 1.901 | 28.6% |
| 2026-11 | 19 | $-3,554.60 | $-187.08 | 0.478 | 5.3% |
| 2026-12 | 4 | $614.80 | $153.70 | 1.859 | 25.0% |

## stressed_marketable by exit_reason

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 9 | $10,036.60 | $1,115.18 | 15.334 | 77.8% |
| drawdown_afternoon | 8 | $-1,696.60 | $-212.07 | 0.071 | 12.5% |
| drawdown_late_morning | 5 | $-3,676.00 | $-735.20 | 0.000 | 0.0% |
| drawdown_morning | 22 | $-4,624.40 | $-210.20 | 0.000 | 0.0% |

## Registered endpoint

- eligible_trades: 44/120 (not met)
- cash_settled_trades: 9/20 (not met)
- stressed_winners: 8/15 (not met)
- Endpoint reached: no

## Decision gates

- session_data_complete: fail
- stressed_net_pnl_positive: pass
- stressed_expectancy_positive: pass
- stressed_profit_factor_above_one: pass
- marketable_positive_in_both_halves: fail
- executable_entry_coverage: pass
- top3_within_limit: fail
- drawdown_within_limit: pass
- Entry coverage: 100.0%
- Edge classification: **no_executable_edge**

Conclusion is provisional until the registered endpoint is reached.
