# Shared settings and helpers for a concurrent SPX live (or rehearsal) session. Sourced.
#
# v2 of the live-test scripts: the live bot is its own container (butterfly_spx_live_app,
# compose project butterfly-spx-live) beside paper. Nothing here creates, recreates,
# restarts or stops butterfly_spx_app; every script proves paper is untouched.
# docs/operations/concurrent-paper-live-spx-design.md §10.
#
# Per-session values live in session.env next to the scripts (see session.env.example).
# DRY_RUN=1 runs every read and gate but only prints the commands that change anything.

D=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
source "$D/session.env"

: "${DATE:?set DATE in session.env}" "${REL:?set REL in session.env}" "${CAND:?set CAND in session.env}"
REHEARSAL=${REHEARSAL:-0}
DRY_RUN=${DRY_RUN:-0}
ROOT=${ROOT:-/opt/butterflyguy}
INFRA=${INFRA:-$ROOT/infra}
DATA=${DATA:-$ROOT/data}
PY=${PY:-$ROOT/.venv/bin/python}
WAIT_SECONDS=${WAIT_SECONDS:-120}
# The close-out timer's time. prepare.sh schedules it; activation quotes it.
CLOSEOUT_PT=${CLOSEOUT_PT:-13:45}
# The rest of the session schedule (America/Los_Angeles); prepare.sh renders the dated
# units from these, so DST is handled there and never typed in by hand.
PREFLIGHT_PT=${PREFLIGHT_PT:-06:20}
ACTIVATE_PT=${ACTIVATE_PT:-06:35}
PRECLOSE_CAPTURE_PT=${PRECLOSE_CAPTURE_PT:-12:55}
POSTCLOSE_CAPTURE_PT=${POSTCLOSE_CAPTURE_PT:-13:10}
AFTER_CLOSE_DELAY_MIN=${AFTER_CLOSE_DELAY_MIN:-5}
HEALTH_EVERY_MIN=${HEALTH_EVERY_MIN:-2}
# One timer per kind, named spx-live-<kind>-<YYYYMMDD>.
UNIT_KINDS=(preflight activate health preclose-capture postclose-capture closeout after-close)
STAMP=${DATE//-/}
UNIT_DIR=${UNIT_DIR:-$HOME/.config/systemd/user}
# Prometheus node-exporter textfile directory. Missing means metrics are off.
TEXTFILE_DIR=${TEXTFILE_DIR:-$ROOT/state/metrics}
LIVE_PORT=8002
PAPER_C=butterfly_spx_app
PAPER_DB=butterfly_guy
LIVE_C=butterfly_spx_live_app
CONTAINER_UID=${CONTAINER_UID:-1001}
# A path, not a secret: the host directory every token consumer binds.
TOKEN_DIR=${TOKEN_DIR:-$(sed -n 's/^SCHWAB_GATEWAY_TOKEN_DIR=//p' "$INFRA/.env" | tr -d '"')}

COMPOSE_FILES=(-f "$REL/infra/docker-compose.spx-live.yml")
if [ "$REHEARSAL" = 1 ]; then
  LABEL="SPX live REHEARSAL (paper mode)"
  LIVE_DB=butterfly_guy_spx_live_rehearsal
  CHAINS=chains-live-rehearsal
  CHECK_ARGS=(--allow-paper-trades)
  COMPOSE_FILES+=(-f "$REL/infra/docker-compose.spx-live-rehearsal.yml")
  EXPECT_ENV=(
    BUTTERFLY_INSTANCE_ROLE=live_rehearsal
    "DATABASE__NAME=$LIVE_DB"
    EXECUTION__PAPER_TRADING=true
    ALLOW_LIVE_TRADING=false
    EXECUTION__ALLOW_LIVE_TRADING=false
  )
  FORBID_ENV=(EXECUTION__LIVE_TEST_DATE LIVE_ACCOUNT_ALLOCATION LIVE_MAX_ACCOUNT_DAILY_LOSS)
else
  LABEL="SPX live"
  LIVE_DB=butterfly_guy_spx_live
  CHAINS=chains-live
  CHECK_ARGS=()
  # Exactly the replace-paper pilot's limits; order pricing is set below.
  EXPECT_ENV=(
    BUTTERFLY_INSTANCE_ROLE=live
    "DATABASE__NAME=$LIVE_DB"
    EXECUTION__PAPER_TRADING=false
    "EXECUTION__LIVE_TEST_DATE=$DATE"
    EXECUTION__LIVE_TEST_MAX_DEBIT=4.0
    EXECUTION__RECORD_LIVE_EXECUTION=true
    EXECUTION__LIVE_TEST_QUOTE_MAX_AGE_SECONDS=10
    RISK__MAX_POSITION_SIZE=1
    RISK__MAX_TRADES_PER_DAY=1
    LIVE_ACCOUNT_ALLOCATION=20000
    LIVE_MAX_ACCOUNT_DAILY_LOSS=500
    SCHWAB_ACCESS_MODE=direct
  )
  FORBID_ENV=()
fi

# Live order pricing for this session. Live sessions default to the mid walk on both sides
# (owner, 2026-12-05: docs/research/entry-mid-walk-plan.md): EXIT_PRICING=mid_walk adds
# infra/docker-compose.spx-live-mid-walk.yml, ENTRY_PRICING=mid_walk adds
# infra/docker-compose.spx-live-entry-mid-walk.yml, and verification requires each rule.
# EXIT_PRICING=bid_ladder / ENTRY_PRICING=ask revert to the image defaults, which
# verification then requires unset. A rehearsal runs the image defaults only. Anything else
# sets PRICING_ERROR and activation aborts.
PRICING_ERROR=""
if [ "$REHEARSAL" = 1 ]; then
  EXIT_PRICING=${EXIT_PRICING:-bid_ladder}
  ENTRY_PRICING=${ENTRY_PRICING:-ask}
else
  EXIT_PRICING=${EXIT_PRICING:-mid_walk}
  ENTRY_PRICING=${ENTRY_PRICING:-mid_walk}
fi
case "$EXIT_PRICING" in
  bid_ladder)
    FORBID_ENV+=(EXECUTION__EXIT_PRICING)
    EXITS="bid-ladder exits"
    ;;
  mid_walk)
    if [ "$REHEARSAL" = 1 ]; then
      PRICING_ERROR="EXIT_PRICING=mid_walk is for live sessions, not a rehearsal"
    else
      COMPOSE_FILES+=(-f "$REL/infra/docker-compose.spx-live-mid-walk.yml")
      EXPECT_ENV+=(EXECUTION__EXIT_PRICING=mid_walk)
      EXITS="mid_walk exits"
    fi
    ;;
  *) PRICING_ERROR="unknown EXIT_PRICING '$EXIT_PRICING' (mid_walk or bid_ladder)" ;;
