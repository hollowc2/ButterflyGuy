#!/usr/bin/env bash
# Arms this session: installs and enables the 7 dated units from prepared-units/ after the
# owner approves, and records the approval and the result. Run it the evening before.
# Any timer that does not schedule rolls the whole arming back, so a session is never
# half armed. DRY_RUN=1 runs every check and prints what it would change.
#
#   ./arm.sh "Owner approved arming the Monday 2026-12-21 SPX live session ..."
set -uo pipefail
source "$(dirname "$0")/common.sh"
APPROVAL=${1:-}
ME=${USER:-$(id -un)}
TIMERS=()
mapfile -t TIMERS < <(unit_timers)

die() { echo "arm: $1" >&2; exit 1; }

[ -n "$APPROVAL" ] || die 'usage: ./arm.sh "<owner approval text>"'
[ -d "$D/prepared-units" ] || die "no prepared-units/; run prepare.sh first"
(cd "$D" && sha256sum --check --quiet activation.sha256) \
  || die "activation.sha256 does not verify; re-run prepare.sh after any edit"
[[ ! "$DATE" < "$(TZ=America/Los_Angeles date +%F)" ]] || die "DATE $DATE is in the past"
[ -z "$PRICING_ERROR$OBSERVE_ERROR$APPROVED_ACCOUNT_ERROR" ] \
  || die "$PRICING_ERROR$OBSERVE_ERROR$APPROVED_ACCOUNT_ERROR"
for t in "${TIMERS[@]}"; do
  [ -f "$D/prepared-units/$t" ] && [ -f "$D/prepared-units/${t%.timer}.service" ] \
    || die "prepared-units/ lacks $t or its service; re-run prepare.sh"
  [ ! -e "$UNIT_DIR/$t" ] || die "$t is already installed"
done
# Without lingering, user timers stop when the last login session ends.
[ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" = yes ] \
  || die "Linger is off for $ME; timers would not fire after logout (loginctl enable-linger)"
docker image inspect "$CAND" >/dev/null 2>&1 || die "live image $CAND missing"

rollback() {
  act systemctl --user disable --now "${TIMERS[@]}" >/dev/null 2>&1
  for t in "${TIMERS[@]}"; do act rm -f "$UNIT_DIR/$t" "$UNIT_DIR/${t%.timer}.service"; done
  act systemctl --user daemon-reload
}

if [ "$DRY_RUN" != 1 ]; then
  echo "$(date -u +%FT%T.%6N+00:00) ARM $LABEL $DATE release ${CAND:0:19}… ($ENTRIES, $EXITS, OBSERVE=$OBSERVE): $APPROVAL" >>"$D/owner-approval.log"
  chmod 600 "$D/owner-approval.log"
fi
act mkdir -p "$UNIT_DIR"
for t in "${TIMERS[@]}"; do
  act cp -p "$D/prepared-units/$t" "$D/prepared-units/${t%.timer}.service" "$UNIT_DIR/"
done
act systemctl --user daemon-reload
act systemctl --user enable --now "${TIMERS[@]}"
if [ "$DRY_RUN" = 1 ]; then
  echo "DRY_RUN: checks passed; nothing installed"
  exit 0
fi

declare -A NEXT
bad=""
for t in "${TIMERS[@]}"; do
  enabled=$(systemctl --user is-enabled "$t" 2>/dev/null)
  active=$(systemctl --user is-active "$t" 2>/dev/null)
  NEXT[$t]=$(systemctl --user show "$t" -p NextElapseUSecRealtime --value 2>/dev/null)
  if [ "$enabled" != enabled ] || [ "$active" != active ] || [ -z "${NEXT[$t]}" ]; then
    bad="${bad:+$bad; }$t enabled=$enabled active=$active next=${NEXT[$t]:-none}"
  fi
done
if [ -n "$bad" ]; then
  rollback
  echo "$(date -u +%FT%T.%6N+00:00) ARM FAILED and rolled back: $bad" >>"$D/owner-approval.log"
  notify_critical "🛑 $LABEL $DATE arming FAILED and was rolled back: $bad" || true
  die "a timer did not schedule ($bad); rolled back, nothing armed"
fi

pairs=()
for t in "${TIMERS[@]}"; do pairs+=("$t=${NEXT[$t]}"); done
"$PY" - "$D/arming-result.json" "$DATE" "$CAND" "$LIVE_C" "$D/disarm.sh" "${pairs[@]}" <<'PY'
import datetime as dt, json, sys
out, date, image, container, disarm, *pairs = sys.argv[1:]
json.dump({
    "armed_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
    "session_date": date,
    "image": image,
    "cash_container": container,
    "next_elapse": dict(pair.split("=", 1) for pair in pairs),
    "disarm_argv": [disarm],
}, open(out, "w"), indent=2)
PY
arming_metrics 1
session_metrics
title="SPX Live"
[ "$REHEARSAL" != 1 ] || title="SPX Rehearsal"
if [ "$OBSERVE" = 1 ]; then
  mode="**Mode**  Observe · Entries blocked"
else
  entry_label=${ENTRY_PRICING//_/-}
  exit_label=${EXIT_PRICING//_/-}
  mode="**Pricing**  Entry ${entry_label^} · Exit ${exit_label^}"
fi
printf -v message '✅ **%s — ARMED**\n%s\n**Schedule**  %s–%s PT\n%s\n**Timers**  %s/%s enabled\n**Image**  `%s`' \
  "$title" "$(date -d "$DATE" '+%a, %b %d, %Y')" "$ACTIVATE_PT" "$CLOSEOUT_PT" "$mode" \
  "${#TIMERS[@]}" "${#TIMERS[@]}" "${CAND:7:12}"
notify "$message" || true

echo "armed $DATE: ${#TIMERS[@]} timers enabled"
for t in "${TIMERS[@]}"; do printf '  %-40s %s\n' "$t" "${NEXT[$t]}"; done
