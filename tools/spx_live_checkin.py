#!/usr/bin/env python3
"""Nightly check-in: is the next SPX live session actually armed?

Runs on Helios from a user timer (infra/systemd/spx-live-checkin.timer) at 18:00 and 05:45
America/Los_Angeles, every day.

- Evening (before noon PT counts as morning): for the next trading day, posts to the
  SPX-live Discord channel one of ARMED, NOT ARMED (with every problem found), or "no live
  session prepared". Nights before a non-trading day post nothing.
- Morning: for today's session, posts only when it is prepared but NOT ARMED: a last
  warning before the 06:20 PT preflight.
- NOT ARMED also sends a secondary copy to Telegram.

It checks the session independently of the session's own scripts: the release directory
(`spx-live-<YYYYMMDD>-<sha7>`), its checksums, each dated timer (installed, identical to
the prepared copy, enabled, scheduled), the image, Linger, and the Schwab refresh token's
expiry against the session's close-out. Read-only apart from the Discord post and a
Prometheus textfile metric (the check-in's own heartbeat and verdict).

    /opt/butterflyguy/.venv/bin/python tools/spx_live_checkin.py            # post
    /opt/butterflyguy/.venv/bin/python tools/spx_live_checkin.py --dry-run  # print only
"""

from __future__ import annotations

import argparse
import datetime as dt
import filecmp
import json
import os
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from butterfly_guy.core.time_utils import is_trading_day

PACIFIC = ZoneInfo("America/Los_Angeles")
KINDS = (
    "preflight", "activate", "health", "preclose-capture", "postclose-capture",
    "closeout", "after-close",
)
TOKEN_QUERY = 'schwab_gateway_refresh_token_expires_timestamp_seconds{job="schwab_gateway"}'
NONE, NOT_ARMED, ARMED = -1, 0, 1

Runner = Callable[[Sequence[str], Path | None], tuple[int, str]]