esac
case "$ENTRY_PRICING" in
  ask)
    FORBID_ENV+=(EXECUTION__ENTRY_PRICING)
    ENTRIES="ask entries"
    ;;
  mid_walk)
    if [ "$REHEARSAL" = 1 ]; then
      PRICING_ERROR="ENTRY_PRICING=mid_walk is for live sessions, not a rehearsal"
    else
      COMPOSE_FILES+=(-f "$REL/infra/docker-compose.spx-live-entry-mid-walk.yml")
      EXPECT_ENV+=(EXECUTION__ENTRY_PRICING=mid_walk)
      ENTRIES="mid_walk entries"
    fi
    ;;
  *) PRICING_ERROR="unknown ENTRY_PRICING '$ENTRY_PRICING' (mid_walk or ask)" ;;
esac

# OBSERVE=1: the real live bot with every entry blocked (infra/docker-compose.spx-live-observe.yml
# pins its live-test date to a day that is never a session), so verification requires that
# date instead of today's. A container that could still enter fails verification and stops.
OBSERVE=${OBSERVE:-0}
OBSERVE_DATE=2000-01-01
OBSERVE_ERROR=""
if [ "$OBSERVE" = 1 ]; then
  if [ "$REHEARSAL" = 1 ]; then
    OBSERVE_ERROR="OBSERVE=1 is for the live container, not a rehearsal"
  else
    LABEL="SPX live OBSERVE (no orders)"
    COMPOSE_FILES+=(-f "$REL/infra/docker-compose.spx-live-observe.yml")
    for i in "${!EXPECT_ENV[@]}"; do
      [ "${EXPECT_ENV[$i]}" = "EXECUTION__LIVE_TEST_DATE=$DATE" ] \
        && EXPECT_ENV[$i]="EXECUTION__LIVE_TEST_DATE=$OBSERVE_DATE"
    done
  fi
