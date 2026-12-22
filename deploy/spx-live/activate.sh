#!/usr/bin/env bash
# Start the live SPX container beside paper for one approved session (06:35 PT, or by hand
# with Corey present). Every gate must pass or nothing starts. Never touches app_spx.
set -uo pipefail
source "$(dirname "$0")/common.sh"
open_log activation
trap 'rc=$?; session_metrics; exit "$rc"' EXIT
echo "=== $(ts) activation start: $LABEL $DATE"

abort() {
  echo "$(ts) ABORT: $1"
  # Tells the "armed but never activated" alert that activation ran and refused.
  [ -e "$D/ACTIVATED" ] || act touch "$D/REFUSED"
  notify_critical "🛑 $LABEL $DATE NOT started: $1 (paper bot untouched)"
  exit 1
}

[ "$(date -u +%F)" = "$DATE" ] || abort "wrong date $(date -u +%F)"
[ -z "$PRICING_ERROR" ] || abort "$PRICING_ERROR"
[ -z "$OBSERVE_ERROR" ] || abort "$OBSERVE_ERROR"
[ -z "$APPROVED_ACCOUNT_ERROR" ] || abort "$APPROVED_ACCOUNT_ERROR"
[ -e "$D/ACTIVATED" ] && abort "activation already attempted"
[ "$(running "$PAPER_C")" = 1 ] || abort "expected exactly one running paper SPX container"
paper_is_paper || abort "paper container is not paper on $PAPER_DB"
p0=$(paper_fingerprint)
[ "$(running "$LIVE_C")" = 0 ] || abort "live container is already running"
docker image inspect "$CAND" >/dev/null 2>&1 || abort "live image $CAND missing"
[ -d "$DATA/$CHAINS" ] && [ "$(stat -c %u "$DATA/$CHAINS")" = "$CONTAINER_UID" ] \
  || abort "chain journal $DATA/$CHAINS missing or not owned by uid $CONTAINER_UID"
token_match "$PAPER_C" || abort "token file differs between host and paper container"
if [ -n "$APPROVED_ACCOUNT_DIGEST" ]; then
  flat_out=$(broker_flat --approved-account-digest "$APPROVED_ACCOUNT_DIGEST") \
    || abort "broker flat/auth check failed"
  grep -qxF "approved_account_digest=$APPROVED_ACCOUNT_DIGEST" <<<"$flat_out" \
    || abort "broker flat approved account digest mismatch"
else
  broker_flat || abort "broker flat/auth check failed"
fi
db_tool check "${CHECK_ARGS[@]}" || abort "$LIVE_DB gate failed (schema, flatness or paper rows)"
act db_tool seed-daily-bars || abort "daily bar top-up failed"
# The rollback below needs halt-entries; an older image would make it fail mid-session.
db_tool halt-entries --date "$DATE" --help >/dev/null \
  || abort "live image $CAND lacks spx_live_db halt-entries"

echo "$(ts) gates passed; starting $LIVE_C"
if [ "$DRY_RUN" != 1 ]; then
  echo "$p0" >"$D/paper.fingerprint" || abort "could not save the paper fingerprint"
fi
act touch "$D/ACTIVATED" || abort "could not record the activation attempt"
act compose up -d --no-build --pull never app_spx_live
up_rc=$?
if [ "$DRY_RUN" = 1 ]; then
  echo "=== $(ts) DRY_RUN: verification skipped"
  exit 0
fi

sleep "$WAIT_SECONDS"
fail=""
[ "$up_rc" = 0 ] || fail="compose up exit $up_rc"
[ -n "$fail" ] || fail=$(verify_live "$p0")
echo "$(ts) verify fail=${fail:-none}"
container_env "$LIVE_C" | grep -E '^(BUTTERFLY_INSTANCE_ROLE|DATABASE__NAME|EXECUTION__|RISK__|LIVE_ACCOUNT|LIVE_MAX)'

if [ -n "$fail" ]; then
  # The bot ran with orders enabled for WAIT_SECONDS and may hold a fly or be mid-entry.
  # Halt and drain entries, then stop only once that is proven and the broker and the
  # live DB are flat, checked after the drain. Anything uncertain keeps the bot managing.
  halt_entries
  halt_rc=$?
  entries=$HALT_NOTE
  case "$halt_rc" in
    0 | 3) ;;
    *) act touch "$D/ENTRY_HALT_FAILED" ;;
  esac
  # Record the outcome after the halt attempt so health can detect an interruption before it.
  act touch "$D/VERIFY_FAILED"
  if [ "$halt_rc" = 0 ] && live_flat_for_stop; then
    if stop_live; then
      notify_critical "🛑 $LABEL $DATE failed verification ($fail). Live container stopped; paper untouched. Log: $D/activation.log"
    else
      notify_critical "🚨 $LABEL $DATE failed verification ($fail) AND the live container did not stop ($entries). Check Helios now: $D/activation.log"
    fi
  else
    notify_critical "🚨 $LABEL $DATE failed verification ($fail), and it could not be shown flat with entries drained, so the live container was LEFT RUNNING to manage any position; $entries. Check ToS and Helios now; stop it once flat with $D/stop-live.sh. Log: $D/activation.log"
  fi
  exit 1
fi
act touch "$D/VERIFIED"
if [ "$OBSERVE" = 1 ]; then
  notify "✅ $LABEL $DATE RUNNING beside paper: entries BLOCKED (live-test date $OBSERVE_DATE), no orders; startup reconcile, broker checks and health only. DB $LIVE_DB. Close-out $CLOSEOUT_PT PT."
else
  notify "✅ $LABEL $DATE RUNNING beside paper: 1 fly max, ≤4.00 debit, $ENTRIES, $EXITS, entries 07:00–07:45 PT, DB $LIVE_DB. Close-out $CLOSEOUT_PT PT."
fi
echo "=== $(ts) activation done"
