#!/usr/bin/env bash
# Renders this session's 7 dated systemd user units into prepared-units/ and writes
# activation.sha256 over the scripts, session.env and units. Changes nothing outside this
# directory; arm.sh installs the units after owner approval. Run it again after editing
# session.env (it refuses once the units are installed).
#
# Times come from the PT schedule in common.sh (overridable in session.env) and are
# converted to UTC for DATE here, so DST never has to be worked out by hand.
set -euo pipefail
source "$(dirname "$0")/common.sh"

die() { echo "prepare: $1" >&2; exit 1; }

[[ "$DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || die "DATE '$DATE' is not YYYY-MM-DD"
case "$(basename "$D")" in
  spx-live-"$STAMP"-*) ;;
  *) die "session directory $(basename "$D") must be named spx-live-$STAMP-<sha7> (the check-in finds sessions by name)" ;;
esac
[[ ! "$DATE" < "$(TZ=America/Los_Angeles date +%F)" ]] || die "DATE $DATE is in the past"
"$PY" -c '
import datetime as dt, sys
from butterfly_guy.core.time_utils import is_trading_day, market_close_time
day = dt.date.fromisoformat(sys.argv[1])
sys.exit(0 if is_trading_day(day) and market_close_time(day) == dt.time(16) else 1)
' "$DATE" || die "$DATE is not a full trading day (holiday, weekend or early close)"
[ -z "$PRICING_ERROR" ] || die "$PRICING_ERROR"
[ -z "$OBSERVE_ERROR" ] || die "$OBSERVE_ERROR"
[ -z "$APPROVED_ACCOUNT_ERROR" ] || die "$APPROVED_ACCOUNT_ERROR"
[ -d "$REL/tools" ] || die "release snapshot $REL has no tools/"
docker image inspect "$CAND" >/dev/null 2>&1 || die "live image $CAND missing"
for t in $(unit_timers); do
  [ ! -e "$UNIT_DIR/$t" ] || die "$t is already installed; disarm.sh first"
done

preflight=$(pt_epoch "$PREFLIGHT_PT")
activate=$(pt_epoch "$ACTIVATE_PT")
preclose=$(pt_epoch "$PRECLOSE_CAPTURE_PT")
postclose=$(pt_epoch "$POSTCLOSE_CAPTURE_PT")
closeout=$(pt_epoch "$CLOSEOUT_PT")
after_close=$(( closeout + AFTER_CLOSE_DELAY_MIN * 60 ))
[ "$preflight" -lt "$activate" ] && [ "$activate" -lt "$preclose" ] \
  && [ "$preclose" -lt "$postclose" ] && [ "$postclose" -lt "$closeout" ] \
  || die "schedule out of order: preflight < activate < captures < close-out"
health_from=$(TZ=UTC date -d "@$activate" +%-H)
health_to=$(( $(TZ=UTC date -d "@$after_close" +%-H) + 2 ))
[ "$health_to" -le 23 ] || health_to=23

declare -A AT=(
  [preflight]=$preflight [activate]=$activate [preclose-capture]=$preclose
  [postclose-capture]=$postclose [closeout]=$closeout [after-close]=$after_close
)
declare -A EXEC=(
  [preflight]="ExecStart=$D/preflight.sh --early"
  [activate]="ExecStartPre=$D/preflight.sh
ExecStart=$D/activate.sh"
  [health]="ExecStart=$D/health.sh"
  [preclose-capture]="ExecStart=$D/capture.sh"
  [postclose-capture]="ExecStart=$D/capture.sh"
  [closeout]="ExecStart=$D/closeout.sh"
  [after-close]="ExecStart=$D/after-close.sh"
)

out="$D/prepared-units"
rm -rf "$out"
mkdir -m 700 "$out"
for k in "${UNIT_KINDS[@]}"; do
  u=$(unit_name "$k")
  if [ "$k" = health ]; then
    when="$DATE $health_from..$health_to:00/$HEALTH_EVERY_MIN:00 UTC"
  else
    when="$DATE $(utc_hm "${AT[$k]}"):00 UTC"
  fi
  cat >"$out/$u.timer" <<EOF
[Unit]
Description=Dated supervised SPX $DATE $k
[Timer]
OnCalendar=$when
AccuracySec=1s
RandomizedDelaySec=0
Persistent=false
Unit=$u.service
[Install]
WantedBy=timers.target
EOF
  cat >"$out/$u.service" <<EOF
[Unit]
Description=Supervised one-contract SPX $DATE $k
[Service]
Type=oneshot
WorkingDirectory=$D
UMask=0077
TimeoutStartSec=900
${EXEC[$k]}
EOF
done

# The session's window, for arm.sh's metrics: activation through 10 min after the audit.
printf '%s %s\n' "$activate" "$(( after_close + 600 ))" >"$out/window"

(
  cd "$D"
  files=(README.md notify.py session.env)
  for f in *.sh; do files+=("$f"); done
  for f in prepared-units/*; do files+=("$f"); done
  sha256sum "${files[@]}" >activation.sha256
)

echo "Prepared $LABEL $DATE ($(basename "$D")): image ${CAND:0:19}…, $ENTRIES, $EXITS"
for k in "${UNIT_KINDS[@]}"; do
  if [ "$k" = health ]; then
    printf '  %-18s every %s min, %02d:00-%02d:58 UTC\n' "$k" "$HEALTH_EVERY_MIN" "$health_from" "$health_to"
  else
    printf '  %-18s %s PT (%s UTC)\n' "$k" "$(pt_hm "${AT[$k]}")" "$(utc_hm "${AT[$k]}")"
  fi
done
echo "Next, with owner approval: ./arm.sh \"<approval text>\" installs and enables these timers."