fi

# Optional independent approved-account salted digest file (Finding 08).
# When present on live sessions, activation verifies host digest == broker_flat digest
# == live container resolved digest, and mounts it read-only into app_spx_live.
APPROVED_ACCOUNT_FILE=${APPROVED_ACCOUNT_FILE:-$ROOT/live-approved-account.sha256}
REQUIRE_APPROVED_ACCOUNT=${REQUIRE_APPROVED_ACCOUNT:-0}
APPROVED_ACCOUNT_ERROR=""
APPROVED_ACCOUNT_DIGEST=""
if [ "$REHEARSAL" != 1 ]; then
  if [ -f "$APPROVED_ACCOUNT_FILE" ]; then
    APPROVED_ACCOUNT_DIGEST=$(grep -v '^[[:space:]]*$' "$APPROVED_ACCOUNT_FILE" 2>/dev/null | head -n1 | tr -d '[:space:]' || true)
    line_count=$(grep -cv '^[[:space:]]*$' "$APPROVED_ACCOUNT_FILE" 2>/dev/null || echo 0)
    if [ "$line_count" != 1 ] || ! [[ "$APPROVED_ACCOUNT_DIGEST" =~ ^[0-9a-f]{16,}:[0-9a-f]{64}$ ]]; then
      APPROVED_ACCOUNT_ERROR="approved account digest file $APPROVED_ACCOUNT_FILE is invalid"
      APPROVED_ACCOUNT_DIGEST=""
    else
      COMPOSE_FILES+=(-f "$REL/infra/docker-compose.spx-live-approved-account.yml")
      EXPECT_ENV+=(LIVE_APPROVED_ACCOUNT_DIGEST_PATH=/run/butterfly/live-approved-account.sha256)
    fi
  elif [ "$REQUIRE_APPROVED_ACCOUNT" = 1 ]; then
    APPROVED_ACCOUNT_ERROR="approved account digest file $APPROVED_ACCOUNT_FILE missing"
  fi
fi

# Who this session's live bot is: a guarded stop halts and drains entries for $DATE in
# $LIVE_DB, which protects only the container that enters for exactly that session.
IDENTITY_ENV=()
for kv in "${EXPECT_ENV[@]}"; do
  case "${kv%%=*}" in
    BUTTERFLY_INSTANCE_ROLE | DATABASE__NAME | EXECUTION__PAPER_TRADING | EXECUTION__LIVE_TEST_DATE)
      IDENTITY_ENV+=("$kv") ;;
  esac
done

# Set only by check_live_session, never inherited from the caller's environment.
LIVE_ID=""
STOP_FAIL=""

ts() { date -u +%FT%TZ; }

pt_epoch() { date -d "TZ=\"America/Los_Angeles\" $DATE $1" +%s; }  # HH:MM PT on DATE
utc_hm() { TZ=UTC date -d "@$1" +%H:%M; }
pt_hm() { TZ=America/Los_Angeles date -d "@$1" +%H:%M; }
unit_name() { echo "spx-live-$1-$STAMP"; }
unit_timers() { local k; for k in "${UNIT_KINDS[@]}"; do echo "$(unit_name "$k").timer"; done; }

write_metrics() {
  # Atomically replaces $TEXTFILE_DIR/<$1>.prom with stdin. Best effort: metrics never fail
  # a session script, and a missing directory (metrics not deployed) skips silently.
  local tmp
  if [ "$DRY_RUN" = 1 ] || [ ! -d "$TEXTFILE_DIR" ]; then cat >/dev/null; return 0; fi
  tmp=$(mktemp "$TEXTFILE_DIR/.$1.XXXXXX" 2>/dev/null) || { cat >/dev/null; return 0; }
  if cat >"$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$TEXTFILE_DIR/$1.prom"; then
    return 0
  fi
  rm -f "$tmp"
  return 0
}

