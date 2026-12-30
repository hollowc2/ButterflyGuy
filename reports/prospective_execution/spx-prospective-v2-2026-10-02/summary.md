# Prospective execution validation — spx-prospective-v2-2026-10-02

- Asset: SPX
- Cohort label: prospective
- Prospective start: 2026-10-02
- Generated: 2026-12-30T02:33:12.495200+00:00
- Primary result: **stressed_marketable** (corrected midpoint is a comparison baseline only)
- Registered amendment effective 2026-11-27 (code 156e177113f25ba189ff60bf7b2f2c43c18435f3)
- Registered amendment effective 2026-12-07 (code 9a93a988c89954bae7bdf1d191c7507f166f2e5e)

## Sessions

- Sessions recorded: 60
- No signal: 1
- Incomplete data: 1
- Session completion coverage: 98.4%
- Deferred sessions: 2026-12-29
- Eligible trades: 59
- Cash-settled trades: 11

## Accounting models

| Model | Trades | Net P&L | Expectancy | PF | Win% | Median | Max DD | Avg MFE | MFE cap | Top-3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| stressed_marketable | 59 | $2,083.80 | $35.32 | 1.148 | 17.0% | $-210.20 | $6,535.80 | $542.40 | 50.6% | 53.0% |
| marketable | 59 | $4,223.80 | $71.59 | 1.345 | 20.3% | $-170.20 | $5,880.60 | $570.69 | 48.9% | 52.5% |
| corrected_midpoint | 59 | $9,021.80 | $152.91 | 2.141 | 23.7% | $-135.20 | $3,054.60 | $630.23 | 45.5% | 51.6% |

## Coverage

- stressed_marketable: eligible=59 priced=59 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- marketable: eligible=59 priced=59 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- corrected_midpoint: eligible=59 priced=59 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0

## stressed_marketable by half

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| first_half | 30 | $492.60 | $16.42 | 1.085 | 20.0% |
| second_half | 29 | $1,591.20 | $54.87 | 1.191 | 13.8% |

## stressed_marketable by settlement

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 11 | $15,378.40 | $1,398.04 | 22.963 | 81.8% |
| intraday_exit | 48 | $-13,294.60 | $-276.97 | 0.010 | 2.1% |

## stressed_marketable by direction

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| CALL | 31 | $5,682.00 | $183.29 | 2.002 | 19.4% |
| PUT | 28 | $-3,598.20 | $-128.51 | 0.574 | 14.3% |

## stressed_marketable by month

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 21 | $2,979.40 | $141.88 | 1.901 | 28.6% |
| 2026-11 | 19 | $-3,554.60 | $-187.08 | 0.478 | 5.3% |
| 2026-12 | 19 | $2,659.00 | $139.95 | 1.663 | 15.8% |

## stressed_marketable by exit_reason

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 11 | $15,378.40 | $1,398.04 | 22.963 | 81.8% |
| drawdown_afternoon | 10 | $-2,352.00 | $-235.20 | 0.052 | 10.0% |
| drawdown_late_morning | 8 | $-4,696.60 | $-587.08 | 0.000 | 0.0% |
| drawdown_morning | 30 | $-6,246.00 | $-208.20 | 0.000 | 0.0% |

## Registered endpoint

- eligible_trades: 59/120 (not met)
- cash_settled_trades: 11/20 (not met)
- stressed_winners: 10/15 (not met)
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
