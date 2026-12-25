# Prospective execution validation — spx-prospective-v2-2026-10-02

- Asset: SPX
- Cohort label: prospective
- Prospective start: 2026-10-02
- Generated: 2026-12-25T02:34:10.576936+00:00
- Primary result: **stressed_marketable** (corrected midpoint is a comparison baseline only)
- Registered amendment effective 2026-11-27 (code 156e177113f25ba189ff60bf7b2f2c43c18435f3)
- Registered amendment effective 2026-12-07 (code 9a93a988c89954bae7bdf1d191c7507f166f2e5e)

## Sessions

- Sessions recorded: 58
- No signal: 1
- Incomplete data: 1
- Session completion coverage: 98.3%
- Deferred sessions: 2026-12-24
- Eligible trades: 57
- Cash-settled trades: 11

## Accounting models

| Model | Trades | Net P&L | Expectancy | PF | Win% | Median | Max DD | Avg MFE | MFE cap | Top-3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| stressed_marketable | 57 | $2,549.20 | $44.72 | 1.187 | 17.5% | $-210.20 | $6,535.80 | $555.03 | 51.2% | 53.0% |
| marketable | 57 | $4,609.20 | $80.86 | 1.389 | 21.1% | $-170.20 | $5,880.60 | $583.53 | 49.5% | 52.5% |
| corrected_midpoint | 57 | $9,361.20 | $164.23 | 2.237 | 24.6% | $-135.20 | $3,054.60 | $643.89 | 46.1% | 51.6% |

## Coverage

- stressed_marketable: eligible=57 priced=57 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- marketable: eligible=57 priced=57 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0
- corrected_midpoint: eligible=57 priced=57 unpriced=0 coverage=100.0% missing_entry=0 crossed_entry=0 missing_exit=0 crossed_exit=0 skipped_exit_obs=0 settlement_fallbacks=0

## stressed_marketable by half

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| first_half | 29 | $742.80 | $25.61 | 1.134 | 20.7% |
| second_half | 28 | $1,806.40 | $64.51 | 1.223 | 14.3% |

## stressed_marketable by settlement

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 11 | $15,378.40 | $1,398.04 | 22.963 | 81.8% |
| intraday_exit | 46 | $-12,829.20 | $-278.90 | 0.010 | 2.2% |

## stressed_marketable by direction

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| CALL | 30 | $5,977.20 | $199.24 | 2.112 | 20.0% |
| PUT | 27 | $-3,428.00 | $-126.96 | 0.586 | 14.8% |

## stressed_marketable by month

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 21 | $2,979.40 | $141.88 | 1.901 | 28.6% |
| 2026-11 | 19 | $-3,554.60 | $-187.08 | 0.478 | 5.3% |
| 2026-12 | 17 | $3,124.40 | $183.79 | 1.881 | 17.6% |

## stressed_marketable by exit_reason

| Group | Trades | Net P&L | Expectancy | PF | Win% |
| --- | ---: | ---: | ---: | ---: | ---: |
| cash_settled | 11 | $15,378.40 | $1,398.04 | 22.963 | 81.8% |
| drawdown_afternoon | 10 | $-2,352.00 | $-235.20 | 0.052 | 10.0% |
| drawdown_late_morning | 7 | $-4,401.40 | $-628.77 | 0.000 | 0.0% |
| drawdown_morning | 29 | $-6,075.80 | $-209.51 | 0.000 | 0.0% |

## Registered endpoint

- eligible_trades: 57/120 (not met)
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