session_metrics() {
  # The session's lifecycle markers as gauges, for the Today dashboard and the
  # "armed but never activated" alert. Reads marker files only.
  local m l="session_date=\"$DATE\""
  {
    echo "# HELP butterfly_spx_live_marker 1 when the session's lifecycle marker file exists."
    echo "# TYPE butterfly_spx_live_marker gauge"
    for m in ACTIVATED REFUSED VERIFIED VERIFY_FAILED ENTRY_HALT_FAILED STOPPED; do
      echo "butterfly_spx_live_marker{$l,marker=\"${m,,}\"} $([ -e "$D/$m" ] && echo 1 || echo 0)"
    done
    echo "# HELP butterfly_spx_live_session_info The session's settings from session.env."
    echo "# TYPE butterfly_spx_live_session_info gauge"
    echo "butterfly_spx_live_session_info{$l,label=\"$LABEL\",release=\"${CAND:7:12}\",observe=\"$OBSERVE\",rehearsal=\"$REHEARSAL\",entry_pricing=\"$ENTRY_PRICING\",exit_pricing=\"$EXIT_PRICING\",closeout_pt=\"$CLOSEOUT_PT\"} 1"
  } | write_metrics "spx_live_${STAMP}_markers"
}

open_log() {
  # Dry runs print to the terminal; real runs append to the session log.
  [ "$DRY_RUN" = 1 ] || exec >>"$D/$1.log" 2>&1
}

act() {
  # Runs a command that changes something; a dry run prints it instead. Compose calls
  # print their exact docker command line.
  if [ "$DRY_RUN" != 1 ]; then
    "$@"
    return
  fi
  case "$1" in
    compose | db_tool) PRINT_ONLY=1 "$@" ;;
    *) echo "DRY_RUN: $*" ;;
  esac
}

notify() {
  if act "$PY" "$D/notify.py" "$@"; then
    return 0
  fi
  echo "$(ts) notify failed"
  return 1
}

notify_error() { notify "$1" --error; }
notify_critical() { notify "$1" --critical; }

compose() {
  local extra_env=()
  [ -n "$APPROVED_ACCOUNT_DIGEST" ] && extra_env+=("APPROVED_ACCOUNT_FILE=$APPROVED_ACCOUNT_FILE")
  local cmd=(env "SPX_LIVE_IMAGE=$CAND" "SPX_LIVE_TEST_DATE=$DATE" "${extra_env[@]}"
    docker compose --project-directory "$INFRA" "${COMPOSE_FILES[@]}" "$@")
  if [ "${PRINT_ONLY:-0}" = 1 ]; then
    echo "DRY_RUN: ${cmd[*]}"
  else
    "${cmd[@]}"
  fi
}

db_tool() {
  local sub=$1
  shift
  compose --profile tools run --rm -T spx_live_db_tool \
    python -m butterfly_guy.scripts.spx_live_db "$sub" --db "$LIVE_DB" "$@"
}

running() {
  # Prints 1 or 0. Prints nothing and fails when Docker cannot be asked: unknown is
  # neither running nor stopped.
  local names
  names=$(docker ps --filter "name=^$1\$" --filter status=running --format '{{.Names}}') || return 1
  if [ -n "$names" ]; then wc -l <<<"$names" | tr -d ' '; else echo 0; fi
}

