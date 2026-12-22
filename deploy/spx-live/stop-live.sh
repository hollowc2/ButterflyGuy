#!/usr/bin/env bash
# Manual rollback: confirm the running live container is this session's bot, halt and
# drain its new entries, then stop it once the broker and the live DB are flat. FORCE=1
# skips every check and stops it anyway; that leaves any open live position UNMANAGED, so
# it is the operator's decision only. Never touches app_spx.
set -uo pipefail
source "$(dirname "$0")/common.sh"
open_log stop-live
trap 'rc=$?; session_metrics; exit "$rc"' EXIT
echo "=== $(ts) stop-live start: $LABEL $DATE"

if ! state=$(running "$LIVE_C"); then
  echo "$(ts) FAILED: Docker could not list containers; nothing was stopped"
  notify_critical "🚨 $LABEL $DATE: stop-live FAILED: Docker could not say whether the live container is running; nothing was halted or stopped. Check Helios: $D/stop-live.log"
  exit 1
fi
if [ "$state" = 0 ]; then
  echo "$(ts) live container not running"
  exit 0
fi
refuse() {
  echo "$(ts) REFUSED: $1 (FORCE=1 to override)"
  notify_critical "⚠️ $LABEL $DATE: stop-live REFUSED, live container left running to manage any position; $1. Log: $D/stop-live.log"
  exit 1
}
if [ "${FORCE:-0}" != 1 ]; then
  # Draining another session's date or database would protect nothing.
  check_live_session || refuse "$SESSION_MISMATCH; nothing halted"
  # Without the drain an entry admitted after the flatness reads could fill unmanaged.
  halt_entries
  [ "$?" = 0 ] || refuse "$HALT_NOTE"
  live_flat_for_stop || refuse "could not confirm flatness ($HALT_NOTE)"  # 3 not flat, 1 unread
  same_live_container || refuse "the live container was replaced during the checks ($HALT_NOTE)"
fi
act save_logs "$D" || echo "$(ts) saving container logs FAILED"
# Guarded: exactly the container verified and drained above. FORCE=1: the service.
target=$LIVE_ID
[ "${FORCE:-0}" = 1 ] && target=""
if stop_live "$target"; then
  if [ "${FORCE:-0}" = 1 ]; then
    notify_critical "⏹️ $LABEL $DATE: live container stopped by operator (FORCE=1); paper untouched."
  else
    notify "⏹️ $LABEL $DATE: live container stopped by operator${FORCE:+ (FORCE=$FORCE)}; paper untouched."
  fi
else
  notify_critical "🚨 $LABEL $DATE: stop-live did not stop the live container${STOP_FAIL:+: $STOP_FAIL}. Check Helios: $D/stop-live.log"
  exit 1
fi
echo "=== $(ts) stop-live done"
