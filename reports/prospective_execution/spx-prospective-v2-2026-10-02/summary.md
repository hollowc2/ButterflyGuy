# Prospective execution validation — spx-prospective-v2-2026-10-02

- Asset: SPX
- Cohort label: prospective
- Prospective start: 2026-10-02
- Generated: 2026-12-23T02:36:33.043106+00:00
- Primary result: **stressed_marketable** (corrected midpoint is a comparison baseline only)
- Registered amendment effective 2026-11-27 (code 156e177113f25ba189ff60bf7b2f2c43c18435f3)
- Registered amendment effective 2026-12-07 (code 9a93a988c89954bae7bdf1d191c7507f166f2e5e)

## Sessions

- Sessions recorded: 56
- No signal: 1
- Incomplete data: 1
- Session completion coverage: 98.2%
- Deferred sessions: 2026-12-22
- Eligible trades: 55
- Cash-settled trades: 11

## Accounting models

| Model | Trades | Net P&L | Expectancy | PF | Win% | Median | Max DD | Avg MFE | MFE cap | Top-3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| stressed_marketable | 55 | $3,004.60 | $54.63 | 1.228 | 18.2% | $-210.20 | $6,535.80 | $568.59 | 51.8% | 53.0% |
| marketable | 55 | $4,984.60 | $90.63 | 1.434 | 21.8% | $-170.20 | $5,880.60 | $596.67 | 50.2% | 52.5% |
| corrected_midpoint | 55 | $9,676.60 | $175.94 | 2.334 | 25.4% | $-135.20 | $3,054.60 | $657.80 | 46.8% | 51.6% |

## Coverage

- stressed_marketable: eligible=55 priced=55 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- marketable: eligible=55 priced=55 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- corrected_midpoint: eligible=55 priced=55 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0

## stressed_marketable by half

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| first_half | 28 | $958.00 | $34.21 | 1.180 | 21.4% |
| second_half | 27 | $2,046.60 | $75.80 | 1.260 | 14.8% |

## stressed_marketable by settlement

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 11 | $15,378.40 | $1,398.04 | 22.963 | 81.8% |
| intraday_exit | 44 | $-12,373.80 | $-281.22 | 0.010 | 2.3% |

## stressed_marketable by direction

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| CALL | 30 | $5,977.20 | $199.24 | 2.112 | 20.0% |
| PUT | 25 | $-2,972.60 | $-118.90 | 0.620 | 16.0% |

## stressed_marketable by month

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 21 | $2,979.40 | $141.88 | 1.901 | 28.6% |
| 2026-11 | 19 | $-3,554.60 | $-187.08 | 0.478 | 5.3% |
| 2026-12 | 15 | $3,579.80 | $238.65 | 2.158 | 20.0% |

## stressed_marketable by exit_reason

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 11 | $15,378.40 | $1,398.04 | 22.963 | 81.8% |
| drawdown_afternoon | 10 | $-2,352.00 | $-235.20 | 0.052 | 10.0% |
| drawdown_late_morning | 6 | $-4,141.20 | $-690.20 | 0.000 | 0.0% |
| drawdown_morning | 28 | $-5,880.60 | $-210.02 | 0.000 | 0.0% |

## Registered endpoint

- eligible_trades: 55/120 (not met)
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