container_env() { docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1"; }

paper_fingerprint() {
  docker inspect -f '{{.Id}} {{.Image}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Running}}' "$PAPER_C"
}

paper_is_paper() {
  local env
  env=$(container_env "$PAPER_C") || return 1
  grep -qx "DATABASE__NAME=$PAPER_DB" <<<"$env" && ! grep -qx "EXECUTION__PAPER_TRADING=false" <<<"$env"
}

token_match() {
  # Same inode and digest on the host and inside container $1. Compared silently; the
  # token document is never printed or copied. One retry rides out a concurrent refresh.
  local host inside attempt
  for attempt in 1 2; do
    host="$(stat -c %i "$TOKEN_DIR/tokens.json") $(sha256sum <"$TOKEN_DIR/tokens.json" | cut -d' ' -f1)"
    inside=$(docker exec "$1" sh -c 'echo "$(stat -c %i "$SCHWAB_TOKEN_PATH") $(sha256sum <"$SCHWAB_TOKEN_PATH" | cut -d" " -f1)"')
    [ "$host" = "$inside" ] && return 0
    [ "$attempt" = 1 ] && sleep 2
  done
  return 1
}

broker_flat() {
  # Read-only and account-wide (SPX, NDX, XSP), so the paper container is a valid host.
  docker exec -i "$PAPER_C" python - "$@" <"$REL/tools/deploy_broker_flat_check.py"
}

halt_entries() {
  # Halt new entries (the risk gate's halted flag; exits are unaffected) and drain any
  # entry already admitted, so no entry can start after the flatness reads that follow.
  # Sets HALT_NOTE; returns halt-entries' status: 0 drained, 3 an admitted entry did not
  # finish (it may be filling), anything else the halt itself failed.
  act db_tool halt-entries --date "$DATE"
  local rc=$?
  case "$rc" in
    0) HALT_NOTE="new entries halted" ;;
    3) HALT_NOTE="new entries halted, but an admitted entry did not finish; it may be filling" ;;
    *) HALT_NOTE="entry halt FAILED, new entries may still be ENABLED" ;;
  esac
  echo "$(ts) $HALT_NOTE"
  return "$rc"
}

check_live_session() {
  # Guarded stops only: is the running live container this session's bot (role, DB, mode
  # and live-test date from session.env)? Sets LIVE_ID to the container checked; on a
  # mismatch or an unreadable container sets SESSION_MISMATCH and returns 1.
  local out env kv today
  LIVE_ID=""
  SESSION_MISMATCH=""
  if ! out=$(docker inspect -f '{{.Id}}{{println}}{{range .Config.Env}}{{println .}}{{end}}' "$LIVE_C" 2>/dev/null) \
    || [ -z "$(head -n1 <<<"$out")" ]; then
    SESSION_MISMATCH="could not read the live container's identity"
    return 1
  fi
  LIVE_ID=$(head -n1 <<<"$out")
  env=$(tail -n +2 <<<"$out")
  for kv in "${IDENTITY_ENV[@]}"; do
    grep -qxF "$kv" <<<"$env" || {
      SESSION_MISMATCH="the running live container is not this session's: it lacks $kv"
      return 1
    }
  done
  # A rehearsal has no live-test date; it enters on the current session (UTC, as activation).
  today=$(date -u +%F)
  if [ "$REHEARSAL" = 1 ] && [ "$today" != "$DATE" ]; then
    SESSION_MISMATCH="the running rehearsal enters on $today, not this session's $DATE"
    return 1
  fi
}

same_live_container() {
  # The container check_live_session verified is still the one running.
  [ -n "${LIVE_ID:-}" ] && [ "$(docker inspect -f '{{.Id}}' "$LIVE_C" 2>/dev/null)" = "$LIVE_ID" ]
}

live_flat_for_stop() {
  # 0 flat; 3 read fine but not flat (a position, an active order or an open trade);
  # 1 a check could not read or classify its state. Both checks exit 3 when not flat.
  # Schwab can still list expired 0DTE legs after the session ends.
  local rc
  broker_flat --ignore-expired
  rc=$?
  if [ "$rc" != 0 ]; then
    [ "$rc" = 3 ] && echo "$(ts) broker is not flat" && return 3
    echo "$(ts) broker flatness check FAILED (exit $rc)"
    return 1
  fi
  db_tool check "${CHECK_ARGS[@]}"
  rc=$?
  if [ "$rc" != 0 ]; then
    [ "$rc" = 3 ] && echo "$(ts) $LIVE_DB is not flat" && return 3
    echo "$(ts) $LIVE_DB flatness check FAILED (exit $rc)"
    return 1
  fi
}