def run(argv: Sequence[str], cwd: Path | None = None) -> tuple[int, str]:
    try:
        done = subprocess.run(
            list(argv), cwd=cwd, capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return done.returncode, done.stdout.strip()


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines without running the file (session.env is sourced by bash)."""
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


@dataclass
class Session:
    directory: Path
    settings: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    installed: int = 0
    next_activate: str = ""

    @property
    def name(self) -> str:
        return self.directory.name


def check_session(
    directory: Path,
    day: dt.date,
    unit_dir: Path,
    runner: Runner,
    token_expires: float | None,
) -> Session:
    session = Session(directory)
    problems = session.problems
    try:
        session.settings = read_env(directory / "session.env")
    except OSError as exc:
        problems.append(f"session.env unreadable ({exc.strerror})")
        return session
    settings = session.settings
    if settings.get("DATE") != day.isoformat():
        problems.append(f"session.env DATE is {settings.get('DATE')!r}, not {day}")
    stamp = day.strftime("%Y%m%d")
    timers = [f"spx-live-{kind}-{stamp}.timer" for kind in KINDS]
    prepared = directory / "prepared-units"
    if not (directory / "activation.sha256").exists():
        problems.append("no activation.sha256 (prepare.sh never ran)")
    elif runner(["sha256sum", "--check", "--quiet", "activation.sha256"], directory)[0] != 0:
        problems.append("checksums FAILED (files changed after prepare.sh)")

    missing: list[str] = []
    for timer in timers:
        kind = timer.removeprefix("spx-live-").removesuffix(f"-{stamp}.timer")
        installed = unit_dir / timer
        if not installed.exists():
            missing.append(kind)
            continue
        # Unit names carry only the date, so a unit counts for this session only when it is
        # this session's prepared copy (not another prep's for the same day).
        differs = [
            unit for unit in (timer, timer.removesuffix(".timer") + ".service")
            if not (prepared / unit).exists()
            or not (unit_dir / unit).exists()
            or not filecmp.cmp(prepared / unit, unit_dir / unit, shallow=False)
        ]
        if differs:
            problems.extend(
                f"installed {unit} differs from this session's prepared copy" for unit in differs
            )
            continue
        session.installed += 1
        enabled = runner(["systemctl", "--user", "is-enabled", timer], None)[1]
        active = runner(["systemctl", "--user", "is-active", timer], None)[1]
        upcoming = runner(
            ["systemctl", "--user", "show", timer, "-p", "NextElapseUSecRealtime", "--value"],
            None,
        )[1]
        if enabled != "enabled" or active != "active" or not upcoming:
            problems.append(f"{kind} timer {enabled or '?'}/{active or '?'}, next={upcoming or 'none'}")
        if kind == "activate":
            session.next_activate = upcoming
    if missing:
        problems.append(
            "timers NOT INSTALLED: " + ", ".join(missing)
            if len(missing) < len(KINDS) else "no timers installed (arm.sh never ran)"
        )

    image = settings.get("CAND", "")
    if not image or runner(["docker", "image", "inspect", image], None)[0] != 0:
        problems.append(f"live image {image[:19] or '?'} missing")
    user = os.environ.get("USER") or runner(["id", "-un"], None)[1]
    if runner(["loginctl", "show-user", user, "-p", "Linger", "--value"], None)[1] != "yes":
        problems.append(f"Linger is off for {user}; timers stop at logout")
    for marker in ("ACTIVATED", "REFUSED", "STOPPED"):
        if (directory / marker).exists():
            problems.append(f"{marker} marker already present")

    closeout = settings.get("CLOSEOUT_PT", "13:45")
    try:
        hour, minute = (int(part) for part in closeout.split(":"))
        ends = dt.datetime.combine(day, dt.time(hour, minute), PACIFIC)
    except ValueError:
        problems.append(f"CLOSEOUT_PT {closeout!r} is not HH:MM")
        ends = dt.datetime.combine(day, dt.time(13, 45), PACIFIC)
    if token_expires is not None and token_expires <= ends.timestamp():
        expiry = dt.datetime.fromtimestamp(token_expires, PACIFIC)
        problems.append(
            f"Schwab refresh token expires {expiry:%a %m-%d %H:%M} PT, before close-out; re-auth first"
        )
    return session


def token_expiry(prometheus_url: str) -> float | None:
    url = f"{prometheus_url.rstrip('/')}/api/v1/query?" + urllib.parse.urlencode(
        {"query": TOKEN_QUERY}
    )
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            result = json.load(response)["data"]["result"]
        return float(result[0]["value"][1]) if result else None
    except (OSError, ValueError, KeyError, IndexError):
        return None


def describe(session: Session, token_expires: float | None) -> str:
    settings = session.settings
    rehearsal = settings.get("REHEARSAL") == "1"
    if settings.get("OBSERVE") == "1":
        mode = "**Mode**  Observe · Entries blocked"
    else:
        entries = settings.get("ENTRY_PRICING") or ("ask" if rehearsal else "mid_walk")
        exits = settings.get("EXIT_PRICING") or ("bid_ladder" if rehearsal else "mid_walk")
        entry_label = entries.replace("_", "-").capitalize()
        exit_label = exits.replace("_", "-").capitalize()
        mode = f"**Pricing**  Entry {entry_label} · Exit {exit_label}"
    image = settings.get("CAND", "")[7:19] or "?"
    parts = [
        f"**Schedule**  {settings.get('ACTIVATE_PT', '06:35')}–"
        f"{settings.get('CLOSEOUT_PT', '13:45')} PT",
        mode,
        f"**Timers**  {session.installed}/{len(KINDS)} enabled",
        f"**Image**  `{image}`",
    ]
    if token_expires is not None:
        expiry = dt.datetime.fromtimestamp(token_expires, PACIFIC)
        parts.append(f"**Schwab token**  Expires {expiry:%a, %b %d · %H:%M} PT")
    return "\n".join(parts)


def verdict(
    day: dt.date,
    releases: Path,
    unit_dir: Path,
    runner: Runner,
    token_expires: float | None,
) -> tuple[int, str]:
    label = f"SPX live {day:%a %Y-%m-%d}"
    dirs = sorted(
        d for d in releases.glob(f"spx-live-{day:%Y%m%d}-*") if (d / "session.env").exists()
    )
    if not dirs:
        return NONE, f"📅 **SPX Live — PAPER ONLY**\n{day:%a, %b %d, %Y}\nNo live session prepared."
    sessions = [check_session(d, day, unit_dir, runner, token_expires) for d in dirs]
    armed = [s for s in sessions if s.installed]
    others = [s.name for s in sessions if not s.installed]
    if len(armed) == 1 and not armed[0].problems:
        session = armed[0]
        title = "SPX Rehearsal" if session.settings.get("REHEARSAL") == "1" else "SPX Live"
        note = f"\n**Other prepared sessions**  {len(others)}" if others else ""
        return ARMED, (
            f"✅ **{title} — ARMED**\n{day:%a, %b %d, %Y}\n"
            f"{describe(session, token_expires)}{note}"
        )
    target = armed[0] if len(armed) == 1 else sessions[-1]
    problems = list(target.problems)
    if len(sessions) > 1:
        problems.append(f"{len(sessions)} session directories: {', '.join(s.name for s in sessions)}")
    return NOT_ARMED, (
        f"🚨 {label} NOT ARMED: {'; '.join(problems)}. "
        f"Fix in {target.directory} (./status.sh, ./arm.sh \"<approval>\") or decide to skip."
    )


def write_metrics(directory: Path, now: dt.datetime, day: dt.date | None, state: int | None) -> None:
    """Best effort: the check-in's heartbeat, and its verdict for the session it checked."""
    if not directory.is_dir():
        return
    lines = [
        "# HELP butterfly_spx_live_checkin_last_run_timestamp_seconds Last check-in run.",
        "# TYPE butterfly_spx_live_checkin_last_run_timestamp_seconds gauge",
        f"butterfly_spx_live_checkin_last_run_timestamp_seconds {now.timestamp():.0f}",
    ]
    if day is not None and state is not None:
        lines += [
            "# HELP butterfly_spx_live_checkin_session_state 1 armed, 0 NOT ARMED, -1 none prepared.",
            "# TYPE butterfly_spx_live_checkin_session_state gauge",
            f'butterfly_spx_live_checkin_session_state{{session_date="{day}"}} {state}',
        ]
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=directory, prefix=".spx_live_checkin.", delete=False
        ) as handle:
            handle.write("\n".join(lines) + "\n")
        os.chmod(handle.name, 0o644)
        os.replace(handle.name, directory / "spx_live_checkin.prom")
    except OSError:
        pass


