#!/usr/bin/env bash
# Disarms this session: disables and removes its dated units. Refuses between ACTIVATED and
# STOPPED, because the health and close-out timers are what manage a running live bot;
# FORCE=1 overrides (then watch the bot by hand). Never starts or stops a container.
set -uo pipefail
source "$(dirname "$0")/common.sh"
TIMERS=()
mapfile -t TIMERS < <(unit_timers)

if [ -e "$D/ACTIVATED" ] && [ ! -e "$D/STOPPED" ] && [ "${FORCE:-0}" != 1 ]; then
  echo "disarm: $LABEL $DATE is activated and not stopped; its health and close-out timers must keep running (FORCE=1 overrides)" >&2
  exit 1
fi
installed=0
for t in "${TIMERS[@]}"; do [ -e "$UNIT_DIR/$t" ] && installed=$((installed + 1)); done
act systemctl --user disable --now "${TIMERS[@]}" 2>/dev/null
for t in "${TIMERS[@]}"; do act rm -f "$UNIT_DIR/$t" "$UNIT_DIR/${t%.timer}.service"; done
act systemctl --user daemon-reload
left=0
if [ "$DRY_RUN" != 1 ]; then
  for t in "${TIMERS[@]}"; do [ -e "$UNIT_DIR/$t" ] && left=$((left + 1)); done
  echo "$(date -u +%FT%T.%6N+00:00) DISARM $LABEL $DATE (${installed} installed, ${left} left${FORCE:+, FORCE=$FORCE})" >>"$D/owner-approval.log"
  chmod 600 "$D/owner-approval.log"
fi
[ "$left" = 0 ] || { echo "disarm: $left timer(s) still installed" >&2; exit 1; }
arming_metrics 0
session_metrics
if [ "$installed" != 0 ]; then
  title="SPX Live"
  [ "$REHEARSAL" != 1 ] || title="SPX Rehearsal"
  printf -v message '🗓️ **%s — DISARMED**\n%s\n**Timers**  %s removed' \
    "$title" "$(date -d "$DATE" '+%a, %b %d, %Y')" "$installed"
  notify "$message" || true
fi
echo "disarmed $DATE ($installed timers removed)"