verify_live() {
  # Prints the first failed check, nothing when the live container is healthy.
  local p0=$1 env logs mount errs k kv
  [ "$(docker inspect -f '{{.Image}}' "$LIVE_C" 2>/dev/null)" = "$CAND" ] || { echo "live image is not $CAND"; return; }
  [ "$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "$LIVE_C")" = "true 0" ] || { echo "live container is not running cleanly"; return; }
  env=$(container_env "$LIVE_C")
  for kv in "${EXPECT_ENV[@]}"; do
    grep -qxF "$kv" <<<"$env" || { echo "live env lacks $kv"; return; }
  done
  for k in "${FORBID_ENV[@]}"; do
    grep -q "^$k=" <<<"$env" && { echo "live env must not set $k"; return; }
  done
  mount=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/data/chains"}}{{.Source}}{{end}}{{end}}' "$LIVE_C")
  [ "$mount" = "$DATA/$CHAINS" ] || { echo "chain journal mount is '$mount', not $DATA/$CHAINS"; return; }
  token_match "$LIVE_C" || { echo "token file differs between host and live container"; return; }
  logs=$(docker logs "$LIVE_C" 2>&1)
  grep -q '"live_trading_starting"' <<<"$logs" || { echo "no live_trading_starting log"; return; }
  if [ -n "$APPROVED_ACCOUNT_DIGEST" ]; then
    grep -q '"approved_account_verified"' <<<"$logs" || { echo "no approved_account_verified log"; return; }
    grep -qF "$APPROVED_ACCOUNT_DIGEST" <<<"$logs" || { echo "live container approved account digest mismatch"; return; }
  fi
  errs=$(grep -E '"level": "(error|critical)"|Traceback' <<<"$logs" | head -3)
  [ -z "$errs" ] || { echo "errors at startup: $errs"; return; }
  curl -sf "http://127.0.0.1:$LIVE_PORT/health" >/dev/null || { echo "metrics port $LIVE_PORT not answering"; return; }
  # /health answers before the DB, startup reconcile and recovery; /ready only after them.
  curl -sf --max-time 5 "http://127.0.0.1:$LIVE_PORT/ready" >/dev/null || {
    echo "live bot not ready: $(curl -sS --max-time 5 "http://127.0.0.1:$LIVE_PORT/ready" 2>&1 | head -c 200)"
    return
  }
  [ "$(running "$PAPER_C")" = 1 ] && [ "$(running "$LIVE_C")" = 1 ] \
    || { echo "container count paper=$(running "$PAPER_C") live=$(running "$LIVE_C")"; return; }
  [ "$(paper_fingerprint)" = "$p0" ] || { echo "PAPER CONTAINER CHANGED"; return; }
}

export_evidence() {
  # report_spx_live_test.py runs inside the live container, so it reads the live DB only.
  # docker cp cannot read the container's tmpfs /tmp, so stream it out with tar.
  # The exporter refuses existing output directories. Keep every capture in a new
  # workspace, including repeated captures before the final close-out.
  local workspace
  workspace=$(docker exec "$LIVE_C" mktemp -d /tmp/spx-live-evidence.XXXXXXXX) || return 1
  docker exec -i "$LIVE_C" python - --date "$DATE" --out-dir "$workspace/export" \
    <"$REL/tools/report_spx_live_test.py" \
    && docker exec "$LIVE_C" tar -C "$workspace/export" -cf - . | tar -C "$1" -xf -
}

save_logs() { docker logs "$LIVE_C" >"$1/container.log" 2>&1; }

rate_limited_count() {
  # Schwab 429s logged by a container since the session date's UTC midnight (logs are UTC).
  docker logs --since "${DATE}T00:00:00Z" "$1" 2>&1 | grep -c '"rate_limited"' || true
}

paired_report() {
  # Read-only on both databases; see butterfly_guy.reports.spx_paired.
  compose --profile tools run --rm -T spx_live_db_tool \
    python -m butterfly_guy.scripts.spx_live_db compare --date "$DATE" --live-db "$LIVE_DB" \
    --paper-rate-limited "$(rate_limited_count "$PAPER_C")" \
    --live-rate-limited "$(rate_limited_count "$LIVE_C")" \
    >"$1/paired-report.md"
}

