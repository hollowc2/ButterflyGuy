# Prospective execution validation — spx-prospective-v2-2026-10-02

- Asset: SPX
- Cohort label: prospective
- Prospective start: 2026-10-02
- Generated: 2027-01-01T02:37:21.261016+00:00
- Primary result: **stressed_marketable** (corrected midpoint is a comparison baseline only)
- Registered amendment effective 2026-11-27 (code 156e177113f25ba189ff60bf7b2f2c43c18435f3)
- Registered amendment effective 2026-12-07 (code 9a93a988c89954bae7bdf1d191c7507f166f2e5e)

## Sessions

- Sessions recorded: 62
- No signal: 1
- Incomplete data: 1
- Session completion coverage: 98.4%
- Deferred sessions: 2026-12-31
- Eligible trades: 61
- Cash-settled trades: 13

## Accounting models

| Model | Trades | Net P&L | Expectancy | PF | Win% | Median | Max DD | Avg MFE | MFE cap | Top-3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| stressed_marketable | 61 | $2,228.60 | $36.53 | 1.155 | 18.0% | $-210.20 | $6,535.80 | $544.94 | 50.0% | 51.7% |
| marketable | 61 | $4,408.60 | $72.27 | 1.353 | 21.3% | $-170.20 | $5,880.60 | $572.96 | 48.3% | 51.2% |
| corrected_midpoint | 61 | $9,232.60 | $151.35 | 2.136 | 24.6% | $-135.20 | $3,054.60 | $631.25 | 45.1% | 50.3% |

## Coverage

- stressed_marketable: eligible=61 priced=61 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- marketable: eligible=61 priced=61 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- corrected_midpoint: eligible=61 priced=61 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0

## stressed_marketable by half

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| first_half | 31 | $120.00 | $3.87 | 1.019 | 19.4% |
| second_half | 30 | $2,108.60 | $70.29 | 1.257 | 16.7% |

## stressed_marketable by settlement

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 13 | $15,523.20 | $1,194.09 | 17.292 | 76.9% |
| intraday_exit | 48 | $-13,294.60 | $-276.97 | 0.010 | 2.1% |

## stressed_marketable by direction

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| CALL | 32 | $5,429.40 | $169.67 | 1.916 | 18.8% |
| PUT | 29 | $-3,200.80 | $-110.37 | 0.621 | 17.2% |

## stressed_marketable by month

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 21 | $2,979.40 | $141.88 | 1.901 | 28.6% |
| 2026-11 | 19 | $-3,554.60 | $-187.08 | 0.478 | 5.3% |
| 2026-12 | 21 | $2,803.80 | $133.51 | 1.657 | 19.1% |

## stressed_marketable by exit_reason

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 13 | $15,523.20 | $1,194.09 | 17.292 | 76.9% |
| drawdown_afternoon | 10 | $-2,352.00 | $-235.20 | 0.052 | 10.0% |
| drawdown_late_morning | 8 | $-4,696.60 | $-587.08 | 0.000 | 0.0% |
| drawdown_morning | 30 | $-6,246.00 | $-208.20 | 0.000 | 0.0% |

## Registered endpoint

- eligible_trades: 61/120 (not met)
- cash_settled_trades: 13/20 (not met)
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
