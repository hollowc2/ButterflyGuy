#!/usr/bin/env bash
# 13:45 PT close-out: export live evidence and the paired paper/live report, then stop the
# live container only if the broker and the live DB are flat. Never touches app_spx.
set -uo pipefail
source "$(dirname "$0")/common.sh"
open_log closeout
echo "=== $(ts) close-out start: $LABEL $DATE"

if [ "$(running "$LIVE_C")" = 0 ]; then
  echo "$(ts) live container not running; nothing to close out"
  exit 0
fi

out="$D/evidence-$(date -u +%Y%m%dT%H%M%SZ)"
rc=0
failures=()
if ! act mkdir -p "$out"; then
  rc=1
  failures+=("output directory")
fi
if act export_evidence "$out"; then
  ev="evidence saved to $out"
else
  ev="evidence export FAILED"
  rc=1
  failures+=("evidence export")
fi
if ! act save_logs "$out"; then
  echo "$(ts) saving container logs FAILED"
  rc=1
  failures+=("container logs")
fi
if ! act paired_report "$out"; then
  echo "$(ts) paired report FAILED"
  rc=1
  failures+=("paired report")
fi
echo "$(ts) $ev"
artifact_note=""
[ "${#failures[@]}" = 0 ] || artifact_note=" ⚠️ close-out incomplete: ${failures[*]}."

p0=$(cat "$D/paper.fingerprint" 2>/dev/null)
paper_note="paper untouched"
[ -n "$p0" ] && [ "$(paper_fingerprint)" != "$p0" ] && paper_note="⚠️ PAPER CONTAINER CHANGED since activation"

halt_entries
halt_rc=$?
if [ "$halt_rc" = 0 ] && live_flat_for_stop; then
  if stop_live; then
    notify "🏁 $LABEL $DATE closed: broker & $LIVE_DB flat, $ev, live container stopped, $paper_note.$artifact_note" || rc=1
  else
    rc=1
    notify "🚨 $LABEL $DATE: flat but the live container did not stop. Check Helios: $D/closeout.log$artifact_note" || rc=1
  fi
else
  notify "⚠️ $LABEL $DATE: not flat yet (broker positions/orders or an open live trade, e.g. settlement not posted). Live container left running (no new entries after today; $HALT_NOTE). $ev. Stop it once flat: $D/stop-live.sh. $paper_note.$artifact_note" || rc=1
fi
echo "=== $(ts) close-out done"
exit "$rc"
