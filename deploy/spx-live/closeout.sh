#!/usr/bin/env bash
# 13:45 PT close-out: export live evidence and the paired paper/live report, then stop the
# live container only if the broker and the live DB are flat. Never touches app_spx.
set -uo pipefail
source "$(dirname "$0")/common.sh"
open_log closeout
trap 'rc=$?; session_metrics; exit "$rc"' EXIT
echo "=== $(ts) close-out start: $LABEL $DATE"

if ! state=$(running "$LIVE_C"); then
  echo "$(ts) FAILED: Docker could not list containers"
  notify_critical "🚨 $LABEL $DATE close-out FAILED: Docker could not say whether the live container is running; nothing was halted, exported or stopped. Check Helios: $D/closeout.log" || true
  exit 1
fi
if [ "$state" = 0 ]; then
  echo "$(ts) live container not running; nothing to close out"
  exit 0
fi
# Draining another session's date or database would protect nothing: touch nothing.
if ! check_live_session; then
  echo "$(ts) REFUSED: $SESSION_MISMATCH"
  notify_critical "🚨 $LABEL $DATE close-out REFUSED: $SESSION_MISMATCH. Nothing halted, exported or stopped; the live container was left running. Check session.env and Helios: $D/closeout.log" || true
  exit 1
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

# Exit status: 0 stopped, or deliberately left running because it is read as not flat yet
# (e.g. settlement not posted); 1 a failure (halt, a flatness read, stop, identity,
# artifacts or notification); 3 halted, but an admitted entry did not finish.
halt_entries
halt_rc=$?
flat_rc=
[ "$halt_rc" = 0 ] && { live_flat_for_stop; flat_rc=$?; }
if [ "$halt_rc" != 0 ]; then
  [ "$halt_rc" = 3 ] && rc=3 || rc=1
  notify_critical "🚨 $LABEL $DATE close-out: $HALT_NOTE. Flatness was not checked; the live container was LEFT RUNNING to manage any position. Check ToS and Helios now; stop it once flat: $D/stop-live.sh. $ev. $paper_note.$artifact_note" || rc=1
elif [ "$flat_rc" != 0 ] && [ "$flat_rc" != 3 ]; then
  rc=1
  notify_critical "🚨 $LABEL $DATE close-out: could not read whether the broker and $LIVE_DB are flat (a check failed: auth, broker response or DB). Live container LEFT RUNNING ($HALT_NOTE). Check Helios: $D/closeout.log. $ev. $paper_note.$artifact_note" || rc=1
elif [ "$flat_rc" = 3 ]; then
  notify_critical "⚠️ $LABEL $DATE: not flat yet (broker positions/orders or an open live trade, e.g. settlement not posted). Live container left running ($HALT_NOTE; none after today). $ev. Stop it once flat: $D/stop-live.sh. $paper_note.$artifact_note" || rc=1
elif ! same_live_container; then
  rc=1
  echo "$(ts) REFUSED: the live container was replaced during the checks"
  notify_critical "🚨 $LABEL $DATE close-out: the live container was replaced during the checks; REFUSED to stop it ($HALT_NOTE). Check Helios: $D/closeout.log$artifact_note" || rc=1
elif stop_live "$LIVE_ID"; then
  notify "🏁 $LABEL $DATE closed: broker & $LIVE_DB flat, $ev, live container stopped, $paper_note.$artifact_note" || rc=1
else
  rc=1
  notify_critical "🚨 $LABEL $DATE: flat but the live container did not stop${STOP_FAIL:+: $STOP_FAIL}. Check Helios: $D/closeout.log$artifact_note" || rc=1
fi
echo "=== $(ts) close-out done"
exit "$rc"
