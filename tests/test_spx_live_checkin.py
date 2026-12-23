"""Nightly SPX live check-in: ARMED only when every dated timer is really in place."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
import yaml

from tools import spx_live_checkin as checkin

DAY = dt.date(2027, 3, 9)  # a Tuesday
STAMP = "20270309"
CAND = "sha256:" + "c" * 64
EVENING = "2027-03-08T18:00:00-08:00"
MORNING = "2027-03-09T05:45:00-08:00"


class FakeHost:
    """systemctl/docker/loginctl/sha256sum answers, recorded like a real host would give."""

    def __init__(self, unit_dir: Path):
        self.unit_dir = unit_dir
        self.disabled: set[str] = set()
        self.checksum_rc = 0
        self.images = {CAND}
        self.linger = "yes"

    def __call__(self, argv, cwd=None):
        argv = list(argv)
        if argv[0] == "sha256sum":
            return self.checksum_rc, ""
        if argv[0] == "docker":
            return (0 if argv[3] in self.images else 1), ""
        if argv[0] == "loginctl":
            return 0, self.linger
        if argv[0] == "id":
            return 0, "billy"
        unit = argv[3] if argv[2] == "show" else argv[3]
        installed = (self.unit_dir / unit).exists()
        on = installed and unit not in self.disabled
        if argv[2] == "is-enabled":
            return 0, "enabled" if on else "disabled"
        if argv[2] == "is-active":
            return 0, "active" if on else "inactive"
        if argv[2] == "show":
            return 0, "Tue 2027-03-09 06:35:00 PST" if on else ""
        raise AssertionError(argv)


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("USER", "billy")
    releases = tmp_path / "releases"
    units = tmp_path / "units"
    releases.mkdir()
    units.mkdir()
    fake = FakeHost(units)
    fake.releases = releases
    fake.metrics = tmp_path / "metrics"
    fake.metrics.mkdir()
    return fake


def prepare(host, name=f"spx-live-{STAMP}-abc1234", **settings):
    session = host.releases / name
    (session / "prepared-units").mkdir(parents=True)
    values = {"DATE": DAY.isoformat(), "CAND": CAND, "OBSERVE": "0", **settings}
    (session / "session.env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    (session / "activation.sha256").write_text("")
    for kind in checkin.KINDS:
        for suffix in ("timer", "service"):
            unit = f"spx-live-{kind}-{STAMP}.{suffix}"
            (session / "prepared-units" / unit).write_text(f"[Unit]\n# {name} {kind}\n")
    return session


def arm(host, session):
    for unit in (session / "prepared-units").iterdir():
        (host.unit_dir / unit.name).write_bytes(unit.read_bytes())


def run(
    host, now=EVENING, mode="auto", monkeypatch=None, posts=None, token=None, telegram_posts=None,
):
    if monkeypatch is not None:
        monkeypatch.setattr(checkin, "token_expiry", lambda url: token)
        monkeypatch.setattr(
            checkin, "post", lambda env_file, message, **kwargs: posts.append(message) or True
        )

        def record_telegram(_env_file, message):
            if telegram_posts is not None:
                telegram_posts.append(message)
            return True

        monkeypatch.setattr(checkin, "post_telegram", record_telegram)
    return checkin.main(
        [
            "--releases", str(host.releases),
            "--unit-dir", str(host.unit_dir),
            "--textfile-dir", str(host.metrics),
            "--now", now,
            "--mode", mode,
        ],
        runner=host,
    )


def verdict(host, token=None):
    return checkin.verdict(DAY, host.releases, host.unit_dir, host, token)


def test_armed_session(host):
    arm(host, prepare(host))
    state, message = verdict(host)
    assert state == checkin.ARMED
    assert message.splitlines() == [
        "✅ **SPX Live — ARMED**",
        "Tue, Mar 09, 2027",
        "**Schedule**  06:35–13:45 PT",
        "**Pricing**  Entry Mid-walk · Exit Mid-walk",
        "**Timers**  7/7 enabled",
        "**Image**  `cccccccccccc`",
    ]


def test_prepared_but_never_armed_is_the_1215_failure(host):
    prepare(host)
    state, message = verdict(host)
    assert state == checkin.NOT_ARMED
    assert "no timers installed (arm.sh never ran)" in message


def test_no_session_prepared(host):
    state, message = verdict(host)
    assert state == checkin.NONE
    assert message == "📅 **SPX Live — PAPER ONLY**\nTue, Mar 09, 2027\nNo live session prepared."


@pytest.mark.parametrize(
    ("breakage", "expected"),
    [
        (lambda h, s: (h.unit_dir / f"spx-live-health-{STAMP}.timer").unlink(),
         "timers NOT INSTALLED: health"),
        (lambda h, s: h.disabled.add(f"spx-live-closeout-{STAMP}.timer"),
         "closeout timer disabled/inactive, next=none"),
        (lambda h, s: (h.unit_dir / f"spx-live-activate-{STAMP}.service").write_text("old"),
         f"installed spx-live-activate-{STAMP}.service differs"),
        (lambda h, s: setattr(h, "checksum_rc", 1), "checksums FAILED"),
        (lambda h, s: h.images.clear(), "live image sha256:cccccccccccc missing"),
        (lambda h, s: setattr(h, "linger", "no"), "Linger is off for billy"),
        (lambda h, s: (s / "ACTIVATED").touch(), "ACTIVATED marker already present"),
    ],
)
def test_not_armed_names_each_problem(host, breakage, expected):
    session = prepare(host)
    arm(host, session)
    breakage(host, session)
    state, message = verdict(host)
    assert state == checkin.NOT_ARMED
    assert expected in message
    assert str(session) in message


def test_token_expiring_before_closeout_blocks(host):
    arm(host, prepare(host))
    closeout = dt.datetime(2027, 3, 9, 13, 45, tzinfo=checkin.PACIFIC).timestamp()
    state, message = verdict(host, token=closeout - 3600)
    assert state == checkin.NOT_ARMED
    assert "refresh token expires Tue 03-09 12:45 PT, before close-out" in message
    state, message = verdict(host, token=closeout + 86400)
    assert state == checkin.ARMED
    assert "**Schwab token**  Expires Wed, Mar 10 · 13:45 PT" in message


def test_superseded_unarmed_prep_is_noted_not_blocking(host):
    arm(host, prepare(host))
    prepare(host, name=f"spx-live-{STAMP}-zzz9999")
    state, message = verdict(host)
    assert state == checkin.ARMED
    assert "**Other prepared sessions**  1" in message
    assert str(host.releases) not in message


def test_evening_posts_every_verdict_and_writes_metrics(host, monkeypatch):
    posts: list[str] = []
    assert run(host, monkeypatch=monkeypatch, posts=posts) == 0
    assert posts == [
        "📅 **SPX Live — PAPER ONLY**\nTue, Mar 09, 2027\nNo live session prepared.",
    ]
    metrics = (host.metrics / "spx_live_checkin.prom").read_text()
    assert "butterfly_spx_live_checkin_last_run_timestamp_seconds 1804557600" in metrics
    assert 'butterfly_spx_live_checkin_session_state{session_date="2027-03-09"} -1' in metrics


def test_evening_before_a_weekend_is_silent_but_heartbeats(host, monkeypatch):
    posts: list[str] = []
    friday = "2027-03-05T18:00:00-08:00"
    assert run(host, now=friday, monkeypatch=monkeypatch, posts=posts) == 0
    assert posts == []
    metrics = (host.metrics / "spx_live_checkin.prom").read_text()
    assert "checkin_last_run_timestamp_seconds" in metrics
    assert "session_state" not in metrics


def test_morning_posts_only_when_not_armed(host, monkeypatch):
    posts: list[str] = []
    telegram_posts: list[str] = []
    session = prepare(host)
    assert run(
        host, now=MORNING, monkeypatch=monkeypatch, posts=posts, telegram_posts=telegram_posts,
    ) == 0
    assert len(posts) == 1
    assert posts[0].startswith("⏰ Last check before the 06:20 PT preflight. 🚨")
    assert telegram_posts == posts
    arm(host, session)
    assert run(
        host, now=MORNING, monkeypatch=monkeypatch, posts=posts, telegram_posts=telegram_posts,
    ) == 0
    assert len(posts) == 1
    assert len(telegram_posts) == 1


def test_checkin_critical_copy_is_independent_of_discord(host, monkeypatch):
    prepare(host)
    monkeypatch.setattr(checkin, "token_expiry", lambda url: None)
    monkeypatch.setattr(checkin, "post", lambda env_file, message, **kwargs: False)
    telegram_posts = []
    monkeypatch.setattr(
        checkin, "post_telegram", lambda env_file, message: telegram_posts.append(message) or True,
    )
    assert run(host) == 1
    assert len(telegram_posts) == 1 and "NOT ARMED" in telegram_posts[0]


def test_failed_post_fails_the_unit(host, monkeypatch):
    monkeypatch.setattr(checkin, "token_expiry", lambda url: None)
    monkeypatch.setattr(checkin, "post", lambda env_file, message, **kwargs: False)
    assert run(host) == 1


def test_alert_rules_route_to_the_live_pager():
    rules_dir = Path("infra/monitoring/prometheus-alerts")
    groups = yaml.safe_load((rules_dir / "butterflyguy-spx-live.yml").read_text())["groups"]
    rules = {rule["alert"]: rule for group in groups for rule in group["rules"]}
    assert {
        "ButterflyGuySPXLiveRestarted",
        "ButterflyGuySPXLiveHealthCheckSilent",
        "ButterflyGuySPXLiveDidNotActivate",
        "ButterflyGuySPXLiveCheckinMissing",
    } <= set(rules)
    for rule in rules.values():
        # The Alertmanager route that pages the SPX-live channel matches exactly these.
        assert rule["labels"]["project"] == "butterflyguy"
        assert rule["labels"]["instance_role"] == "live"
    tests = yaml.safe_load((rules_dir / "butterflyguy-spx-live.test.yaml").read_text())
    tested = {case["alertname"] for test in tests["tests"] for case in test["alert_rule_test"]}
    untested = {"ButterflyGuySPXLiveRestarted", "ButterflyGuySPXLiveCheckinMetricAbsent"}
    assert tested >= set(rules) - untested
