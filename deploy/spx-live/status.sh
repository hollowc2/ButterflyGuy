#!/usr/bin/env bash
# One-screen, read-only status of this session: settings, checksum, each dated timer,
# lifecycle markers, containers and the last health problem. Exit 0 when the session is
# armed or has run cleanly so far, 1 when something needs attention.
set -uo pipefail
source "$(dirname "$0")/common.sh"
problems=()

echo "$LABEL $DATE  ($(basename "$D"))"
echo "  image ${CAND:0:19}…  $ENTRIES, $EXITS, OBSERVE=$OBSERVE, close-out $CLOSEOUT_PT PT"
if [ ! -f "$D/activation.sha256" ]; then
  echo "  checksum: none (run prepare.sh)"; problems+=("not prepared")
elif (cd "$D" && sha256sum --check --quiet activation.sha256 >/dev/null 2>&1); then
  echo "  checksum: OK"
else
  echo "  checksum: FAILED (files changed since prepare.sh)"; problems+=("checksum")
fi
[ -z "$PRICING_ERROR$OBSERVE_ERROR$APPROVED_ACCOUNT_ERROR" ] \
  || problems+=("$PRICING_ERROR$OBSERVE_ERROR$APPROVED_ACCOUNT_ERROR")

echo "Timers:"
for t in $(unit_timers); do
  if [ ! -e "$UNIT_DIR/$t" ]; then
    printf '  %-40s NOT INSTALLED\n' "$t"; problems+=("$t not installed"); continue
  fi
  enabled=$(systemctl --user is-enabled "$t" 2>/dev/null)
  active=$(systemctl --user is-active "$t" 2>/dev/null)
  next=$(systemctl --user show "$t" -p NextElapseUSecRealtime --value 2>/dev/null)
  last=$(systemctl --user show "${t%.timer}.service" -p Result --value 2>/dev/null)
  printf '  %-40s %-8s %-8s next=%-28s last=%s\n' "$t" "$enabled" "$active" "${next:-none}" "${last:-?}"
  [ "$enabled" = enabled ] || problems+=("$t $enabled")
  [ "$last" = success ] || [ -z "$last" ] || problems+=("${t%.timer}.service $last")
done

echo "Markers:"
for m in ACTIVATED REFUSED VERIFIED VERIFY_FAILED ENTRY_HALT_FAILED STOPPED; do
  [ -e "$D/$m" ] && printf '  %-18s %s PT\n' "$m" "$(TZ=America/Los_Angeles date -r "$D/$m" '+%F %H:%M')"
done
for m in REFUSED VERIFY_FAILED ENTRY_HALT_FAILED; do [ -e "$D/$m" ] && problems+=("$m"); done
last_health=$(cat "$D/health.state" 2>/dev/null)
[ -z "$last_health" ] || { echo "  last health problem: $last_health"; problems+=("health"); }
echo "Containers: paper=$(running "$PAPER_C" || echo '?') live=$(running "$LIVE_C" || echo '?')"

if [ "${#problems[@]}" = 0 ]; then
  echo "Status: OK"
  exit 0
fi
printf 'Status: ATTENTION: %s\n' "$(IFS=';'; echo "${problems[*]}")"
exit 1
