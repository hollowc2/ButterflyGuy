#!/usr/bin/env bash
# Read-only gates before a live session. The 06:20 PT timer runs it with --early; activation
# runs it again in full (ExecStartPre) and refuses to start unless it passes. It can only
# block a start: no bypass, no forced stop.
set -euo pipefail
source "$(dirname "$0")/common.sh"
exec >>"$D/preflight.log" 2>&1
REASON=""
# A failed full preflight (activation's ExecStartPre) means activate.sh never runs: REFUSED
# tells the "armed but never activated" alert that the session was refused, not missed.
trap 'rc=$?; if [ "$rc" -ne 0 ]; then
  notify_critical "⚠️ $LABEL $DATE preflight failed${REASON:+: $REASON}; check $D/preflight.log. No automatic bypass or forced stop." || true
  [ "${1:-}" = --early ] || [ -e "$D/ACTIVATED" ] || touch "$D/REFUSED"
fi; session_metrics' EXIT
echo "$(ts) $LABEL $DATE preflight${1:+ $1}"
(cd "$D" && sha256sum --check --quiet activation.sha256) \
  || { REASON="activation.sha256 does not verify (files changed since prepare.sh)"; exit 1; }
[ "$(date -u +%F)" = "$DATE" ] || { REASON="wrong date $(date -u +%F)"; exit 1; }
[ -z "$PRICING_ERROR" ] || { REASON="$PRICING_ERROR"; exit 1; }
[ -z "$OBSERVE_ERROR" ] || { REASON="$OBSERVE_ERROR"; exit 1; }
[ -z "$APPROVED_ACCOUNT_ERROR" ] || { REASON="$APPROVED_ACCOUNT_ERROR"; exit 1; }
if [ "$REHEARSAL" != 1 ]; then
  [ -n "$APPROVED_ACCOUNT_DIGEST" ] || { REASON="approved account digest missing"; exit 1; }
fi
[ "$(running "$LIVE_C")" = 0 ] || { REASON="live container is already running"; exit 1; }
[ "$(running "$PAPER_C")" = 1 ] || { REASON="expected exactly one running paper SPX container"; exit 1; }
paper_is_paper || { REASON="paper container is not paper on $PAPER_DB"; exit 1; }
token_match "$PAPER_C" || { REASON="token file differs between host and paper container"; exit 1; }
if [ -n "$APPROVED_ACCOUNT_DIGEST" ]; then
  flat_out=$(broker_flat --approved-account-digest "$APPROVED_ACCOUNT_DIGEST") \
    || { REASON="broker flat/auth check failed"; exit 1; }
  grep -qxF "approved_account_digest=$APPROVED_ACCOUNT_DIGEST" <<<"$flat_out" \
    || { REASON="broker flat approved account digest mismatch"; exit 1; }
else
  broker_flat || { REASON="broker flat/auth check failed"; exit 1; }
fi
# Owner gate (2026-12-01): Schwab margin equity must be above the account monitor's floor,
# read the same way (currentBalances.equity, strictly). Read-only; it can only block the start.
equity_out=$(docker exec -i "$PAPER_C" python - <<'PY'
import asyncio,sys
from butterfly_guy.core.config import load_config
from butterfly_guy.data.schwab_client import SchwabClientWrapper
from butterfly_guy.services.account_monitor import parse_margin_equity
async def main():
 config=load_config('configs/config.yaml')
 floor=config.account_monitor.minimum_equity
 schwab=SchwabClientWrapper(config.schwab)
 await schwab.initialize()
 try:equity=parse_margin_equity(await schwab.get_account_snapshot())
 finally:await schwab.close()
 ok=float(equity)>floor
 print(f"margin equity ${equity:,.2f} {'above' if ok else 'at or below'} the ${floor:,.0f} floor")
 sys.exit(0 if ok else 2)
asyncio.run(main())
PY
) && equity_rc=0 || equity_rc=$?
equity_out=${equity_out##*$'\n'}  # the verdict line; client logs come first
echo "$(ts) equity gate: ${equity_out:-no output} (rc $equity_rc)"
if [ "$equity_rc" -ne 0 ]; then
  if [ "$equity_rc" = 2 ]; then REASON="$equity_out"; else REASON="could not read margin equity"; fi
  [ "${1:-}" = "--early" ] && REASON="$REASON (the activation re-checks and refuses to start unless it clears)"
  exit 1
fi
db_tool check "${CHECK_ARGS[@]}" || { REASON="$LIVE_DB gate failed (schema, flatness or paper rows)"; exit 1; }
# Prior-session closes reach daily_bars only after the 06:30 PT collector start, so the
# 06:20 early run skips that one check; activation runs the full preflight first.
if [ "${1:-}" = "--early" ]; then
  echo "$(ts) early preflight passed (prior-session closes are checked at activation)"
  exit 0
fi
# Require the previous session's SPX and VIX closes before activation seeds live bars.
docker exec -i "$PAPER_C" python - "$DATE" <<'PY' || { REASON="session calendar or prior-session SPX/VIX daily closes check failed"; exit 1; }
import asyncio,datetime as dt,sys
from butterfly_guy.core.config import load_config
from butterfly_guy.core.time_utils import is_trading_day,previous_trading_day,market_close_time
from butterfly_guy.scripts.spx_live_db import connect_read_only
async def main():
 day=dt.date.fromisoformat(sys.argv[1])
 # Half-day sessions are refused: the session times assume a 16:00 ET close.
 assert is_trading_day(day) and market_close_time(day)==dt.time(16), 'unexpected session calendar'
 previous=previous_trading_day(day)
 conn=await connect_read_only(load_config('configs/config.yaml').database,'butterfly_guy')
 try:
  for symbol in ['SPX','$VIX']:
   value=await conn.fetchval('SELECT close FROM daily_bars WHERE underlying=$1 AND date=$2',symbol,previous)
   assert value is not None and value>0, f'missing prior-session daily close: {symbol} {previous}'
 finally:await conn.close()
 print('Prior-session SPX and VIX closes verified')
asyncio.run(main())
PY
echo "$(ts) preflight passed"
