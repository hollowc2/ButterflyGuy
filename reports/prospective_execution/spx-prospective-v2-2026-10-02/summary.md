# Prospective execution validation — spx-prospective-v2-2026-10-02

- Asset: SPX
- Cohort label: prospective
- Prospective start: 2026-10-02
- Generated: 2026-12-31T02:33:44.816636+00:00
- Primary result: **stressed_marketable** (corrected midpoint is a comparison baseline only)
- Registered amendment effective 2026-11-27 (code 156e177113f25ba189ff60bf7b2f2c43c18435f3)
- Registered amendment effective 2026-12-07 (code 9a93a988c89954bae7bdf1d191c7507f166f2e5e)

## Sessions

- Sessions recorded: 61
- No signal: 1
- Incomplete data: 1
- Session completion coverage: 98.4%
- Deferred sessions: 2026-12-30
- Eligible trades: 60
- Cash-settled trades: 12

## Accounting models

| Model | Trades | Net P&L | Expectancy | PF | Win% | Median | Max DD | Avg MFE | MFE cap | Top-3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| stressed_marketable | 60 | $2,481.20 | $41.35 | 1.176 | 18.3% | $-210.20 | $6,535.80 | $554.02 | 50.0% | 51.7% |
| marketable | 60 | $4,641.20 | $77.35 | 1.379 | 21.7% | $-170.20 | $5,880.60 | $582.51 | 48.3% | 51.2% |
| corrected_midpoint | 60 | $9,452.20 | $157.54 | 2.195 | 25.0% | $-135.20 | $3,054.60 | $641.77 | 45.1% | 50.3% |

## Coverage

- stressed_marketable: eligible=60 priced=60 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- marketable: eligible=60 priced=60 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- corrected_midpoint: eligible=60 priced=60 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0

## stressed_marketable by half

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| first_half | 30 | $492.60 | $16.42 | 1.085 | 20.0% |
| second_half | 30 | $1,988.60 | $66.29 | 1.239 | 16.7% |

## stressed_marketable by settlement

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 12 | $15,775.80 | $1,314.65 | 23.530 | 83.3% |
| intraday_exit | 48 | $-13,294.60 | $-276.97 | 0.010 | 2.1% |

## stressed_marketable by direction

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| CALL | 31 | $5,682.00 | $183.29 | 2.002 | 19.4% |
| PUT | 29 | $-3,200.80 | $-110.37 | 0.621 | 17.2% |

## stressed_marketable by month

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 21 | $2,979.40 | $141.88 | 1.901 | 28.6% |
| 2026-11 | 19 | $-3,554.60 | $-187.08 | 0.478 | 5.3% |
| 2026-12 | 20 | $3,056.40 | $152.82 | 1.762 | 20.0% |

## stressed_marketable by exit_reason

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 12 | $15,775.80 | $1,314.65 | 23.530 | 83.3% |
| drawdown_afternoon | 10 | $-2,352.00 | $-235.20 | 0.052 | 10.0% |
| drawdown_late_morning | 8 | $-4,696.60 | $-587.08 | 0.000 | 0.0% |
| drawdown_morning | 30 | $-6,246.00 | $-208.20 | 0.000 | 0.0% |

## Registered endpoint

- eligible_trades: 60/120 (not met)
- cash_settled_trades: 12/20 (not met)
- stressed_winners: 11/15 (not met)
- Endpoint reached: no

## Decision gates

- session_data_complete: fail
- stressed_net_pnl_positive: pass
- stressed_expectancy_positive: pass
- stressed_profit_factor_above_one: pass
- marketable_positive_in_both_halves: pass
- executable_entry_coverage: pass
- top3_within_limit: fail
- drawdown_within_limit: pass
- Entry coverage: 100.0%
- Edge classification: **no_executable_edge**

Conclusion is provisional until the registered endpoint is reached.