stop_live() {
  # The v2 rollback: stop (never rm) the live container so its logs survive; never paper.
  # STOPPED tells health.sh the stop was deliberate, so it is written only once the
  # container is confirmed down; a failed stop leaves health monitoring on (STOP_FAIL says
  # why). With an id (a guarded stop passes the one check_live_session verified and
  # drained) it stops exactly that container: a replacement under the same name is never
  # touched, and one found running fails the stop. With no id (FORCE=1, the activation
  # rollback) it stops the compose service.
  local id=${1:-}
  STOP_FAIL=""
  if [ -n "$id" ]; then
    echo "$(ts) stopping $LIVE_C ($id)"
    act docker stop "$id" || { STOP_FAIL="docker stop failed"; return 1; }
    [ "$DRY_RUN" = 1 ] || [ "$(docker inspect -f '{{.State.Running}}' "$id" 2>/dev/null)" = false ] \
      || { STOP_FAIL="the verified container is still running"; return 1; }
    if [ "$DRY_RUN" != 1 ]; then
      case "$(running "$LIVE_C")" in
        0) ;;
        1) STOP_FAIL="a different container now runs as $LIVE_C (left untouched; its entries were not drained)"
           echo "$(ts) $STOP_FAIL"; return 1 ;;
        *) STOP_FAIL="Docker could not confirm that nothing else runs as $LIVE_C"
           echo "$(ts) $STOP_FAIL"; return 1 ;;
      esac
    fi
  else
    echo "$(ts) stopping $LIVE_C"
    act compose stop app_spx_live
    [ "$DRY_RUN" = 1 ] || [ "$(running "$LIVE_C")" = 0 ] || return 1
  fi
  act touch "$D/STOPPED"
}

arming_metrics() {
  # $1 = 1 armed, 0 disarmed. The session window (from prepare.sh) bounds the dead-man
  # alerts: no health heartbeat, or no activation, while the session should be running.
  local start end l="session_date=\"$DATE\""
  read -r start end <"$D/prepared-units/window" 2>/dev/null || return 0
  {
    echo "# HELP butterfly_spx_live_session_timers_armed Dated session timers installed by arm.sh (0 after disarm)."
    echo "# TYPE butterfly_spx_live_session_timers_armed gauge"
    echo "butterfly_spx_live_session_timers_armed{$l} $([ "$1" = 1 ] && echo "${#UNIT_KINDS[@]}" || echo 0)"
    echo "# HELP butterfly_spx_live_session_window_start_seconds Scheduled activation time."
    echo "# TYPE butterfly_spx_live_session_window_start_seconds gauge"
    echo "butterfly_spx_live_session_window_start_seconds{$l} $start"
    echo "# HELP butterfly_spx_live_session_window_end_seconds Ten minutes after the after-close audit."
    echo "# TYPE butterfly_spx_live_session_window_end_seconds gauge"
    echo "butterfly_spx_live_session_window_end_seconds{$l} $end"
  } | write_metrics "spx_live_${STAMP}_arming"
}

health_metrics() {
  # $1 = health.sh's exit status. The heartbeat feeds the dead-man alert: a session window
  # with no recent health run means nothing is watching the live bot.
  local l="session_date=\"$DATE\""
  {
    echo "# HELP butterfly_spx_live_health_last_run_timestamp_seconds Last health.sh run, any outcome."
    echo "# TYPE butterfly_spx_live_health_last_run_timestamp_seconds gauge"
    echo "butterfly_spx_live_health_last_run_timestamp_seconds{$l} $(date +%s)"
    echo "# HELP butterfly_spx_live_health_last_exit_code health.sh exit status (0 healthy or outside the session)."
    echo "# TYPE butterfly_spx_live_health_last_exit_code gauge"
    echo "butterfly_spx_live_health_last_exit_code{$l} $1"
  } | write_metrics "spx_live_${STAMP}_health"
}
