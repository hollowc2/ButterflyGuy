# XSP paper settlement failure incident — December 24, 2026

## Status

**Resolved.** XSP paper trade 473 closed through the normal paper cash-settlement
path after the early-close session-history fix was deployed to `butterfly_xsp_app`.
The `ButterflyGuySettlementFailure` alert was resolved only after the persisted
close and settlement metadata were verified.

## Incident record

- **Alerts:** `ButterflyGuySettlementFailure (XSP)` at 10:00 AM PT
  (18:00:08 UTC) and an Alertmanager repeat at approximately 10:16 AM PT.
- **Affected trade:** `butterfly_trades.id = 473` (XSP CALL 743/747/751,
  expiration `2026-12-24`, paper trading).
- **Initial failure:** Gateway returned HTTP 200 for `$XSP` regular-session
  history with the `early_close` quality flag. `GatewayAuthoritativeMarketDataProvider`
  rejected the flag, the same-day official `daily_bars` close was unavailable, and
  `PositionService` raised `SettlementEvidenceError`, leaving the trade OPEN.
- **Deployed fix commit:** `f5489615c3f826de11f860d878b939d42ec1b8ba` (`f548961`)
- **Deployed image digest:** `sha256:2b082e9b29ecab270600be9074cc76a320fac0614fb9415d9700e1ce01289536`
- **Release directory:** `/opt/butterflyguy-releases/xsp-early-close-f548961`
- **Rollback baseline:** image `sha256:055df919b9e3493019335cbf299bb068af7a211cfb8c49092301d91f6bb99021`,
  manifest `/opt/butterflyguy-releases/paper-group-01b81d4/compose.json`.
  Only `app_xsp` was deployed; SPX/NDX/live containers were untouched.

## Trade 473 close record

| Field | Value |
|---|---|
| Status | `CLOSED` |
| Exit reason | `cash_settled` |
| Exit price | `0.2900` |
| P&L | `-0.0900` |
| Settlement source | `market_data_final_regular_session_1m_close` |
| Settlement spot | `743.29` |
| Settlement spot time | `2026-12-24T12:59:00-05:00` |
| `paper_settlement_provisional` | `true` |

The deployed startup recovery logged `recovered_open_trade`,
`market_closed_cash_settle`, `cash_settlement_final_1m_close` (spot `743.29`),
and `cash_settle_complete`. The XSP Alertmanager alert list was then empty.

## Verification

- Focused provider and settlement regressions: `98 passed`.
- Full suite: `3073 passed, 82 skipped`.
- `graphify update .` completed.
- Only `app_xsp` changed image; `butterfly_spx_app` and `butterfly_ndx_app`
  kept their baseline container IDs.

## Follow-ups

1. **Official-close reconciliation (pending official close).** `daily_bars` still
   had XSP through `2026-12-23` at 19:31 UTC on December 24, and Cboe's published
   2026 weekly settlement values also ended at `2026-12-23`; the official
   `2026-12-24` close is expected to be stored by the next-session collector
   (Monday, December 28, 2026, 09:30 ET). A read-only dry run at 19:36 UTC
   returned `Would correct (dry run; pass --apply): 0 trade(s), total P&L change
   +0.00 $/ct` because trade 473 has no matching `daily_bars` row yet. Once
   present, run the existing script in dry-run mode inside the XSP container:
   ```bash
   docker exec -e BUTTERFLY_XSP_RECOVER_HELD_QUOTES= -i butterfly_xsp_app \
     python -m butterfly_guy.scripts.reconcile_paper_settlements
   ```
   The empty `BUTTERFLY_XSP_RECOVER_HELD_QUOTES` override avoids the container's
   XSP-only recovery setting conflicting with the script's default SPX config.
   Report the calculated difference for trade 473 (and any other provisional
   paper settlements listed) before deciding whether to run `--apply`. Do not
   apply a write without reviewing the dry-run output.
2. **Shared provider change — next live release review.** The `early_close`
   allowance is in the shared gateway provider and applies to session-history
   calls on recognized early-close dates for SPX/NDX/live callers as well. It
   must be reviewed in the next live release gate. Existing live safeguards
   remain: final-minute/date/positive-finite checks, Schwab opening-transaction
   evidence for provisional settlement, and fallback to waiting for posted
   broker cash settlement.
3. **Paper settlement retries — separate follow-up.** No same-day retry or
   automatic re-check after a paper `SettlementEvidenceError` was added in this
   fix. Track and design that separately.
4. **Automatic paper alert resolution — separate follow-up.** Paper-mode startup
   does not automatically clear `settlement_failure`; this incident's alert was
   resolved manually after verification. Track automatic paper alert resolution
   separately.
