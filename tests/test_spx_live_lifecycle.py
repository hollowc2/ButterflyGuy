"""Session lifecycle scripts: prepare.sh renders the dated units, arm.sh installs them only
whole, disarm.sh refuses mid-session, status.sh reports what is missing.

Fake `systemctl`, `loginctl` and `docker` on PATH keep their state in JSON, so the scripts
run end to end without systemd or Docker.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path("deploy/spx-live")
CAND = "sha256:" + "c" * 64
PST_DAY = "2027-03-09"  # Tuesday before DST starts (03-14)
PDT_DAY = "2027-06-08"  # Tuesday in daylight time
KINDS = ["preflight", "activate", "health", "preclose-capture", "postclose-capture",
         "closeout", "after-close"]

FAKE_SYSTEMCTL = r'''
import json, os, sys
path = os.environ["FAKE_SYSTEMD_STATE"]
state = json.load(open(path)) if os.path.exists(path) else {"enabled": []}
args = [a for a in sys.argv[1:] if a != "--user"]
with open(os.environ["FAKE_SYSTEMD_CALLS"], "a") as f:
    f.write(json.dumps(args) + "\n")
unit_dir = os.environ["UNIT_DIR"]
dead = set(os.environ.get("FAKE_DEAD_TIMERS", "").split())
cmd = args[0]
if cmd == "daemon-reload":
    pass
elif cmd in ("enable", "disable"):
    units = [a for a in args[1:] if not a.startswith("-")]
    for unit in units:
        if cmd == "enable":
            if not os.path.exists(os.path.join(unit_dir, unit)):
                print(f"Unit {unit} not found", file=sys.stderr)
                sys.exit(1)
            if unit not in state["enabled"]:
                state["enabled"].append(unit)
        elif unit in state["enabled"]:
            state["enabled"].remove(unit)
elif cmd == "is-enabled":
    unit = args[1]
    installed = os.path.exists(os.path.join(unit_dir, unit))
    print("enabled" if installed and unit in state["enabled"] else "disabled")
elif cmd == "is-active":
    unit = args[1]
    print("active" if unit in state["enabled"] and unit not in dead else "inactive")
elif cmd == "show":
    unit, prop = args[1], args[args.index("-p") + 1]
    if prop == "NextElapseUSecRealtime":
        if unit in state["enabled"] and unit not in dead:
            print("Tue 2027-03-09 06:35:00 PST")
        else:
            print("")
    elif prop == "Result":
        print("success")
json.dump(state, open(path, "w"))
'''

FAKE_DOCKER = r'''
import os, sys
args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    sys.exit(0 if args[2] in os.environ.get("FAKE_IMAGES", "").split() else 1)
if args[0] == "ps":
    sys.exit(0)
sys.exit(0)
'''


@pytest.fixture
def lifecycle(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "systemctl").write_text(f"#!{sys.executable}\n{FAKE_SYSTEMCTL}")
    (bin_dir / "docker").write_text(f"#!{sys.executable}\n{FAKE_DOCKER}")
    (bin_dir / "loginctl").write_text('#!/bin/sh\necho "${FAKE_LINGER:-yes}"\n')
    # notify.py posts to Discord; everything else run through $PY is real Python.
    (bin_dir / "fake-python").write_text(
        f'#!/bin/sh\ncase "$1" in -c|-) exec {sys.executable} "$@";; esac\n'
        f'echo "$2" >> {tmp_path}/notify.log\n'
    )
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    rel = tmp_path / "rel"
    (rel / "tools").mkdir(parents=True)
    infra = tmp_path / "infra"
    infra.mkdir()
    (infra / ".env").write_text(f"SCHWAB_GATEWAY_TOKEN_DIR={tmp_path}\n")
    unit_dir = tmp_path / "units"
    releases = tmp_path / "releases"
    releases.mkdir()

    class Lifecycle:
        root = tmp_path
        units = unit_dir
        notify_log = tmp_path / "notify.log"
        systemd_state = tmp_path / "systemd.json"
        metrics = tmp_path / "metrics"

        def __init__(self):
            self.dir = None
            self.new(PST_DAY)

        def new(self, day, name=None, **values):
            self.day = day
            self.dir = releases / (name or f"spx-live-{day.replace('-', '')}-abc1234")
            shutil.copytree(SCRIPTS, self.dir, dirs_exist_ok=True)
            settings = {"DATE": day, "REL": rel, "CAND": CAND, "REHEARSAL": 0, **values}
            (self.dir / "session.env").write_text(
                "".join(f"{k}={v}\n" for k, v in settings.items())
            )
            return self.dir

        def run(self, script, *args, **extra):
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "ROOT": str(tmp_path),
                "INFRA": str(infra),
                "PY": str(bin_dir / "fake-python"),
                "UNIT_DIR": str(unit_dir),
                "TEXTFILE_DIR": str(self.metrics),
                "FAKE_IMAGES": CAND,
                "FAKE_SYSTEMD_STATE": str(self.systemd_state),
                "FAKE_SYSTEMD_CALLS": str(tmp_path / "systemd-calls.log"),
                "DRY_RUN": "0",
                **extra,
            }
            return subprocess.run(
                ["bash", str(self.dir / script), *args], env=env, capture_output=True, text=True
            )

        def timer(self, kind):
            return f"spx-live-{kind}-{self.day.replace('-', '')}.timer"

        def prepared(self, name):
            return (self.dir / "prepared-units" / name).read_text()

        def installed(self):
            return sorted(p.name for p in unit_dir.glob("*")) if unit_dir.exists() else []

        def notifications(self):
            return self.notify_log.read_text() if self.notify_log.exists() else ""

        def metric_file(self, part):
            path = self.metrics / f"spx_live_{self.day.replace('-', '')}_{part}.prom"
            return path.read_text() if path.exists() else None

    return Lifecycle()


def calendar(text):
    return next(line for line in text.splitlines() if line.startswith("OnCalendar="))


def test_prepare_renders_pst_schedule_in_utc(lifecycle):
    result = lifecycle.run("prepare.sh")
    assert result.returncode == 0, result.stderr
    expect = {
        "preflight": "14:20", "activate": "14:35", "preclose-capture": "20:55",
        "postclose-capture": "21:10", "closeout": "21:45", "after-close": "21:50",
    }
    for kind, utc in expect.items():
        assert calendar(lifecycle.prepared(lifecycle.timer(kind))) == (
            f"OnCalendar={PST_DAY} {utc}:00 UTC"
        )
    assert calendar(lifecycle.prepared(lifecycle.timer("health"))) == (
        f"OnCalendar={PST_DAY} 14..23:00/2:00 UTC"
    )
    activate = lifecycle.prepared("spx-live-activate-20270309.service")
    assert f"ExecStartPre={lifecycle.dir}/preflight.sh\n" in activate
    assert f"ExecStart={lifecycle.dir}/activate.sh\n" in activate
    assert "preflight.sh --early" in lifecycle.prepared("spx-live-preflight-20270309.service")
    assert len(list((lifecycle.dir / "prepared-units").glob("*.timer"))) == 7
    assert "06:35 PT (14:35 UTC)" in result.stdout
    check = subprocess.run(
        ["sha256sum", "--check", "--quiet", "activation.sha256"], cwd=lifecycle.dir
    )
    assert check.returncode == 0
    assert lifecycle.installed() == []  # prepare never installs


def test_prepare_follows_daylight_time_and_closeout_override(lifecycle):
    lifecycle.new(PDT_DAY, CLOSEOUT_PT="13:15")
    result = lifecycle.run("prepare.sh")
    assert result.returncode == 0, result.stderr
    assert calendar(lifecycle.prepared(lifecycle.timer("activate"))).endswith(" 13:35:00 UTC")
    assert calendar(lifecycle.prepared(lifecycle.timer("closeout"))).endswith(" 20:15:00 UTC")
    assert calendar(lifecycle.prepared(lifecycle.timer("after-close"))).endswith(" 20:20:00 UTC")
    assert calendar(lifecycle.prepared(lifecycle.timer("health"))).endswith(" 13..22:00/2:00 UTC")


@pytest.mark.parametrize(
    ("day", "name", "extra", "reason"),
    [
        (PST_DAY, "spx-live-20270310-abc1234", {}, "must be named spx-live-20270309"),
        ("2027-01-01", None, {}, "not a full trading day"),
        ("2027-11-26", None, {}, "not a full trading day"),  # day after Thanksgiving
        ("2020-01-07", None, {}, "in the past"),
        (PST_DAY, None, {"FAKE_IMAGES": ""}, "image"),
        (PST_DAY, None, {"ENTRY_PRICING": "limit"}, "unknown ENTRY_PRICING"),
    ],
)
def test_prepare_refuses(lifecycle, day, name, extra, reason):
    values = {k: v for k, v in extra.items() if k != "FAKE_IMAGES"}
    env = {k: v for k, v in extra.items() if k == "FAKE_IMAGES"}
    lifecycle.new(day, name=name, **values)
    result = lifecycle.run("prepare.sh", **env)
    assert result.returncode == 1
    assert reason in result.stderr
    assert not (lifecycle.dir / "prepared-units").exists()


def test_arm_installs_enables_and_records(lifecycle):
    lifecycle.metrics.mkdir()
    assert lifecycle.run("prepare.sh").returncode == 0
    result = lifecycle.run("arm.sh", "Owner approved the 2027-03-09 session")
    assert result.returncode == 0, result.stderr
    assert len(lifecycle.installed()) == 14
    state = json.loads(lifecycle.systemd_state.read_text())
    assert sorted(state["enabled"]) == sorted(lifecycle.timer(k) for k in KINDS)
    arming = json.loads((lifecycle.dir / "arming-result.json").read_text())
    assert arming["session_date"] == PST_DAY and len(arming["next_elapse"]) == 7
    assert "Owner approved the 2027-03-09 session" in (
        lifecycle.dir / "owner-approval.log"
    ).read_text()
    assert lifecycle.notifications().strip().splitlines() == [
        "✅ **SPX Live — ARMED**",
        "Tue, Mar 09, 2027",
        "**Schedule**  06:35–13:45 PT",
        "**Pricing**  Entry Mid-walk · Exit Mid-walk",
        "**Timers**  7/7 enabled",
        f"**Image**  `{CAND[7:19]}`",
    ]
    armed = lifecycle.metric_file("arming")
    assert 'butterfly_spx_live_session_timers_armed{session_date="2027-03-09"} 7' in armed
    assert "butterfly_spx_live_session_window_start_seconds" in armed
    assert 'marker="activated"} 0' in lifecycle.metric_file("markers")
    status = lifecycle.run("status.sh")
    assert status.returncode == 0, status.stdout
    assert "Status: OK" in status.stdout


def test_arm_requires_approval_linger_and_untouched_files(lifecycle):
    assert lifecycle.run("prepare.sh").returncode == 0
    assert "usage" in lifecycle.run("arm.sh").stderr
    assert "Linger is off" in lifecycle.run("arm.sh", "ok", FAKE_LINGER="no").stderr
    with open(lifecycle.dir / "session.env", "a") as f:
        f.write("OBSERVE=1\n")
    assert "does not verify" in lifecycle.run("arm.sh", "ok").stderr
    assert lifecycle.installed() == []
    assert not (lifecycle.dir / "owner-approval.log").exists()


def test_arm_rolls_back_when_a_timer_does_not_schedule(lifecycle):
    assert lifecycle.run("prepare.sh").returncode == 0
    result = lifecycle.run("arm.sh", "ok", FAKE_DEAD_TIMERS=lifecycle.timer("health"))
    assert result.returncode == 1
    assert "rolled back" in result.stderr
    assert lifecycle.installed() == []
    assert json.loads(lifecycle.systemd_state.read_text())["enabled"] == []
    assert "arming FAILED" in lifecycle.notifications()
    assert not (lifecycle.dir / "arming-result.json").exists()


def test_arm_dry_run_and_double_arm(lifecycle):
    assert lifecycle.run("prepare.sh").returncode == 0
    dry = lifecycle.run("arm.sh", "ok", DRY_RUN="1")
    assert dry.returncode == 0, dry.stderr
    assert "DRY_RUN: systemctl --user enable --now" in dry.stdout
    assert lifecycle.installed() == []
    assert lifecycle.run("arm.sh", "ok").returncode == 0
    again = lifecycle.run("arm.sh", "ok")
    assert again.returncode == 1 and "already installed" in again.stderr
    assert "already installed; disarm.sh first" in lifecycle.run("prepare.sh").stderr


def test_status_reports_unarmed_session(lifecycle):
    assert lifecycle.run("prepare.sh").returncode == 0
    status = lifecycle.run("status.sh")
    assert status.returncode == 1
    assert "NOT INSTALLED" in status.stdout and "Status: ATTENTION" in status.stdout


def test_disarm_refuses_mid_session_unless_forced(lifecycle):
    lifecycle.metrics.mkdir()
    assert lifecycle.run("prepare.sh").returncode == 0
    assert lifecycle.run("arm.sh", "ok").returncode == 0
    (lifecycle.dir / "ACTIVATED").touch()
    refused = lifecycle.run("disarm.sh")
    assert refused.returncode == 1 and "must keep running" in refused.stderr
    assert len(lifecycle.installed()) == 14
    forced = lifecycle.run("disarm.sh", FORCE="1")
    assert forced.returncode == 0, forced.stderr
    assert lifecycle.installed() == []
    assert lifecycle.notifications().strip().endswith(
        "🗓️ **SPX Live — DISARMED**\nTue, Mar 09, 2027\n**Timers**  7 removed"
    )
    assert "timers_armed{session_date=\"2027-03-09\"} 0" in lifecycle.metric_file("arming")
    assert 'marker="activated"} 1' in lifecycle.metric_file("markers")


def test_disarm_after_stop_needs_no_force(lifecycle):
    assert lifecycle.run("prepare.sh").returncode == 0
    assert lifecycle.run("arm.sh", "ok").returncode == 0
    (lifecycle.dir / "ACTIVATED").touch()
    (lifecycle.dir / "STOPPED").touch()
    assert lifecycle.run("disarm.sh").returncode == 0
    assert lifecycle.installed() == []