def post(env_file: Path, message: str, *, error: bool = False) -> bool:
    from dotenv import dotenv_values

    key = "DISCORD_ERROR_WEBHOOK_URL" if error else "DISCORD_WEBHOOK_URL_SPX_LIVE"
    url = dotenv_values(env_file).get(key)
    if not url:
        print(f"{key} missing", file=sys.stderr)
        return False
    try:
        request = urllib.request.Request(
            url,
            data=json.dumps({"content": message[:2000]}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "butterflyguy-spx-live"},
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            return 200 <= response.status < 300
    except (OSError, ValueError) as exc:
        print(f"discord post failed: {type(exc).__name__}", file=sys.stderr)
        return False


def post_telegram(env_file: Path, message: str) -> bool:
    from dotenv import dotenv_values

    from butterfly_guy.notify import send

    config = dotenv_values(env_file)
    return send(
        message[:4000], bot_token=config.get("TELEGRAM_BOT_TOKEN") or "",
        chat_id=config.get("TELEGRAM_CHAT_ID") or "",
    )


def main(argv: Sequence[str] | None = None, runner: Runner = run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--releases", type=Path, default=Path("/opt/butterflyguy-releases"))
    parser.add_argument(
        "--unit-dir", type=Path, default=Path.home() / ".config" / "systemd" / "user"
    )
    parser.add_argument("--env-file", type=Path, default=Path("/opt/butterflyguy/.env"))
    parser.add_argument(
        "--textfile-dir", type=Path, default=Path("/opt/butterflyguy/state/metrics")
    )
    parser.add_argument("--prometheus-url", default="http://127.0.0.1:9090")
    parser.add_argument("--mode", choices=("auto", "evening", "morning"), default="auto")
    parser.add_argument("--now", help="ISO time for testing (default: now)")
    parser.add_argument("--dry-run", action="store_true", help="print instead of posting")
    args = parser.parse_args(argv)

    now = (
        dt.datetime.fromisoformat(args.now).astimezone(PACIFIC)
        if args.now else dt.datetime.now(PACIFIC)
    )
    mode = args.mode if args.mode != "auto" else ("morning" if now.hour < 12 else "evening")
    day = now.date() if mode == "morning" else now.date() + dt.timedelta(days=1)
    if not is_trading_day(day):
        write_metrics(args.textfile_dir, now, None, None)
        print(f"{mode}: {day} is not a trading day; nothing to check")
        return 0

    token = token_expiry(args.prometheus_url)
    state, message = verdict(day, args.releases, args.unit_dir, runner, token)
    write_metrics(args.textfile_dir, now, day, state)
    if mode == "morning" and state != NOT_ARMED:
        print(f"morning: {message}")
        return 0
    if mode == "morning":
        message = f"⏰ Last check before the 06:20 PT preflight. {message}"
    print(message)
    if args.dry_run:
        return 0
    discord_accepted = post(args.env_file, message, error=state == NOT_ARMED)
    if state == NOT_ARMED and not post_telegram(args.env_file, message):
        print("critical Telegram copy failed", file=sys.stderr)
    return 0 if discord_accepted else 1


if __name__ == "__main__":
    sys.exit(main())
