#!/usr/bin/env bash
# Manual rollback: halt and drain new entries, then stop the live SPX container once the
# broker and the live DB are flat. FORCE=1 skips both and stops it anyway; that leaves any
# open live position UNMANAGED, so it is the operator's decision only. Never touches app_spx.
set -uo pipefail
source "$(dirname "$0")/common.sh"
open_log stop-live
echo "=== $(ts) stop-live start: $LABEL $DATE"

if [ "$(running "$LIVE_C")" = 0 ]; then
  echo "$(ts) live container not running"
  exit 0
fi
if [ "${FORCE:-0}" != 1 ]; then
  # Without the drain an entry admitted after the flatness reads could fill unmanaged.
  halt_entries
  halt_rc=$?
  if [ "$halt_rc" != 0 ] || ! live_flat_for_stop; then
    echo "$(ts) REFUSED: could not confirm flatness with entries drained (FORCE=1 to override)"
    notify "⚠️ $LABEL $DATE: stop-live REFUSED, live container left running to manage any position; $HALT_NOTE. Log: $D/stop-live.log"
    exit 1
  fi
fi
act save_logs "$D" || echo "$(ts) saving container logs FAILED"
if stop_live; then
  notify "⏹️ $LABEL $DATE: live container stopped by operator${FORCE:+ (FORCE=$FORCE)}; paper untouched."
else
  notify "🚨 $LABEL $DATE: stop-live did not stop the live container. Check Helios: $D/stop-live.log"
  exit 1
fi
echo "=== $(ts) stop-live done"
