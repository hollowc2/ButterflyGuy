#!/usr/bin/env bash
# Post-close audit (5 min after close-out): proves a deliberate stop, broker and live DB
# flat, paper unchanged, and the day's live trade closed with reconciled risk accounting and
# a delivered exit notice. Then posts the order-pricing report. Read-only.
set -euo pipefail
source "$(dirname "$0")/common.sh"
exec >>"$D/after-close.log" 2>&1
trap 'rc=$?; if [ "$rc" -ne 0 ]; then notify_critical "⚠️ $LABEL $DATE after-close audit failed; check $D/after-close.log. No automatic bypass or forced stop." || true; fi' EXIT
[ "$(date -u +%F)" = "$DATE" ]
[ -e "$D/ACTIVATED" ] || { echo "$(ts) never activated (preflight or activation refused); nothing to do"; exit 0; }
[ -e "$D/VERIFIED" ]
[ -e "$D/STOPPED" ]
[ "$(running "$LIVE_C")" = 0 ]
live_flat_for_stop
[ "$(paper_fingerprint)" = "$(cat "$D/paper.fingerprint")" ]
docker exec -i "$PAPER_C" python - "$DATE" "$LIVE_DB" <<'PY'
import asyncio,datetime as dt,json,sys
from butterfly_guy.core.config import load_config
from butterfly_guy.scripts.spx_live_db import connect_read_only
async def main():
 day=dt.date.fromisoformat(sys.argv[1])
 conn=await connect_read_only(load_config('configs/config.yaml').database,sys.argv[2])
 try:
  async with conn.transaction(isolation='repeatable_read',readonly=True):
   trades=await conn.fetch("SELECT id,status,quantity,pnl,metadata->>'exit_notification_status' AS receipt, metadata->>'exit_notification_kind' AS receipt_kind, metadata->>'exit_notification_accepted_at' AS accepted_at, metadata->>'risk_fees_reconciled' AS fees_reconciled, metadata->'broker_cash_pnl'->>'net_pnl_usd' AS net_pnl_usd FROM butterfly_trades WHERE underlying='SPX' AND trade_date=$1 ORDER BY id",day)
   risk=await conn.fetchrow("SELECT trade_count,realized_pnl FROM daily_risk_state WHERE underlying='SPX' AND trade_date=$1",day)
   assert len(trades)<=1, 'more than one live trade'
   assert all(t['quantity']==1 and t['status']=='CLOSED' and t['pnl'] is not None for t in trades), 'trade not closed/reconciled'
   if trades:
    expected_realized=sum(float(t['net_pnl_usd']) if t['fees_reconciled']=='true' and t['net_pnl_usd'] is not None else float(t['pnl'])*100*int(t['quantity']) for t in trades)
    assert risk and risk['trade_count']==1 and abs(float(risk['realized_pnl'])-expected_realized)<=0.01, 'risk accounting differs'
    assert all(t['receipt']=='sent' or (t['receipt_kind']=='fee_update' and t['accepted_at']) for t in trades), 'exit delivery still pending'
   else:
    assert not risk or (risk['trade_count']==0 and risk['realized_pnl']==0), 'no-trade risk state differs'
   print(json.dumps({'date':str(day),'trades':[dict(t) for t in trades],'risk':dict(risk) if risk else None,'no_trade_day':not trades,'accounting_reconciled':True,'deliberate_stop_verified':True},default=str))
 finally:await conn.close()
asyncio.run(main())
PY
echo "$(ts) after-close audit passed"
if docker exec -i "$PAPER_C" python - <"$REL/tools/spx_live_pricing_report.py" >"$D/pricing-report.txt" 2>"$D/pricing-report.err"; then
  notify "📊 $LABEL $DATE order pricing: $(grep -E '^(entries|exits):' "$D/pricing-report.txt" | tr '\n' ' ')" || true
  echo "$(ts) pricing report written: $D/pricing-report.txt"
else
  notify_error "⚠️ $LABEL $DATE pricing report failed; see $D/pricing-report.err" || true
  echo "$(ts) pricing report failed"
fi
