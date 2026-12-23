#!/usr/bin/env bash
# Mid-session evidence capture (12:55 and 13:10 PT timers): exports the live DB evidence,
# container log and paired paper/live report into a new capture-<UTC> directory. Read-only
# on both bots; it never starts or stops anything.
set -euo pipefail
source "$(dirname "$0")/common.sh"
exec >>"$D/capture.log" 2>&1
trap 'rc=$?; if [ "$rc" -ne 0 ]; then notify_error "⚠️ $LABEL $DATE evidence capture failed; check $D/capture.log. No automatic bypass or forced stop." || true; fi' EXIT
[ "$(date -u +%F)" = "$DATE" ]
[ -e "$D/ACTIVATED" ] || { echo "$(ts) never activated (preflight or activation refused); nothing to do"; exit 0; }
[ -e "$D/VERIFIED" ]
[ "$(running "$LIVE_C")" = 1 ]
out="$D/capture-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -m 700 "$out"
export_evidence "$out"
save_logs "$out"
paired_report "$out"
echo "$(ts) capture completed: $out"
