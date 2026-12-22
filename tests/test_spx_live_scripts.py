"""v2 pilot scripts: start/stop only the live container and never change paper.

A fake `docker` on PATH replays container state from a JSON file and records every call,
so the scripts run end to end with no Docker, Schwab or database.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SCRIPTS = Path("deploy/spx-live")
TODAY = dt.datetime.now(dt.timezone.utc).date().isoformat()
CAND = "sha256:" + "c" * 64
PAPER_FINGERPRINT = "paperid sha256:paper 2026-11-17T00:36:51Z 0 true"
# A live session's default order pricing (owner, 2026-12-05), then the pilot's limits.
LIVE_PRICING = ["EXECUTION__ENTRY_PRICING=mid_walk", "EXECUTION__EXIT_PRICING=mid_walk"]
LIVE_LIMITS = [
    *LIVE_PRICING,
    "BUTTERFLY_INSTANCE_ROLE=live",
    "DATABASE__NAME=butterfly_guy_spx_live",
    "EXECUTION__PAPER_TRADING=false",
    f"EXECUTION__LIVE_TEST_DATE={TODAY}",
    "EXECUTION__LIVE_TEST_MAX_DEBIT=4.0",
    "EXECUTION__RECORD_LIVE_EXECUTION=true",
    "EXECUTION__LIVE_TEST_QUOTE_MAX_AGE_SECONDS=10",
    "RISK__MAX_POSITION_SIZE=1",
    "RISK__MAX_TRADES_PER_DAY=1",
    "LIVE_ACCOUNT_ALLOCATION=20000",
    "LIVE_MAX_ACCOUNT_DAILY_LOSS=500",
    "SCHWAB_ACCESS_MODE=direct",
]

FAKE_DOCKER = r'''
import io, json, os, sys, tarfile, hashlib, pathlib, tempfile
state_path = os.environ["FAKE_DOCKER_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_CALLS"], "a") as f:
    f.write(json.dumps(args) + "\n")

def save():
    json.dump(state, open(state_path, "w"))

def token():
    path = os.environ["FAKE_TOKEN"]
    return f"{os.stat(path).st_ino} {hashlib.sha256(open(path, 'rb').read()).hexdigest()}"

def by_id(container_id):
    """The container name a current container id belongs to, or None (removed/replaced)."""
    ids = {state.get("ids", {}).get(n, n + "-id"): n for n in state["running"]}
    return ids.get(container_id)

cmd = args[0]
if cmd == "ps":
    if state.get("ps_rc", 0):
        sys.exit(state["ps_rc"])  # the daemon is unreachable: no output at all
    name = args[args.index("--filter") + 1].split("^", 1)[1].rstrip("$")
    if state["running"].get(name):
        print(name)
elif cmd == "stop":
    if state.get("stop_rc", 0):
        sys.exit(state["stop_rc"])
    name = by_id(args[1])
    if name is None:
        print(f"Error: No such container: {args[1]}", file=sys.stderr)
        sys.exit(1)
    state["running"][name] = False
    state.update(state.pop("after_stop", {}))  # e.g. a replacement starts under the name
    save()
    print(args[1])
elif cmd == "inspect":
    fmt, name = args[2], args[3]
    if fmt == "{{.State.Running}}":
        name = by_id(name) or name
        if name not in state["running"]:
            sys.exit(1)
        print("true" if state["running"][name] else "false")
    elif "Config.Env" in fmt:
        if "{{.Id}}" in fmt:
            print(state.get("ids", {}).get(name, name + "-id"))
        print("\n".join(state["env"][name]))
    elif fmt == "{{.Id}}":
        print(state.get("ids", {}).get(name, name + "-id"))
    elif "{{.Id}}" in fmt:
        print(state["fingerprint"][name])
    elif fmt == "{{.Image}}":
        print(state["image"][name])
    elif "ExitCode" in fmt:
        print("exit 137 at 2026-11-20T17:02:00Z")
    elif fmt == "{{.State.StartedAt}}":
        print(state.get("started_at", "2026-11-20T00:00:00Z"))
    elif fmt == "{{.RestartCount}}":
        print(state.get("restarts", {}).get(name, 0))
    elif "RestartCount" in fmt:
        print("true 0" if state["running"].get(name) else "false 0")
    elif "Mounts" in fmt:
        print(state["mount"])
elif cmd == "image":
    sys.exit(0 if args[2] in state["images"] else 1)
elif cmd == "exec":
    rest = [a for a in args[1:] if a != "-i"]
    name = rest[0]
    if rest[1:3] == ["sh", "-c"]:
        print(state.get("token_override", {}).get(name) or token())
    elif rest[1:] in (["python", "-"], ["python", "-", "--ignore-expired"]):
        sys.stdin.read()
        sys.exit(state["broker_rc"])
    elif rest[1:4] == ["python", "-", "--approved-account-digest"] and len(rest) == 5:
        sys.stdin.read()
        if state["broker_rc"] == 0:
            print("approved_account_digest=" + (state.get("broker_digest") or rest[4]))
        sys.exit(state["broker_rc"])
    elif rest[1] == "python":
        sys.stdin.read()
        if "--out-dir" in rest:
            if state.get("export_rc", 0):
                sys.exit(state["export_rc"])
            output = rest[rest.index("--out-dir") + 1]
            path = pathlib.Path(os.environ["FAKE_CONTAINER_FS"]) / name / output.lstrip("/")
            path.mkdir(parents=True, exist_ok=False)
            exports = state.setdefault("export_directories", [])
            exports.append(output)
            (path / "evidence.redacted.json").write_text(json.dumps({"export": len(exports)}))
            (path / "manifest.json").write_text("{}")
            save()
    elif rest[1] == "mktemp":
        root = pathlib.Path(os.environ["FAKE_CONTAINER_FS"]) / name / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        path = tempfile.mkdtemp(prefix="spx-live-evidence.", dir=root)
        print("/tmp/" + pathlib.Path(path).name)
    elif rest[1] == "tar":
        if state.get("archive_rc", 0):
            sys.exit(state["archive_rc"])
        directory = rest[rest.index("-C") + 1]
        path = pathlib.Path(os.environ["FAKE_CONTAINER_FS"]) / name / directory.lstrip("/")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            archive.add(path, arcname=".")
        sys.stdout.buffer.write(buf.getvalue())
elif cmd == "logs":
    if state.get("logs_rc", 0):
        sys.exit(state["logs_rc"])
    print(state["logs"])
    state.update(state.pop("after_logs", {}))  # e.g. the container is replaced meanwhile
    save()
elif cmd == "compose":
    if "up" in args:
        state["running"]["butterfly_spx_live_app"] = True
        state.update(state.get("after_up", {}))  # e.g. a fill during the verification wait
        if state.get("paper_changes_on_up"):
            state["fingerprint"]["butterfly_spx_app"] = "changed"
        save()
    elif "stop" in args:
        if state.get("stop_rc", 0):
            sys.exit(state["stop_rc"])
        state["running"]["butterfly_spx_live_app"] = False
        save()
    elif "run" in args:
        sub = args[args.index("butterfly_guy.scripts.spx_live_db") + 1]
        if sub == "compare":
            if state.get("compare_rc", 0):
                sys.exit(state["compare_rc"])
            print("# paired report")
        if sub == "halt-entries":
            if "--help" in args:  # activation's capability preflight
                sys.exit(state.get("halt_help_rc", 0))
            state.update(state.get("after_halt", {}))  # e.g. the container is replaced
            save()
            sys.exit(state.get("halt_rc", 0))
        sys.exit(state["check_rc"] if sub == "check" else 0)
'''


@pytest.fixture
def session(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(f"#!{sys.executable}\n{FAKE_DOCKER}")
    curl = bin_dir / "curl"
    curl.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
state = json.load(open(os.environ["FAKE_DOCKER_STATE"]))
with open(os.environ["FAKE_CURL_CALLS"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[-1].endswith("/ready"):
    if state.get("ready_rc", 0):
        sys.exit(state["ready_rc"])
    ready = state.get("ready", {"status": "ready", "reason": None})
    if ready.get("status") == "not_ready" and any(
        arg.startswith("-") and "f" in arg for arg in sys.argv[1:]
    ):
        sys.exit(22)  # HTTP 503: curl -f would suppress its reason body
    print(state.get("ready_body", json.dumps(ready)))
else:
    sys.exit(state.get("health_rc", 0))
''')
    for name, body in (("sleep", "exit 0"),):
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
    notify = bin_dir / "fake-python"
    notify.write_text(
        f'#!/bin/sh\n[ "$1" != "-c" ] || exec {sys.executable} "$@"\n'
        f'echo "$2" >> {tmp_path}/notify-attempts.log\n'
        '[ "${FAKE_NOTIFY_FAIL:-0}" != 1 ] || exit 1\n'
        f'[ "${{3:-}}" != "--critical" ] || echo "$2" >> {tmp_path}/notify-critical.log\n'
        f'echo "$2" >> {tmp_path}/notify.log\n'
    )
    for path in bin_dir.iterdir():
        path.chmod(0o755)

    scripts = tmp_path / "session"
    shutil.copytree(SCRIPTS, scripts)
    rel = tmp_path / "rel"
    (rel / "tools").mkdir(parents=True)
    for tool in ("deploy_broker_flat_check.py", "report_spx_live_test.py"):
        (rel / "tools" / tool).write_text("")
    tokens = tmp_path / "tokens"
    tokens.mkdir()
    (tokens / "tokens.json").write_text("{}")
    infra = tmp_path / "infra"
    infra.mkdir()
    (infra / ".env").write_text(f"SCHWAB_GATEWAY_TOKEN_DIR={tokens}\n")
    data = tmp_path / "data"
    (data / "chains-live").mkdir(parents=True)
    (data / "chains-live-rehearsal").mkdir(parents=True)

    state = {
        "running": {"butterfly_spx_app": True, "butterfly_spx_live_app": False},
        "env": {
            "butterfly_spx_app": ["DATABASE__NAME=butterfly_guy"],
            "butterfly_spx_live_app": LIVE_LIMITS,
        },
        "fingerprint": {"butterfly_spx_app": PAPER_FINGERPRINT},
        "image": {"butterfly_spx_live_app": CAND},
        "images": [CAND],
        "mount": str(data / "chains-live"),
        "logs": '{"event": "live_trading_starting", "level": "info"}',
        "broker_rc": 0,
        "check_rc": 0,
    }

    class Session:
        dir = scripts
        state_path = tmp_path / "state.json"
        calls_path = tmp_path / "calls.log"
        notify_log = tmp_path / "notify.log"
        critical_log = tmp_path / "notify-critical.log"
        curl_calls_path = tmp_path / "curl-calls.log"

        def __init__(self):
            self.state = state
            self.env_file(REHEARSAL=0)

        def env_file(self, **values):
            settings = {"DATE": TODAY, "REL": rel, "CAND": CAND, **values}
            (scripts / "session.env").write_text(
                "".join(f"{key}={value}\n" for key, value in settings.items())
            )

        def run(self, script, *args, dry_run=False, **extra):
            self.state_path.write_text(json.dumps(self.state))
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "FAKE_DOCKER_STATE": str(self.state_path),
                "FAKE_CURL_CALLS": str(self.curl_calls_path),
                "FAKE_DOCKER_CALLS": str(self.calls_path),
                "FAKE_CONTAINER_FS": str(tmp_path / "container-fs"),
                "FAKE_TOKEN": str(tokens / "tokens.json"),
                "ROOT": str(tmp_path),
                "INFRA": str(infra),
                "DATA": str(data),
                "PY": str(notify),
                "WAIT_SECONDS": "0",
                "CONTAINER_UID": str(os.getuid()),
                "DRY_RUN": "1" if dry_run else "0",
                **extra,
            }
            result = subprocess.run(
                ["bash", str(scripts / script), *args], env=env, capture_output=True, text=True
            )
            self.state = json.loads(self.state_path.read_text())
            log = "".join(p.read_text() for p in scripts.glob("*.log"))
            return result, result.stdout + log

        def calls(self):
            if not self.calls_path.exists():
                return []
            return [json.loads(line) for line in self.calls_path.read_text().splitlines()]

        def curl_calls(self):
            if not self.curl_calls_path.exists():
                return []
            return [json.loads(line) for line in self.curl_calls_path.read_text().splitlines()]

        def notifications(self):
            return self.notify_log.read_text() if self.notify_log.exists() else ""

    return Session()


def assert_paper_never_changed(session):
    """The invariant: docker calls that change state only ever address the live service."""
    for call in session.calls():
        joined = " ".join(call)
        assert call[0] in {"ps", "inspect", "image", "exec", "logs", "compose", "stop"}, joined
        if call[0] == "stop":  # a guarded stop, bound to the verified live container's id
            assert call[1:] != ["butterfly_spx_app"] and "paperid" not in call[1], joined
        if call[0] == "compose":
            assert "-p" not in call and "infra" != call[call.index("--project-directory") + 1]
            files = [call[i + 1] for i, a in enumerate(call) if a == "-f"]
            assert files and all("docker-compose.spx-live" in f for f in files), joined
            assert "app_spx" not in call, joined
            for verb in ("up", "stop"):
                if verb in call:
                    assert call[-1] == "app_spx_live", joined
            assert not {"rm", "restart", "kill", "down"} & set(call), joined
        if call[0] == "exec" and "butterfly_spx_app" in call:
            assert (
                call[-2:] == ["python", "-"]
                or call[-3:] == ["python", "-", "--ignore-expired"]  # read-only flat check
                or call[-2] == "-c"
            ), joined
    assert session.state["fingerprint"]["butterfly_spx_app"] in {PAPER_FINGERPRINT, "changed"}


def test_dry_run_prints_the_exact_compose_command_and_starts_nothing(session):
    result, out = session.run("activate.sh", dry_run=True)

    assert result.returncode == 0, out
    rel = session.dir.parent / "rel"
    assert (
        f"DRY_RUN: env SPX_LIVE_IMAGE={CAND} SPX_LIVE_TEST_DATE={TODAY} docker compose "
        f"--project-directory {session.dir.parent / 'infra'} "
        f"-f {rel}/infra/docker-compose.spx-live.yml "
        f"-f {rel}/infra/docker-compose.spx-live-mid-walk.yml "
        f"-f {rel}/infra/docker-compose.spx-live-entry-mid-walk.yml "
        "up -d --no-build --pull never app_spx_live"
    ) in out
    assert "spx_live_db seed-daily-bars --db butterfly_guy_spx_live" in out
    assert not any("up" in call for call in session.calls() if call[0] == "compose")
    assert not (session.dir / "ACTIVATED").exists()
    assert_paper_never_changed(session)


def test_rehearsal_dry_run_uses_the_rehearsal_override_and_database(session):
    session.env_file(REHEARSAL=1)
    session.state["mount"] = str(session.dir.parent / "data" / "chains-live-rehearsal")

    result, out = session.run("activate.sh", dry_run=True)

    assert result.returncode == 0, out
    assert "-f {}/infra/docker-compose.spx-live-rehearsal.yml up -d".format(
        session.dir.parent / "rel"
    ) in out
    check = next(c for c in session.calls() if "check" in c)
    assert check[-3:] == ["--db", "butterfly_guy_spx_live_rehearsal", "--allow-paper-trades"]


def test_activation_starts_live_and_proves_paper_untouched(session):
    result, out = session.run("activate.sh")

    assert result.returncode == 0, out
    assert "verify fail=none" in out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert (session.dir / "ACTIVATED").exists()
    assert (session.dir / "paper.fingerprint").read_text().strip() == PAPER_FINGERPRINT
    assert (session.dir / "VERIFIED").exists()
    assert "RUNNING beside paper" in session.notifications()
    assert "Close-out 13:45 PT" in session.notifications()
    assert_paper_never_changed(session)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"env": {"butterfly_spx_app": ["DATABASE__NAME=butterfly_guy",
                                        "EXECUTION__PAPER_TRADING=false"]}},
         "paper container is not paper"),
        ({"running": {"butterfly_spx_app": True, "butterfly_spx_live_app": True}},
         "live container is already running"),
        ({"running": {"butterfly_spx_app": False, "butterfly_spx_live_app": False}},
         "expected exactly one running paper SPX container"),
        ({"images": []}, "missing"),
        ({"broker_rc": 1}, "broker flat/auth check failed"),
        ({"check_rc": 1}, "gate failed"),
        ({"token_override": {"butterfly_spx_app": "1 deadbeef"}}, "token file differs"),
    ],
)
def test_failed_gate_starts_nothing(session, change, reason):
    session.state.update(change)

    result, out = session.run("activate.sh")

    assert result.returncode == 1
    assert reason in out
    assert not any("up" in call for call in session.calls() if call[0] == "compose")
    assert "NOT started" in session.notifications()
    assert_paper_never_changed(session)


def test_chain_journal_owner_gate(session):
    result, out = session.run("activate.sh", CONTAINER_UID="4242")
    assert result.returncode == 1
    assert "not owned by uid 4242" in out


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"env": {"butterfly_spx_app": ["DATABASE__NAME=butterfly_guy"],
                  "butterfly_spx_live_app": LIVE_LIMITS[:-2]}},
         "live env lacks LIVE_MAX_ACCOUNT_DAILY_LOSS=500"),
        ({"env": {"butterfly_spx_app": ["DATABASE__NAME=butterfly_guy"],
                  "butterfly_spx_live_app": LIVE_LIMITS[1:]}},
         "live env lacks EXECUTION__ENTRY_PRICING=mid_walk"),
        ({"mount": "/opt/butterflyguy/data/chains"}, "chain journal mount"),
        ({"logs": 'Traceback (most recent call last)\n"live_trading_starting"'},
         "errors at startup"),
        ({"paper_changes_on_up": True}, "PAPER CONTAINER CHANGED"),
    ],
)
def test_failed_verification_stops_only_the_live_container(session, change, reason):
    session.state.update(change)

    result, out = session.run("activate.sh")

    assert result.returncode == 1, out
    assert reason in out
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert session.state["running"]["butterfly_spx_app"] is True
    assert any("stop" in call for call in session.calls() if call[0] == "compose")
    assert "Live container stopped; paper untouched" in session.notifications()
    assert (session.dir / "STOPPED").exists()
    assert not (session.dir / "VERIFIED").exists()
    assert_paper_never_changed(session)


def _is_stop(call):
    """A stop of the live container: by compose service, or (guarded) by verified id."""
    return (call[0] == "compose" and "stop" in call) or call[0] == "stop"


def _db_tool_calls(session, sub):
    return [
        c for c in session.calls()
        if c[0] == "compose" and "butterfly_guy.scripts.spx_live_db" in c
        and c[c.index("butterfly_guy.scripts.spx_live_db") + 1] == sub and "--help" not in c
    ]


def test_activation_refuses_an_image_without_halt_entries(session):
    session.state["halt_help_rc"] = 2  # argparse: invalid choice

    result, out = session.run("activate.sh")

    assert result.returncode == 1
    assert "lacks spx_live_db halt-entries" in out
    assert not any("up" in call for call in session.calls() if call[0] == "compose")
    assert "NOT started" in session.notifications()


def test_failed_verification_halts_and_drains_entries_before_stopping_a_flat_bot(session):
    session.state["health_rc"] = 7

    result, out = session.run("activate.sh")

    assert result.returncode == 1, out
    halts = _db_tool_calls(session, "halt-entries")
    assert len(halts) == 1 and halts[0][-4:] == [
        "--db", "butterfly_guy_spx_live", "--date", TODAY,
    ]
    calls = session.calls()
    halt = calls.index(halts[0])
    # Flatness is read after the drain, then the stop.
    broker = max(i for i, c in enumerate(calls) if c[0] == "exec" and "--ignore-expired" in c)
    check = max(i for i, c in enumerate(calls) if c in _db_tool_calls(session, "check"))
    stop = next(i for i, c in enumerate(calls) if _is_stop(c))
    assert halt < broker < check < stop
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert (session.dir / "STOPPED").exists()
    assert not (session.dir / "ENTRY_HALT_FAILED").exists()
    assert_paper_never_changed(session)

    # A confirmed stop still silences health.
    before = session.notifications()
    session.run("health.sh")
    assert session.notifications() == before


@pytest.mark.parametrize(
    "after_up",
    [{"broker_rc": 1}, {"check_rc": 1}, {"broker_rc": 1, "check_rc": 1}],
    ids=["broker-holds-fly", "db-open-trade", "both"],
)
def test_failed_verification_keeps_managing_a_fly_that_filled_meanwhile(session, after_up):
    """Review 2026-11-20 finding 2: never stop the manager of a position it may hold."""
    session.state.update(health_rc=7, after_up=after_up)

    result, out = session.run("activate.sh")

    assert result.returncode == 1, out
    assert "metrics port 8002 not answering" in out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert not any(c[0] == "compose" and "stop" in c for c in session.calls())
    assert len(_db_tool_calls(session, "halt-entries")) == 1
    assert (session.dir / "VERIFY_FAILED").exists()
    assert not (session.dir / "VERIFIED").exists()
    assert not (session.dir / "STOPPED").exists()
    last = session.notifications().splitlines()[-1]
    assert "LEFT RUNNING to manage any position; new entries halted" in last
    assert_paper_never_changed(session)

    # Health watches the unverified bot: a later crash with the fly open alerts.
    session.state["running"]["butterfly_spx_live_app"] = False
    session.state["check_rc"] = 1
    session.run("health.sh")
    assert "may hold an OPEN live fly" in session.notifications().splitlines()[-1]


def test_an_undrained_entry_keeps_even_a_flat_looking_bot_running(session):
    """Codex review of #103: an admitted entry can fill after the flatness reads."""
    session.state.update(health_rc=7, halt_rc=3)

    result, out = session.run("activate.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert not any(c[0] == "compose" and "stop" in c for c in session.calls())
    assert "admitted entry did not finish" in session.notifications().splitlines()[-1]
    assert not (session.dir / "ENTRY_HALT_FAILED").exists()  # the halt itself holds


def test_failed_entry_halt_keeps_the_bot_managed_and_alerts_until_resolved(session):
    """Codex review of #103: a failed halt never trusts the unverified config."""
    session.state.update(health_rc=7, halt_rc=1)

    result, out = session.run("activate.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert (session.dir / "ENTRY_HALT_FAILED").exists()
    assert "entry halt FAILED, new entries may still be ENABLED" in session.notifications()

    session.state["health_rc"] = 0
    session.run("health.sh")
    first = session.notifications().splitlines()[-1]
    assert "live entries may still be ENABLED" in first
    # The same problem repeats on the repeat interval, unlike ordinary warnings.
    session.run("health.sh", ALERT_REPEAT_MIN="0")
    assert "STILL UNRESOLVED" in session.notifications().splitlines()[-1]


def _activate_wrong_image_with_a_failed_halt(session):
    session.state.update(image={"butterfly_spx_live_app": "sha256:" + "d" * 64}, halt_rc=1)
    result, out = session.run("activate.sh")
    assert result.returncode == 1, out
    assert "live image is not" in out
    assert (session.dir / "ENTRY_HALT_FAILED").exists()


def _halt_posts(posts):
    return [line for line in posts.splitlines()
            if line.startswith("🚨") and "live entries may still be ENABLED:" in line]


def test_entry_halt_alert_repeats_beside_an_earlier_health_problem(session):
    """Codex review of 2a0f9b0: an image mismatch must not swallow the halt reminders."""
    _activate_wrong_image_with_a_failed_halt(session)
    alerted = session.dir / "health.entry_halt.alerted"

    assert session.run("health.sh")[0].returncode == 1
    posts = session.notifications()
    assert "health: live image is not" in posts  # the other problem is still reported
    assert len(_halt_posts(posts)) == 1

    # Inside the repeat interval: nothing new.
    assert session.run("health.sh")[0].returncode == 1
    assert session.notifications() == posts

    alerted.write_text("0\n")  # the interval has passed
    assert session.run("health.sh")[0].returncode == 1
    halt_posts = _halt_posts(session.notifications())
    assert len(halt_posts) == 2 and "STILL UNRESOLVED" in halt_posts[-1]
    assert session.notifications().count("health: live image is not") == 1


def test_entry_halt_alert_retries_a_failed_delivery_beside_another_problem(session):
    _activate_wrong_image_with_a_failed_halt(session)
    before = session.notifications()
    alerted = session.dir / "health.entry_halt.alerted"

    result, out = session.run("health.sh", FAKE_NOTIFY_FAIL="1")
    assert result.returncode == 1, out
    assert session.notifications() == before
    assert not alerted.exists()  # a failed post records nothing

    session.run("health.sh")
    halt_posts = _halt_posts(session.notifications())
    assert len(halt_posts) == 1 and "STILL UNRESOLVED" not in halt_posts[0]
    assert alerted.read_text().strip()


def test_entry_halt_alert_clears_only_through_the_resolution_workflow(session):
    session.state.update(health_rc=7, halt_rc=1)
    session.run("activate.sh")
    session.state["health_rc"] = 0  # every other check is healthy

    assert session.run("health.sh")[0].returncode == 1
    assert "live entries may still be ENABLED" in session.notifications().splitlines()[-1]

    (session.dir / "ENTRY_HALT_FAILED").unlink()  # entries halted by hand
    assert session.run("health.sh")[0].returncode == 0
    assert "live entry halt resolved" in session.notifications().splitlines()[-1]
    resolved = session.notifications()
    session.run("health.sh")
    assert session.notifications() == resolved

    # A confirmed deliberate stop silences health, an unresolved halt included.
    (session.dir / "ENTRY_HALT_FAILED").touch()
    (session.dir / "STOPPED").touch()
    assert session.run("health.sh", ALERT_REPEAT_MIN="0")[0].returncode == 0
    assert session.notifications() == resolved


def test_failed_activation_stop_leaves_health_watching(session):
    """Codex review of #103: verification fails, the bot looks flat, the stop fails."""
    session.state["health_rc"] = 7
    fake = session.dir.parent / "bin" / "docker"
    fake.write_text(fake.read_text().replace(
        '    elif "stop" in args:\n',
        '    elif "stop" in args:\n        sys.exit(1)\n',
    ))

    result, out = session.run("activate.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert (session.dir / "VERIFY_FAILED").exists()
    assert not (session.dir / "STOPPED").exists()
    assert "did not stop" in session.notifications()

    session.state["running"]["butterfly_spx_live_app"] = False
    session.state["check_rc"] = 1
    session.run("health.sh")
    assert "may hold an OPEN live fly" in session.notifications().splitlines()[-1]


def test_failed_stop_keeps_health_monitoring_on(session):
    """Review 2026-11-20 finding 4: STOPPED is written only after a confirmed stop."""
    session.run("activate.sh")
    session.state["stop_rc"] = 1  # the (id-bound, Phase 1C) docker stop fails

    result, out = session.run("stop-live.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert not (session.dir / "STOPPED").exists()
    assert "did not stop the live container" in session.notifications()

    before = session.notifications()
    session.state["running"]["butterfly_spx_live_app"] = False
    session.state["check_rc"] = 1
    session.run("health.sh")
    assert session.notifications() != before
    assert "may hold an OPEN live fly" in session.notifications().splitlines()[-1]


def test_dry_run_stop_records_no_deliberate_stop(session):
    session.state["running"]["butterfly_spx_live_app"] = True

    result, out = session.run("stop-live.sh", dry_run=True)

    assert result.returncode == 0, out
    assert "DRY_RUN: touch" in out and "STOPPED" in out
    assert not (session.dir / "STOPPED").exists()
    assert session.state["running"]["butterfly_spx_live_app"] is True


def test_closeout_when_flat_exports_reports_and_stops_live(session):
    session.run("activate.sh")

    result, out = session.run("closeout.sh")

    assert result.returncode == 0, out
    evidence = next(session.dir.glob("evidence-*"))
    assert (evidence / "paired-report.md").read_text() == "# paired report\n"
    assert (evidence / "container.log").exists()
    compare = next(c for c in session.calls() if "compare" in c)
    assert compare[-8:] == ["--date", TODAY, "--live-db", "butterfly_guy_spx_live",
                            "--paper-rate-limited", "0", "--live-rate-limited", "0"]
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert "live container stopped, paper untouched" in session.notifications()
    assert (session.dir / "STOPPED").exists()
    assert_paper_never_changed(session)


def test_repeated_captures_then_closeout_preserve_each_export(session):
    session.run("activate.sh")
    (session.dir / "capture-twice.sh").write_text('''\
set -euo pipefail
source "$(dirname "$0")/common.sh"
mkdir "$D/capture-one" "$D/capture-two"
export_evidence "$D/capture-one"
export_evidence "$D/capture-two"
''')

    result, out = session.run("capture-twice.sh")
    assert result.returncode == 0, out
    first = (session.dir / "capture-one/evidence.redacted.json").read_bytes()
    second = (session.dir / "capture-two/evidence.redacted.json").read_bytes()

    result, out = session.run("closeout.sh")
    assert result.returncode == 0, out
    third = next(session.dir.glob("evidence-*/evidence.redacted.json")).read_bytes()
    assert len({first, second, third}) == 3
    assert (session.dir / "capture-one/evidence.redacted.json").read_bytes() == first
    assert (session.dir / "capture-two/evidence.redacted.json").read_bytes() == second
    assert len(set(session.state["export_directories"])) == 3
    assert (session.dir / "STOPPED").exists()
    assert_paper_never_changed(session)


@pytest.mark.parametrize("failure, description", [
    ("export_rc", "evidence export"),
    ("archive_rc", "evidence export"),
    ("logs_rc", "container logs"),
    ("compare_rc", "paired report"),
])
def test_closeout_reports_artifact_failure_after_stopping_safely(session, failure, description):
    session.run("activate.sh")
    session.state[failure] = 1

    result, out = session.run("closeout.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert (session.dir / "STOPPED").exists()
    assert description in session.notifications().splitlines()[-1]
    assert "incomplete" in session.notifications().splitlines()[-1]
    assert_paper_never_changed(session)


def test_closeout_notification_failure_is_not_reported_as_success(session):
    session.run("activate.sh")

    result, out = session.run("closeout.sh", FAKE_NOTIFY_FAIL="1")

    assert result.returncode == 1, out
    assert "notify failed" in out
    assert (session.dir / "STOPPED").exists()
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert_paper_never_changed(session)


def test_closeout_failed_stop_returns_failure_and_leaves_monitoring_active(session):
    session.run("activate.sh")
    session.state["stop_rc"] = 1

    result, out = session.run("closeout.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert not (session.dir / "STOPPED").exists()
    assert "did not stop" in session.notifications().splitlines()[-1]
    assert_paper_never_changed(session)


def test_closeout_passes_each_containers_429_count_to_the_paired_report(session):
    session.run("activate.sh")
    session.state["logs"] = "\n".join([
        '{"event": "live_trading_starting", "level": "info"}',
        '{"endpoint": "get_option_chain", "wait": 1, "event": "rate_limited"}',
        '{"endpoint": "get_option_chain", "wait": 1, "event": "rate_limited"}',
    ])

    result, out = session.run("closeout.sh")

    assert result.returncode == 0, out
    compare = next(c for c in session.calls() if "compare" in c)
    assert compare[-4:] == ["--paper-rate-limited", "2", "--live-rate-limited", "2"]
    since = [c for c in session.calls() if c[0] == "logs" and "--since" in c]
    assert {c[-1] for c in since} == {"butterfly_spx_app", "butterfly_spx_live_app"}
    assert all(c[c.index("--since") + 1] == f"{TODAY}T00:00:00Z" for c in since)


def test_closeout_when_not_flat_leaves_live_running(session):
    session.run("activate.sh")
    session.state["check_rc"] = 3  # read fine: an open trade (Phase 1C: 1 is a failure)

    result, out = session.run("closeout.sh")

    assert result.returncode == 0, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert "not flat yet" in session.notifications()
    assert_paper_never_changed(session)


def test_stop_live_refuses_when_not_flat_unless_forced(session):
    session.run("activate.sh")
    session.state["broker_rc"] = 1

    refused, _ = session.run("stop-live.sh")
    assert refused.returncode == 1
    assert session.state["running"]["butterfly_spx_live_app"] is True

    forced, out = session.run("stop-live.sh", FORCE="1")
    assert forced.returncode == 0, out
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert_paper_never_changed(session)


def test_stop_live_halts_and_drains_entries_before_reading_flatness(session):
    """Review 2026-12-15 finding 02: a stop could race an entry admitted after its reads."""
    session.run("activate.sh")
    before = len(session.calls())

    result, out = session.run("stop-live.sh")

    assert result.returncode == 0, out
    calls = session.calls()[before:]
    halts = [c for c in _db_tool_calls(session, "halt-entries") if c in calls]
    assert len(halts) == 1 and halts[0][-2:] == ["--date", TODAY]
    halt = calls.index(halts[0])
    broker = next(i for i, c in enumerate(calls) if c[0] == "exec" and "--ignore-expired" in c)
    check = next(i for i, c in enumerate(calls) if c in _db_tool_calls(session, "check"))
    stop = next(i for i, c in enumerate(calls) if _is_stop(c))
    assert halt < broker < check < stop
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert_paper_never_changed(session)


@pytest.mark.parametrize(
    "halt_rc,note",
    [(3, "admitted entry did not finish"), (1, "entry halt FAILED")],
    ids=["undrained", "halt-failed"],
)
def test_stop_live_refuses_until_entries_are_drained(session, halt_rc, note):
    session.run("activate.sh")
    session.state["halt_rc"] = halt_rc

    result, out = session.run("stop-live.sh")

    assert result.returncode == 1, out
    assert note in out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert not (session.dir / "STOPPED").exists()
    assert note in session.notifications().splitlines()[-1]
    assert_paper_never_changed(session)


def test_forced_stop_skips_the_halt_and_stops_anyway(session):
    session.run("activate.sh")
    session.state.update(halt_rc=1, broker_rc=1)
    before = len(_db_tool_calls(session, "halt-entries"))

    result, out = session.run("stop-live.sh", FORCE="1")

    assert result.returncode == 0, out
    assert len(_db_tool_calls(session, "halt-entries")) == before
    assert session.state["running"]["butterfly_spx_live_app"] is False


def test_closeout_halts_and_drains_entries_before_stopping(session):
    session.run("activate.sh")
    before = len(session.calls())

    result, out = session.run("closeout.sh")

    assert result.returncode == 0, out
    calls = session.calls()[before:]
    halt = next(i for i, c in enumerate(calls) if c in _db_tool_calls(session, "halt-entries"))
    stop = next(i for i, c in enumerate(calls) if _is_stop(c))
    assert halt < stop
    assert session.state["running"]["butterfly_spx_live_app"] is False


def test_closeout_with_an_undrained_entry_leaves_live_running(session):
    session.run("activate.sh")
    session.state["halt_rc"] = 3
    checks = len(_db_tool_calls(session, "check"))

    result, out = session.run("closeout.sh")

    # Review 2026-12-15 Phase 1B: distinct from a drained but not-yet-flat close-out.
    assert result.returncode == 3, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert len(_db_tool_calls(session, "check")) == checks  # no flatness read undrained
    last = session.notifications().splitlines()[-1]
    assert "admitted entry did not finish" in last and "not flat yet" not in last


def test_activation_requires_readiness_not_just_a_live_metrics_port(session):
    """Review 2026-12-15 finding 16: /health answers before startup reconciliation ends."""
    session.state["ready"] = {"status": "not_ready", "reason": "starting"}

    result, out = session.run("activate.sh")

    assert result.returncode == 1, out
    assert "live bot not ready" in out and "starting" in out
    assert len(_db_tool_calls(session, "halt-entries")) == 1
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert not (session.dir / "VERIFIED").exists()
    assert_paper_never_changed(session)


def test_session_template_aborts_at_the_date_gate(session):
    session.env_file(DATE="YYYY-MM-DD")
    result, out = session.run("activate.sh")
    assert result.returncode == 1
    assert "wrong date" in out
    assert session.calls() == []


def test_notify_never_uses_paper_trade_webhook():
    source = (SCRIPTS / "notify.py").read_text()
    assert '"DISCORD_WEBHOOK_URL_SPX_LIVE"' in source
    assert '"DISCORD_ERROR_WEBHOOK_URL"' in source
    assert '"DISCORD_WEBHOOK_URL"' not in source
    assert textwrap.dedent(source).count("urlopen(") == 1


@pytest.mark.parametrize(
    ("critical", "error", "discord_ok", "telegram_ok"),
    [(False, False, True, True), (False, True, True, True), (True, False, True, True),
     (True, False, False, True), (True, False, True, False)],
)
def test_critical_notice_copies_to_telegram(monkeypatch, critical, error, discord_ok, telegram_ok):
    spec = importlib.util.spec_from_file_location("live_notice", SCRIPTS / "notify.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "dotenv_values", lambda _: {
        "DISCORD_WEBHOOK_URL_SPX_LIVE": "https://live.example/webhook",
        "DISCORD_ERROR_WEBHOOK_URL": "https://errors.example/webhook",
        "DISCORD_WEBHOOK_URL": "https://paper.example/webhook",
        "TELEGRAM_BOT_TOKEN": "fake-token",
        "TELEGRAM_CHAT_ID": "fake-chat",
    })
    discord = MagicMock()
    if discord_ok:
        discord.return_value.__enter__.return_value.status = 204
    else:
        discord.side_effect = OSError("private webhook URL must not be logged")
    monkeypatch.setattr(module.urllib.request, "urlopen", discord)
    telegram = MagicMock(return_value=telegram_ok)
    monkeypatch.setattr(module, "send_telegram", telegram)

    argv = ["Notice"]
    if error:
        argv.append("--error")
    if critical:
        argv.append("--critical")
    assert module.main(argv) == (0 if discord_ok else 1)
    assert discord.call_args.args[0].full_url == (
        "https://errors.example/webhook" if critical or error else "https://live.example/webhook"
    )
    if critical:
        telegram.assert_called_once_with("Notice", bot_token="fake-token", chat_id="fake-chat")
    else:
        telegram.assert_not_called()


def test_activation_message_quotes_the_session_closeout_time(session):
    session.env_file(CLOSEOUT_PT="13:15")
    result, out = session.run("activate.sh")
    assert result.returncode == 0, out
    assert "Close-out 13:15 PT" in session.notifications()


def test_health_is_silent_before_activation_attempts_to_start_live(session):
    result, _ = session.run("health.sh")
    assert result.returncode == 0
    assert session.calls() == []
    assert session.notifications() == ""


def test_health_allows_the_normal_activation_wait(session):
    (session.dir / "ACTIVATED").touch()

    result, _ = session.run("health.sh", WAIT_SECONDS="120")

    assert result.returncode == 0
    assert session.calls() == []
    assert session.notifications() == ""


@pytest.mark.parametrize("running", [True, False], ids=["running", "down"])
def test_health_reports_an_interrupted_activation(session, running):
    marker = session.dir / "ACTIVATED"
    marker.touch()
    started = dt.datetime.now().timestamp() - 240
    os.utime(marker, (started, started))
    session.state["running"]["butterfly_spx_live_app"] = running
    session.state["check_rc"] = 1

    result, out = session.run("health.sh", WAIT_SECONDS="120")

    assert result.returncode == 1, out
    alert = session.notifications()
    assert "activation did not finish verification" in alert
    assert "activation did not finish verification" in session.critical_log.read_text()
    if running:
        assert "confirm whether live entries are enabled" in alert
    else:
        assert "NOT running" in alert
        assert "may hold an OPEN live fly" in alert
    assert_paper_never_changed(session)


def test_health_is_silent_on_a_healthy_session(session):
    session.run("activate.sh")
    before = session.notifications()

    result, out = session.run("health.sh")

    assert result.returncode == 0, out
    assert "health fail=none" in out
    assert session.notifications() == before
    assert_paper_never_changed(session)


def test_health_alerts_once_when_live_dies_holding_a_fly_then_on_recovery(session):
    session.run("activate.sh")
    activation_calls = len(session.calls())
    session.state["running"]["butterfly_spx_live_app"] = False
    session.state["check_rc"] = 1

    first, out = session.run("health.sh")
    assert first.returncode == 1
    alert = session.notifications().splitlines()[-1]
    assert "🚨" in alert and "NOT running (exit 137" in alert
    assert "may hold an OPEN live fly" in alert

    again, _ = session.run("health.sh")
    assert again.returncode == 1
    assert session.notifications().count("🚨") == 1  # no repeat for the same problem

    session.state["running"]["butterfly_spx_live_app"] = True
    session.run("health.sh")
    assert "health recovered" in session.notifications().splitlines()[-1]
    health_calls = session.calls()[activation_calls:]
    assert not any(c[0] == "compose" and {"up", "stop"} & set(c) for c in health_calls)
    assert_paper_never_changed(session)


def test_health_says_when_the_dead_live_bot_was_flat(session):
    session.run("activate.sh")
    session.state["running"]["butterfly_spx_live_app"] = False

    session.run("health.sh")

    assert "butterfly_guy_spx_live is flat" in session.notifications().splitlines()[-1]


def test_health_flags_a_changed_paper_container(session):
    session.run("activate.sh")
    session.state["fingerprint"]["butterfly_spx_app"] = "changed"

    result, _ = session.run("health.sh")

    assert result.returncode == 1
    assert "⚠️" in session.notifications() and "PAPER CONTAINER CHANGED" in (
        session.notifications()
    )


def test_health_is_silent_after_a_deliberate_stop(session):
    session.run("activate.sh")
    session.run("closeout.sh")
    calls_before = len(session.calls())
    notes_before = session.notifications()

    result, _ = session.run("health.sh")

    assert result.returncode == 0
    assert len(session.calls()) == calls_before
    assert session.notifications() == notes_before


def test_health_posts_each_docker_restart_once(session):
    session.run("activate.sh")
    session.state["restarts"] = {"butterfly_spx_live_app": 1}

    result, out = session.run("health.sh")
    assert result.returncode == 0, out  # running again after the restart
    assert "restart 1 of at most 3" in session.notifications().splitlines()[-1]

    session.run("health.sh")
    assert session.notifications().count("Docker restarted it") == 1

    session.state["restarts"] = {"butterfly_spx_live_app": 2}
    session.run("health.sh")
    assert "restart 2 of at most 3" in session.notifications().splitlines()[-1]
    assert_paper_never_changed(session)


@pytest.mark.parametrize("event", [
    "monitor_stopped_unknown_broker_state", "entry_loop_stopped_unknown_broker_state",
    "entry_blocked_active_intent",
])
def test_health_alerts_when_the_live_bot_halts_or_entries_are_blocked(session, event):
    # Live 2026-11-19: the bot stayed up but stopped monitoring an open fly for six hours.
    session.run("activate.sh")
    session.state["check_rc"] = 1
    # A real day's log is ~1 MB; the halt sits early in it, so an early-exiting grep would
    # SIGPIPE docker logs and pipefail would hide the halt.
    session.state["logs"] = "\n".join([
        '{"event": "live_trading_starting", "level": "info"}',
        json.dumps({"event": event}),
        *['{"event": "HTTP Request: GET https://api.schwabapi.com/x"}'] * 20000,
    ])

    result, out = session.run("health.sh")

    assert result.returncode == 1, out
    alert = session.notifications().splitlines()[-1]
    if event == "entry_blocked_active_intent":
        assert "⚠️" in alert and "entries BLOCKED by an active intent" in alert
        assert "HALTED" not in alert and "nothing is managing" not in alert
    else:
        assert "🚨" in alert and "HALTED on unknown broker state" in alert
        assert "may hold an OPEN live fly" in alert
    since = [c for c in session.calls() if c[0] == "logs" and "--since" in c]
    assert since and since[-1][-1] == "butterfly_spx_live_app"

    session.run("health.sh")
    assert session.notifications().count("health recovered") == 0
    assert session.notifications().count("entries BLOCKED" if event == "entry_blocked_active_intent"
                                         else "HALTED") == 1
    assert_paper_never_changed(session)


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ({"fingerprint": {"butterfly_spx_app": "changed"}}, "PAPER CONTAINER CHANGED"),
        ({"token_override": {"butterfly_spx_live_app": "1 deadbeef"}}, "token file differs"),
    ],
    ids=["paper-changed", "token-mismatch"],
)
def test_health_reports_a_later_problem_over_an_earlier_blocked_entry(session, problem, expected):
    # The blocked-entry event stays in this run's log; it must not hide what breaks next.
    session.run("activate.sh")
    session.state["logs"] = '{"event": "entry_blocked_active_intent"}'
    session.run("health.sh")
    assert "entries BLOCKED" in session.notifications().splitlines()[-1]

    for key, value in problem.items():
        session.state[key] = {**session.state.get(key, {}), **value}
    result, out = session.run("health.sh")

    assert result.returncode == 1, out
    assert expected in session.notifications().splitlines()[-1]


def test_health_repeats_the_unmanaged_fly_alert_until_flat(session):
    session.run("activate.sh")
    session.state["check_rc"] = 1
    session.state["logs"] = '{"trade_id": 100000, "event": "monitor_stopped_unknown_broker_state"}'
    alerted = session.dir / "health.alerted"

    session.run("health.sh")
    session.run("health.sh")  # within the repeat window: silent
    assert session.notifications().count("HALTED") == 1

    alerted.write_text("0\n")  # the last post was long ago
    session.run("health.sh")
    last = session.notifications().splitlines()[-1]
    assert "HALTED" in last and "STILL UNRESOLVED" in last
    assert session.notifications().count("HALTED") == 2

    session.state["check_rc"] = 0  # settled: nothing left to manage
    alerted.write_text("0\n")
    session.run("health.sh")
    assert session.notifications().count("HALTED") == 2
    assert_paper_never_changed(session)


def test_health_does_not_repeat_other_problems(session):
    session.run("activate.sh")
    session.state["fingerprint"]["butterfly_spx_app"] = "changed"

    session.run("health.sh")
    (session.dir / "health.alerted").write_text("0\n")
    session.run("health.sh")

    assert session.notifications().count("PAPER CONTAINER CHANGED") == 1


def _up_files(session):
    up = next(c for c in session.calls() if c[0] == "compose" and "up" in c)
    return [Path(up[i + 1]).name for i, a in enumerate(up) if a == "-f"]


MID_WALK_FILES = ["docker-compose.spx-live.yml", "docker-compose.spx-live-mid-walk.yml",
                  "docker-compose.spx-live-entry-mid-walk.yml"]


def test_default_live_session_runs_mid_walk_entries_and_exits(session):
    result, out = session.run("activate.sh")
    assert result.returncode == 0, out
    assert _up_files(session) == MID_WALK_FILES
    assert "mid_walk entries, mid_walk exits" in session.notifications().splitlines()[-1]


@pytest.mark.parametrize("missing", LIVE_PRICING)
def test_default_session_stops_live_if_a_pricing_rule_did_not_reach_it(session, missing):
    session.state["env"]["butterfly_spx_live_app"] = [
        kv for kv in LIVE_LIMITS if kv != missing
    ]
    result, out = session.run("activate.sh")
    assert result.returncode == 1
    assert f"live env lacks {missing}" in out
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert_paper_never_changed(session)


def test_session_can_revert_both_sides_to_the_image_defaults(session):
    session.env_file(REHEARSAL=0, EXIT_PRICING="bid_ladder", ENTRY_PRICING="ask")
    session.state["env"]["butterfly_spx_live_app"] = LIVE_LIMITS[2:]
    result, out = session.run("activate.sh")
    assert result.returncode == 0, out
    assert _up_files(session) == ["docker-compose.spx-live.yml"]
    assert "ask entries, bid-ladder exits" in session.notifications().splitlines()[-1]


@pytest.mark.parametrize(
    ("values", "kept", "reason"),
    [
        ({"EXIT_PRICING": "bid_ladder"}, ["EXECUTION__ENTRY_PRICING=mid_walk"],
         "live env must not set EXECUTION__EXIT_PRICING"),
        ({"ENTRY_PRICING": "ask"}, ["EXECUTION__EXIT_PRICING=mid_walk"],
         "live env must not set EXECUTION__ENTRY_PRICING"),
    ],
)
def test_reverted_side_fails_verification_if_live_still_runs_mid_walk(
    session, values, kept, reason,
):
    session.env_file(REHEARSAL=0, **values)
    result, out = session.run("activate.sh")
    assert result.returncode == 1
    assert reason in out
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert_paper_never_changed(session)


OBSERVE_DATE = "2000-01-01"
OBSERVE_LIMITS = [
    f"EXECUTION__LIVE_TEST_DATE={OBSERVE_DATE}" if kv.startswith("EXECUTION__LIVE_TEST_DATE=")
    else kv
    for kv in LIVE_LIMITS
]


def test_observe_session_runs_the_live_bot_with_every_entry_blocked(session):
    session.env_file(REHEARSAL=0, OBSERVE=1)
    session.state["env"]["butterfly_spx_live_app"] = OBSERVE_LIMITS

    result, out = session.run("activate.sh")

    assert result.returncode == 0, out
    assert "verify fail=none" in out
    assert _up_files(session) == [*MID_WALK_FILES, "docker-compose.spx-live-observe.yml"]
    last = session.notifications().splitlines()[-1]
    assert "OBSERVE" in last and "no orders" in last and "1 fly max" not in last
    assert (session.dir / "VERIFIED").exists()
    assert_paper_never_changed(session)


def test_observe_session_stops_a_live_bot_that_could_still_trade(session):
    # The overlay did not apply: today's live-test date would let it enter. Fail closed.
    session.env_file(REHEARSAL=0, OBSERVE=1)

    result, out = session.run("activate.sh")

    assert result.returncode == 1
    assert f"live env lacks EXECUTION__LIVE_TEST_DATE={OBSERVE_DATE}" in out
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert not (session.dir / "VERIFIED").exists()
    assert_paper_never_changed(session)


def test_observe_is_refused_on_a_rehearsal(session):
    session.env_file(REHEARSAL=1, OBSERVE=1)

    result, out = session.run("activate.sh")

    assert result.returncode == 1
    assert "OBSERVE=1 is for the live container" in out
    assert not any(c[0] == "compose" and "up" in c for c in session.calls())
    assert_paper_never_changed(session)


@pytest.mark.parametrize(
    "values, reason",
    [
        ({"REHEARSAL": 0, "EXIT_PRICING": "mid_capped_ladder"}, "unknown EXIT_PRICING"),
        ({"REHEARSAL": 0, "ENTRY_PRICING": "bid"}, "unknown ENTRY_PRICING"),
        ({"REHEARSAL": 1, "EXIT_PRICING": "mid_walk"}, "not a rehearsal"),
        ({"REHEARSAL": 1, "ENTRY_PRICING": "mid_walk"}, "not a rehearsal"),
    ],
)
def test_bad_exit_pricing_aborts_before_anything_starts(session, values, reason):
    session.env_file(**values)
    result, out = session.run("activate.sh")
    assert result.returncode == 1
    assert reason in out and "NOT started" in session.notifications()
    assert not any(c[0] == "compose" for c in session.calls())
    assert not (session.dir / "ACTIVATED").exists()


def test_health_clears_blocked_entry_after_a_created_intent_and_warns_on_reblock(session):
    session.run("activate.sh")
    session.state["logs"] = json.dumps({"event": "entry_blocked_active_intent"})
    assert session.run("health.sh")[0].returncode == 1
    assert "entries BLOCKED" in session.notifications().splitlines()[-1]

    session.state["logs"] += "\n" + json.dumps({"event": "entry_intent_created"})
    result, out = session.run("health.sh")
    assert result.returncode == 0, out
    assert "health fail=none" in out
    assert session.notifications().count("health recovered") == 1
    session.run("health.sh")
    assert session.notifications().count("health recovered") == 1

    session.state["logs"] += "\n" + json.dumps({"event": "entry_blocked_active_intent"})
    assert session.run("health.sh")[0].returncode == 1
    assert "entries BLOCKED" in session.notifications().splitlines()[-1]
    assert session.notifications().count("entries BLOCKED") == 3  # includes recovered's 'was'
    assert_paper_never_changed(session)


@pytest.mark.parametrize("halt_first", [True, False])
def test_health_halt_stays_sticky_despite_entry_intent_recovery(session, halt_first):
    session.run("activate.sh")
    session.state["check_rc"] = 1
    events = ["entry_blocked_active_intent", "entry_intent_created"]
    events.insert(0 if halt_first else len(events), "monitor_stopped_unknown_broker_state")
    session.state["logs"] = "\n".join(json.dumps({"event": event}) for event in events)
    result, out = session.run("health.sh")
    assert result.returncode == 1, out
    assert "🚨" in session.notifications().splitlines()[-1]
    assert "HALTED on unknown broker state" in session.notifications().splitlines()[-1]
    assert "health recovered" not in session.notifications()


def test_health_noop_entry_loop_recovery_does_not_prove_the_intent_cleared(session):
    session.run("activate.sh")
    session.state["logs"] = "\n".join(json.dumps({"event": event}) for event in [
        "entry_blocked_active_intent", "entry_loop_recovered",
    ])
    assert session.run("health.sh")[0].returncode == 1
    assert "entries BLOCKED" in session.notifications().splitlines()[-1]


@pytest.mark.parametrize("halt", [False, True], ids=["warning", "halt"])
def test_health_retries_a_failed_problem_post_before_saving_state(session, halt):
    session.run("activate.sh")
    initial = session.notifications()
    session.state["check_rc"] = 1
    event = "monitor_stopped_unknown_broker_state" if halt else "entry_blocked_active_intent"
    session.state["logs"] = json.dumps({"event": event})
    result, out = session.run("health.sh", FAKE_NOTIFY_FAIL="1")
    assert result.returncode == 1, out
    assert "notify failed" in out
    assert session.notifications() == initial
    state = session.dir / "health.state"
    assert not state.exists() or not state.read_text().strip()
    assert not (session.dir / "health.alerted").exists()

    assert session.run("health.sh")[0].returncode == 1
    assert len(session.notifications().splitlines()) == len(initial.splitlines()) + 1
    assert state.read_text().strip()
    if halt:
        assert (session.dir / "health.alerted").read_text().strip()
    session.run("health.sh")  # normal dedup/repeat interval still applies after success
    assert len(session.notifications().splitlines()) == len(initial.splitlines()) + 1


def test_health_failed_halt_repeat_preserves_the_last_success_timestamp(session):
    session.run("activate.sh")
    session.state["check_rc"] = 1
    session.state["logs"] = json.dumps({"event": "monitor_stopped_unknown_broker_state"})
    session.run("health.sh")
    initial = session.notifications()
    state = (session.dir / "health.state").read_text()
    alerted = session.dir / "health.alerted"
    alerted.write_text("0\n")
    session.run("health.sh", FAKE_NOTIFY_FAIL="1")
    assert alerted.read_text() == "0\n"
    assert (session.dir / "health.state").read_text() == state
    assert session.notifications() == initial
    session.run("health.sh")
    assert "STILL UNRESOLVED" in session.notifications().splitlines()[-1]
    assert alerted.read_text() != "0\n"
    sent = session.notifications()
    session.run("health.sh")
    assert session.notifications() == sent


def test_health_failed_recovery_post_keeps_state_for_the_next_run(session):
    session.run("activate.sh")
    session.state["logs"] = json.dumps({"event": "entry_blocked_active_intent"})
    session.run("health.sh")
    previous = (session.dir / "health.state").read_text()
    session.state["logs"] += "\n" + json.dumps({"event": "entry_intent_created"})
    result, _ = session.run("health.sh", FAKE_NOTIFY_FAIL="1")
    assert result.returncode == 1
    assert (session.dir / "health.state").read_text() == previous
    assert "health recovered" not in session.notifications()
    assert session.run("health.sh")[0].returncode == 0
    assert session.notifications().count("health recovered") == 1
    session.run("health.sh")
    assert session.notifications().count("health recovered") == 1


def test_health_failed_restart_post_is_retried_before_saving_seen_count(session):
    session.run("activate.sh")
    session.state["restarts"] = {"butterfly_spx_live_app": 1}
    session.run("health.sh", FAKE_NOTIFY_FAIL="1")
    seen = session.dir / "restarts.seen"
    assert not seen.exists() or seen.read_text().strip() == "0"
    assert "restart 1 of at most 3" not in session.notifications()
    session.run("health.sh")
    assert seen.read_text().strip() == "1"
    assert session.notifications().count("restart 1 of at most 3") == 1
    session.run("health.sh")
    assert session.notifications().count("restart 1 of at most 3") == 1



def test_health_ready_alert_waits_for_two_matching_reads_and_recovers_once(session):
    session.run("activate.sh")
    initial = session.notifications()
    session.state["ready"] = {"status": "not_ready", "reason": "entry_loop_repeated_failures"}
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    assert session.notifications() == initial
    result, out = session.run("health.sh", CHECK_READY="1")
    assert result.returncode == 1, out
    assert "live bot NOT READY: entry_loop_repeated_failures" in session.notifications()
    assert "⚠️" in session.notifications().splitlines()[-1]
    sent = session.notifications()
    session.run("health.sh", CHECK_READY="1")
    assert session.notifications() == sent
    session.state["ready"] = {"status": "ready", "reason": None}
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    assert session.notifications().count("health recovered") == 1
    session.run("health.sh", CHECK_READY="1")
    assert session.notifications().count("health recovered") == 1


def test_health_ready_reason_change_restarts_the_two_run_confirmation(session):
    session.run("activate.sh")
    session.state["ready"] = {"status": "not_ready", "reason": "reason_a"}
    session.run("health.sh", CHECK_READY="1")
    session.state["ready"]["reason"] = "reason_b"
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    assert "NOT READY" not in session.notifications()
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 1
    assert "NOT READY: reason_b" in session.notifications()
    assert "NOT READY: reason_a" not in session.notifications()


@pytest.mark.parametrize("reason", [
    "starting", "shutting_down", "starting,shutting_down", "shutting_down,token_reload_unsafe",
])
def test_health_ready_ignores_lifecycle_reasons(session, reason):
    session.run("activate.sh")
    initial = session.notifications()
    session.state["ready"] = {"status": "not_ready", "reason": reason}
    for _ in range(3):
        assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    assert session.notifications() == initial


def test_health_ready_check_is_opt_in_and_disabling_it_breaks_the_streak(session):
    session.run("activate.sh")
    activation_calls = len(session.curl_calls())  # activation itself requires /ready
    session.state["ready"] = {"status": "not_ready", "reason": "token_reload_unsafe"}
    assert session.run("health.sh")[0].returncode == 0
    assert session.run("health.sh")[0].returncode == 0
    health_calls = session.curl_calls()[activation_calls:]
    assert not any(call[-1].endswith("/ready") for call in health_calls)
    session.run("health.sh", CHECK_READY="1")
    session.run("health.sh")
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    assert "NOT READY" not in session.notifications()


def test_health_ready_confirmation_is_scoped_to_the_container_run(session):
    session.run("activate.sh")
    session.state["ready"] = {"status": "not_ready", "reason": "token_reload_unsafe"}
    session.run("health.sh", CHECK_READY="1")
    session.state["started_at"] = "2026-11-20T12:00:00Z"
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    assert "NOT READY" not in session.notifications()
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 1
    assert "NOT READY: token_reload_unsafe" in session.notifications()


@pytest.mark.parametrize("problem", ["halt", "paper-changed"])
def test_health_ready_never_masks_a_halt_or_a_paper_change(session, problem):
    session.run("activate.sh")
    session.state["check_rc"] = 1
    session.state["ready"] = {"status": "not_ready", "reason": "token_reload_unsafe"}
    session.run("health.sh", CHECK_READY="1")
    if problem == "halt":
        session.state["logs"] = json.dumps({"event": "monitor_stopped_unknown_broker_state"})
        expected = "HALTED on unknown broker state"
    else:
        session.state["fingerprint"]["butterfly_spx_app"] = "changed"
        expected = "PAPER CONTAINER CHANGED"
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 1
    assert expected in session.notifications().splitlines()[-1]
    assert "NOT READY" not in session.notifications().splitlines()[-1]
    if problem == "paper-changed":
        session.state["fingerprint"]["butterfly_spx_app"] = PAPER_FINGERPRINT
        assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0


@pytest.mark.parametrize("gap", ["ready", "malformed", "unreachable"])
def test_health_ready_requires_consecutive_valid_not_ready_observations(session, gap):
    session.run("activate.sh")
    not_ready = {"status": "not_ready", "reason": "token_reload_unsafe"}
    session.state["ready"] = not_ready
    session.run("health.sh", CHECK_READY="1")
    if gap == "ready":
        session.state["ready"] = {"status": "ready", "reason": None}
    elif gap == "malformed":
        session.state["ready_body"] = "not json"
    else:
        session.state["ready_rc"] = 7
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    session.state["ready"] = not_ready
    session.state.pop("ready_body", None)
    session.state.pop("ready_rc", None)
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 0
    assert "NOT READY" not in session.notifications()
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 1
    assert "NOT READY: token_reload_unsafe" in session.notifications()


def test_health_confirmed_ready_warning_precedes_a_blocked_entry(session):
    session.run("activate.sh")
    session.state["ready"] = {"status": "not_ready", "reason": "token_reload_unsafe"}
    session.state["logs"] = json.dumps({"event": "entry_blocked_active_intent"})
    session.run("health.sh", CHECK_READY="1")
    assert "entries BLOCKED" in session.notifications().splitlines()[-1]
    session.run("health.sh", CHECK_READY="1")
    assert "NOT READY: token_reload_unsafe" in session.notifications().splitlines()[-1]


def test_health_failed_ready_warning_is_retried_on_the_next_confirmed_read(session):
    session.run("activate.sh")
    session.state["ready"] = {"status": "not_ready", "reason": "token_reload_unsafe"}
    session.run("health.sh", CHECK_READY="1")
    result, out = session.run("health.sh", CHECK_READY="1", FAKE_NOTIFY_FAIL="1")
    assert result.returncode == 1, out
    assert "notify failed" in out
    assert not (session.dir / "health.state").read_text().strip()
    assert session.run("health.sh", CHECK_READY="1")[0].returncode == 1
    assert session.notifications().count("NOT READY: token_reload_unsafe") == 1


# --- Review 2026-12-15 Phase 1B, finding 02: a guarded stop drains its own session -----

YESTERDAY = (dt.date.fromisoformat(TODAY) - dt.timedelta(days=1)).isoformat()
REHEARSAL_ENV = [
    "BUTTERFLY_INSTANCE_ROLE=live_rehearsal",
    "DATABASE__NAME=butterfly_guy_spx_live_rehearsal",
    "EXECUTION__PAPER_TRADING=true",
    "ALLOW_LIVE_TRADING=false",
    "EXECUTION__ALLOW_LIVE_TRADING=false",
]


def _live_env(**changes):
    env = dict(kv.split("=", 1) for kv in LIVE_LIMITS)
    env.update(changes)
    return [f"{key}={value}" for key, value in env.items()]


def _running_live(session, env, **session_env):
    session.state["running"]["butterfly_spx_live_app"] = True
    session.state["env"]["butterfly_spx_live_app"] = env
    session.env_file(**{"REHEARSAL": 0, **session_env})


GUARDED_STOPS = ["stop-live.sh", "closeout.sh"]
MISMATCHES = [
    # Codex's reproduction: session.env still names 12-14 while 12-15's bot runs.
    ({"DATE": YESTERDAY}, {}, f"EXECUTION__LIVE_TEST_DATE={YESTERDAY}"),
    ({}, {"EXECUTION__LIVE_TEST_DATE": YESTERDAY}, f"EXECUTION__LIVE_TEST_DATE={TODAY}"),
    ({}, {"BUTTERFLY_INSTANCE_ROLE": "live_rehearsal"}, "BUTTERFLY_INSTANCE_ROLE=live"),
    ({}, {"DATABASE__NAME": "butterfly_guy_spx_live_rehearsal"},
     "DATABASE__NAME=butterfly_guy_spx_live"),
    ({}, {"EXECUTION__PAPER_TRADING": "true"}, "EXECUTION__PAPER_TRADING=false"),
    # session.env says observe, but the running bot can still enter.
    ({"OBSERVE": 1}, {}, f"EXECUTION__LIVE_TEST_DATE={OBSERVE_DATE}"),
]
MISMATCH_IDS = ["stale-session-date", "stale-container", "role", "database", "mode", "observe"]


@pytest.mark.parametrize("script", GUARDED_STOPS)
@pytest.mark.parametrize("session_env,container_env,missing", MISMATCHES, ids=MISMATCH_IDS)
def test_guarded_stop_refuses_another_sessions_container(
    session, script, session_env, container_env, missing
):
    _running_live(session, _live_env(**container_env), **session_env)

    result, out = session.run(script)

    assert result.returncode == 1, out
    assert missing in out
    assert _db_tool_calls(session, "halt-entries") == []  # never drains the wrong session
    assert not [c for c in session.calls() if _is_stop(c)]
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert not (session.dir / "STOPPED").exists()
    last = session.notifications().splitlines()[-1]
    assert "REFUSED" in last and "not this session's" in last
    assert_paper_never_changed(session)


@pytest.mark.parametrize("script", GUARDED_STOPS)
def test_guarded_stop_refuses_an_unreadable_container(session, script):
    _running_live(session, _live_env())
    session.state["env"] = {"butterfly_spx_app": ["DATABASE__NAME=butterfly_guy"]}

    result, out = session.run(script)

    assert result.returncode == 1, out
    assert _db_tool_calls(session, "halt-entries") == []
    assert session.state["running"]["butterfly_spx_live_app"] is True


@pytest.mark.parametrize("script", GUARDED_STOPS)
def test_guarded_stop_refuses_a_container_replaced_during_its_checks(session, script):
    _running_live(session, _live_env())
    session.state["after_halt"] = {"ids": {"butterfly_spx_live_app": "replacement-id"}}

    result, out = session.run(script)

    assert result.returncode == 1, out
    assert "replaced" in out
    assert len(_db_tool_calls(session, "halt-entries")) == 1
    assert not [c for c in session.calls() if _is_stop(c)]
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert "REFUSED" in session.notifications().splitlines()[-1]


@pytest.mark.parametrize("script", GUARDED_STOPS)
@pytest.mark.parametrize(
    "session_env,container_env",
    [
        ({}, _live_env()),
        # A bot left running past its session (settlement not posted) is still stoppable.
        ({"DATE": YESTERDAY}, _live_env(EXECUTION__LIVE_TEST_DATE=YESTERDAY)),
        ({"OBSERVE": 1}, OBSERVE_LIMITS),
        ({"REHEARSAL": 1}, REHEARSAL_ENV),
    ],
    ids=["live", "late-session", "observe", "rehearsal"],
)
def test_guarded_stop_of_its_own_session_drains_that_session_and_stops(
    session, script, session_env, container_env
):
    session.state["running"]["butterfly_spx_live_app"] = True
    session.state["env"]["butterfly_spx_live_app"] = container_env
    session.env_file(**{"REHEARSAL": 0, **session_env})

    result, out = session.run(script)

    assert result.returncode == 0, out
    halts = _db_tool_calls(session, "halt-entries")
    assert len(halts) == 1
    assert halts[0][-2:] == ["--date", session_env.get("DATE", TODAY)]
    db = "butterfly_guy_spx_live_rehearsal" if "REHEARSAL" in session_env else (
        "butterfly_guy_spx_live"
    )
    assert halts[0][halts[0].index("--db") + 1] == db
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert (session.dir / "STOPPED").exists()
    assert_paper_never_changed(session)


@pytest.mark.parametrize("script", GUARDED_STOPS)
def test_a_rehearsal_stop_drains_only_todays_session(session, script):
    """A rehearsal has no live-test date: its entries use today's session."""
    _running_live(session, REHEARSAL_ENV, REHEARSAL=1, DATE=YESTERDAY)

    result, out = session.run(script)

    assert result.returncode == 1, out
    assert "rehearsal" in out and YESTERDAY in out
    assert _db_tool_calls(session, "halt-entries") == []
    assert session.state["running"]["butterfly_spx_live_app"] is True


def test_forced_stop_still_stops_another_sessions_container(session):
    """FORCE=1 is the operator's emergency override; it skips every guard."""
    _running_live(session, _live_env(EXECUTION__LIVE_TEST_DATE=YESTERDAY))

    result, out = session.run("stop-live.sh", FORCE="1")

    assert result.returncode == 0, out
    assert _db_tool_calls(session, "halt-entries") == []
    assert session.state["running"]["butterfly_spx_live_app"] is False


def test_closeout_with_a_failed_entry_halt_fails_and_leaves_live_running(session):
    """Codex: close-out exited 0 when the halt itself failed."""
    session.run("activate.sh")
    session.state["halt_rc"] = 1
    checks = len(_db_tool_calls(session, "check"))

    result, out = session.run("closeout.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert len(_db_tool_calls(session, "check")) == checks
    last = session.notifications().splitlines()[-1]
    assert "entry halt FAILED" in last and "not flat yet" not in last


def test_closeout_drained_but_not_flat_stays_a_deliberate_hold(session):
    session.run("activate.sh")
    session.state["check_rc"] = 3

    result, out = session.run("closeout.sh")

    assert result.returncode == 0, out  # unchanged: e.g. settlement not posted yet
    assert session.state["running"]["butterfly_spx_live_app"] is True
    last = session.notifications().splitlines()[-1]
    assert "not flat yet" in last and "new entries halted" in last


# --- Review 2026-12-15 Phase 1C, finding 02: the stop acts on what was verified -------


@pytest.mark.parametrize("script", GUARDED_STOPS)
def test_guarded_stop_stops_the_verified_container_by_id(session, script):
    _running_live(session, _live_env())

    result, out = session.run(script)

    assert result.returncode == 0, out
    stops = [c for c in session.calls() if _is_stop(c)]
    assert stops == [["stop", "butterfly_spx_live_app-id"]]  # never by service name
    assert session.state["running"]["butterfly_spx_live_app"] is False
    assert (session.dir / "STOPPED").exists()
    assert_paper_never_changed(session)


def test_stop_live_never_stops_a_container_that_replaced_the_verified_one(session):
    """Codex: replaced while the logs were saved, after the last identity check."""
    _running_live(session, _live_env())
    session.state["after_logs"] = {"ids": {"butterfly_spx_live_app": "replacement-id"}}

    result, out = session.run("stop-live.sh")

    assert result.returncode == 1, out
    assert [c for c in session.calls() if _is_stop(c)] == [["stop", "butterfly_spx_live_app-id"]]
    assert session.state["running"]["butterfly_spx_live_app"] is True  # B: never stopped
    assert not (session.dir / "STOPPED").exists()
    assert "did not stop" in session.notifications().splitlines()[-1]


@pytest.mark.parametrize("script", GUARDED_STOPS)
def test_guarded_stop_fails_when_docker_cannot_say_what_is_running(session, script):
    """Codex: a failed `docker ps` read as 0 running containers, so exit 0."""
    _running_live(session, _live_env())
    session.state["ps_rc"] = 1

    result, out = session.run(script)

    assert result.returncode == 1, out
    assert "nothing to close out" not in out and "live container not running" not in out
    assert _db_tool_calls(session, "halt-entries") == []
    assert not [c for c in session.calls() if _is_stop(c)]
    assert "Docker" in session.notifications().splitlines()[-1]


@pytest.mark.parametrize("failure", ["broker_rc", "check_rc"])
def test_closeout_that_cannot_read_flatness_fails_instead_of_waiting(session, failure):
    """Codex: an auth failure or DB outage read as "not flat yet" with exit 0."""
    session.run("activate.sh")
    session.state[failure] = 1

    result, out = session.run("closeout.sh")

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    last = session.notifications().splitlines()[-1]
    assert "could not read" in last and "not flat yet" not in last


@pytest.mark.parametrize("failure", ["broker_rc", "check_rc"])
def test_closeout_that_reads_an_open_position_waits_with_exit_0(session, failure):
    session.run("activate.sh")
    session.state[failure] = 3

    result, out = session.run("closeout.sh")

    assert result.returncode == 0, out
    assert session.state["running"]["butterfly_spx_live_app"] is True
    assert "not flat yet" in session.notifications().splitlines()[-1]


# --- Review 2026-12-15 Phase 1D, finding 02: only a verified stop is bound to an id ----

REPLACEMENT_RUNNING = {
    "running": {"butterfly_spx_app": True, "butterfly_spx_live_app": True,
                "butterfly_spx_live_app_old": False},
    "ids": {"butterfly_spx_live_app_old": "butterfly_spx_live_app-id",
            "butterfly_spx_live_app": "replacement-id"},
}


def test_forced_stop_ignores_an_inherited_live_id(session):
    """Codex 02D: LIVE_ID from the caller's environment chose the FORCE=1 stop target."""
    _running_live(session, _live_env())

    result, out = session.run("stop-live.sh", FORCE="1", LIVE_ID="unrelated")

    assert result.returncode == 0, out
    assert not [c for c in session.calls() if c[0] == "stop"]
    assert any(c[0] == "compose" and "stop" in c for c in session.calls())
    assert session.state["running"]["butterfly_spx_live_app"] is False


def test_activation_rollback_ignores_an_inherited_live_id(session):
    session.state["ready"] = {"status": "not_ready", "reason": "starting"}

    result, out = session.run("activate.sh", LIVE_ID="unrelated")

    assert result.returncode == 1, out
    assert not [c for c in session.calls() if c[0] == "stop"]
    assert session.state["running"]["butterfly_spx_live_app"] is False  # stopped by service


@pytest.mark.parametrize("script", GUARDED_STOPS)
def test_guarded_stop_ignores_an_inherited_live_id(session, script):
    _running_live(session, _live_env())

    result, out = session.run(script, LIVE_ID="unrelated")

    assert result.returncode == 0, out
    assert [c for c in session.calls() if c[0] == "stop"] == [["stop", "butterfly_spx_live_app-id"]]


@pytest.mark.parametrize("script", GUARDED_STOPS)
def test_stop_is_not_reported_while_a_replacement_runs_under_the_live_name(session, script):
    """Codex 02E: the verified container stopped, but another now runs as the live bot."""
    _running_live(session, _live_env())
    session.state["after_stop"] = REPLACEMENT_RUNNING

    result, out = session.run(script)

    assert result.returncode == 1, out
    assert session.state["running"]["butterfly_spx_live_app"] is True  # left untouched
    assert [c for c in session.calls() if c[0] == "stop"] == [["stop", "butterfly_spx_live_app-id"]]
    assert not (session.dir / "STOPPED").exists()  # health keeps watching
    assert "different container" in session.notifications().splitlines()[-1]


# --- Review 2026-12-15 Finding 08: independent approved-account salted digest guard ---


def test_activation_verifies_approved_account_digest_across_host_flat_and_live(session):
    digest = "a" * 32 + ":" + "b" * 64
    approved = session.dir.parent / "live-approved-account.sha256"
    approved.write_text(f"{digest}\n", encoding="utf-8")
    session.state["env"]["butterfly_spx_live_app"] = _live_env(
        LIVE_APPROVED_ACCOUNT_DIGEST_PATH="/run/butterfly/live-approved-account.sha256"
    )
    session.state["logs"] += (
        f'\n{{"event": "approved_account_verified", "digest": "{digest}"}}\n'
    )

    result, out = session.run("activate.sh")

    assert result.returncode == 0, out
    exec_calls = [c for c in session.calls() if c[0] == "exec"]
    assert any("--approved-account-digest" in c and digest in c for c in exec_calls)
    compose_up = [c for c in session.calls() if c[0] == "compose" and "up" in c]
    assert compose_up and any(
        "docker-compose.spx-live-approved-account.yml" in part for part in compose_up[0]
    )


def test_activation_aborts_on_approved_account_digest_mismatch(session):
    digest = "a" * 32 + ":" + "b" * 64
    wrong = "a" * 32 + ":" + "c" * 64
    approved = session.dir.parent / "live-approved-account.sha256"
    approved.write_text(f"{digest}\n", encoding="utf-8")
    session.state["broker_digest"] = wrong

    result, out = session.run("activate.sh")

    assert result.returncode == 1
    assert "approved account digest mismatch" in out
    assert not (session.dir / "ACTIVATED").exists()


def test_activation_aborts_when_approved_account_required_but_missing(session):
    result, out = session.run("activate.sh", REQUIRE_APPROVED_ACCOUNT="1")

    assert result.returncode == 1
    assert "approved account digest file" in out and "missing" in out
    assert not (session.dir / "ACTIVATED").exists()


def test_rehearsal_ignores_approved_account_digest_file(session):
    digest = "a" * 32 + ":" + "b" * 64
    approved = session.dir.parent / "live-approved-account.sha256"
    approved.write_text(f"{digest}\n", encoding="utf-8")
    session.env_file(REHEARSAL=1)
    session.state["mount"] = str(session.dir.parent / "data" / "chains-live-rehearsal")

    result, out = session.run("activate.sh", dry_run=True)

    assert result.returncode == 0, out
    exec_calls = [c for c in session.calls() if c[0] == "exec"]
    assert not any("--approved-account-digest" in c for c in exec_calls)
    assert "docker-compose.spx-live-approved-account.yml" not in out


# --- Session lifecycle scripts and textfile metrics (operator surfaces, 2026-12-20) ---


def _approve_account(session):
    digest = "a" * 32 + ":" + "b" * 64
    (session.dir.parent / "live-approved-account.sha256").write_text(f"{digest}\n")
    return digest


def _checksum(session):
    subprocess.run(
        "sha256sum README.md notify.py session.env *.sh > activation.sha256",
        shell=True, cwd=session.dir, check=True,
    )


def test_preflight_passes_read_only(session):
    _approve_account(session)
    _checksum(session)

    result, out = session.run("preflight.sh")

    assert result.returncode == 0, out
    assert "preflight passed" in out
    assert session.notifications() == ""
    assert not (session.dir / "REFUSED").exists()
    assert not [c for c in session.calls() if c[0] in {"stop"} or "up" in c]


def test_full_preflight_failure_marks_refused_but_early_does_not(session):
    _checksum(session)  # no approved-account digest file: a live session refuses

    early, out = session.run("preflight.sh", "--early")
    assert early.returncode == 1, out
    assert "approved account digest missing" in session.notifications()
    assert not (session.dir / "REFUSED").exists()

    full, out = session.run("preflight.sh")
    assert full.returncode == 1, out
    assert (session.dir / "REFUSED").exists()


def test_preflight_refuses_changed_files(session):
    _approve_account(session)
    _checksum(session)
    with open(session.dir / "session.env", "a") as f:
        f.write("OBSERVE=1\n")

    result, out = session.run("preflight.sh")

    assert result.returncode == 1, out
    assert "preflight failed" in session.notifications()


def test_activation_abort_marks_refused_and_writes_metrics(session, tmp_path):
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    session.state["running"]["butterfly_spx_app"] = False

    result, out = session.run("activate.sh", TEXTFILE_DIR=str(metrics))

    assert result.returncode == 1, out
    assert (session.dir / "REFUSED").exists()
    markers = (metrics / f"spx_live_{TODAY.replace('-', '')}_markers.prom").read_text()
    assert f'butterfly_spx_live_marker{{session_date="{TODAY}",marker="refused"}} 1' in markers
    assert 'marker="activated"} 0' in markers


def test_activation_already_attempted_is_not_refused(session):
    (session.dir / "ACTIVATED").touch()

    result, out = session.run("activate.sh")

    assert result.returncode == 1 and "already attempted" in out
    assert not (session.dir / "REFUSED").exists()


def test_health_heartbeat_keeps_exit_status(session, tmp_path):
    metrics = tmp_path / "metrics"
    metrics.mkdir()
    heartbeat = metrics / f"spx_live_{TODAY.replace('-', '')}_health.prom"

    quiet, out = session.run("health.sh", TEXTFILE_DIR=str(metrics))  # not activated
    assert quiet.returncode == 0, out
    assert "butterfly_spx_live_health_last_run_timestamp_seconds" in heartbeat.read_text()
    assert "_last_exit_code{" in heartbeat.read_text()
    assert heartbeat.read_text().rstrip().endswith(" 0")

    (session.dir / "ACTIVATED").touch()
    (session.dir / "VERIFIED").touch()
    down, out = session.run("health.sh", TEXTFILE_DIR=str(metrics))  # live not running
    assert down.returncode == 1, out
    assert heartbeat.read_text().rstrip().endswith(" 1")
    assert not list(metrics.glob(".*"))  # no temp files left behind


def test_metrics_never_fail_a_script(session, tmp_path):
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("")

    result, out = session.run("health.sh", TEXTFILE_DIR=str(blocked))

    assert result.returncode == 0, out


def test_capture_writes_evidence_mid_session(session):
    session.state["running"]["butterfly_spx_live_app"] = True
    (session.dir / "ACTIVATED").touch()
    (session.dir / "VERIFIED").touch()

    result, out = session.run("capture.sh")

    assert result.returncode == 0, out
    captures = list(session.dir.glob("capture-*"))
    assert len(captures) == 1
    assert (captures[0] / "paired-report.md").read_text().startswith("# paired report")
    assert (captures[0] / "evidence.redacted.json").exists()
    assert_paper_never_changed(session)


def test_capture_and_after_close_skip_a_refused_session(session):
    for script in ("capture.sh", "after-close.sh"):
        result, out = session.run(script)
        assert result.returncode == 0, out
        assert "never activated" in out
    assert session.notifications() == ""


def test_after_close_alerts_when_live_never_stopped(session):
    (session.dir / "ACTIVATED").touch()
    (session.dir / "VERIFIED").touch()

    result, out = session.run("after-close.sh")

    assert result.returncode == 1, out
    assert "after-close audit failed" in session.notifications()
