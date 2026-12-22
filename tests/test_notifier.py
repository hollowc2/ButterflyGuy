"""Tests for Discord trade notifications."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import sys
import types
from unittest.mock import AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

import pytest

from butterfly_guy.notify import send_alertmanager as _send_alertmanager
from butterfly_guy.services.notifier import AlertmanagerNotifier, DiscordNotifier

EASTERN = ZoneInfo("America/New_York")


@pytest.mark.asyncio
@pytest.mark.parametrize("status,accepted", [(200, True), (204, True), (429, False), (500, False)])
async def test_checked_discord_send_reports_http_acceptance(monkeypatch, status, accepted):
    response = MagicMock(status=status)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post.return_value = response
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=session)
    monkeypatch.setattr("butterfly_guy.services.notifier.aiohttp.ClientSession", factory)
    assert await DiscordNotifier("https://example.com").send_checked("warning") is accepted
    assert session.post.call_args.kwargs["json"] == {"content": "warning"}
    assert factory.call_args.kwargs["timeout"].total == 15
    assert session.post.call_args.kwargs["timeout"].total == 10


@pytest.mark.asyncio
async def test_checked_discord_send_reports_transport_failure(monkeypatch):
    monkeypatch.setattr(
        "butterfly_guy.services.notifier.aiohttp.ClientSession",
        MagicMock(side_effect=TimeoutError("private-webhook-url")),
    )
    assert not await DiscordNotifier("https://example.com").send_checked("warning")


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [True, False])
async def test_only_checked_account_discord_posts_redact_exception_details(monkeypatch, checked):
    log = MagicMock()
    monkeypatch.setattr("butterfly_guy.services.notifier.log", log)
    monkeypatch.setattr(
        "butterfly_guy.services.notifier.aiohttp.ClientSession",
        MagicMock(side_effect=TimeoutError("transport detail")),
    )
    notifier = DiscordNotifier("https://example.com")
    if checked:
        await notifier.send_checked("account warning")
        log.error.assert_called_once_with("discord_error", error_type="TimeoutError")
    else:
        await notifier.notify_text("existing trade notification")
        log.error.assert_called_once_with("discord_error", error="transport detail")


@pytest.mark.asyncio
@pytest.mark.parametrize("status,accepted", [(200, True), (429, False), (500, False)])
async def test_checked_telegram_has_one_total_http_deadline(monkeypatch, status, accepted):
    import butterfly_guy.notify as notify

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fake-chat")
    response = MagicMock(status=status)
    response.text = AsyncMock(return_value='{"ok":false,"description":"Too Many Requests"}')
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post.return_value = response
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=session)
    monkeypatch.setattr(notify.aiohttp, "ClientSession", factory)
    log = MagicMock()
    monkeypatch.setattr(notify, "log", log)

    assert await notify.send_checked_async("warning") is accepted
    timeout = factory.call_args.kwargs["timeout"]
    assert timeout.total == 10 and timeout.connect == 5 and timeout.sock_read == 5
    assert session.post.call_args.kwargs["json"] == {"chat_id": "fake-chat", "text": "warning"}
    if accepted:
        log.warning.assert_not_called()
    else:
        log.warning.assert_called_once_with(
            "telegram_send_failed", status=status, description="Too Many Requests",
        )


@pytest.mark.asyncio
async def test_checked_telegram_logs_transport_error_without_token(monkeypatch):
    import butterfly_guy.notify as notify

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fake-chat")
    session = MagicMock()
    session.post.side_effect = OSError("https://api.telegram.org/botfake-token/sendMessage")
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(notify.aiohttp, "ClientSession", MagicMock(return_value=session))
    log = MagicMock()
    monkeypatch.setattr(notify, "log", log)

    assert await notify.send_checked_async("warning") is False
    log.warning.assert_called_once_with("telegram_send_failed", error_type="OSError")


def test_telegram_send_logs_rejection_and_transport_errors_without_token(monkeypatch):
    import io
    import urllib.error

    import butterfly_guy.notify as notify

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fake-chat")
    log = MagicMock()
    monkeypatch.setattr(notify, "log", log)
    url = "https://api.telegram.org/botfake-token/sendMessage"
    errors = [
        urllib.error.HTTPError(
            url, 400, "Bad Request", {},
            io.BytesIO(b'{"ok":false,"description":"Bad Request: chat not found"}'),
        ),
        urllib.error.URLError(f"timed out reaching {url}"),
    ]

    def urlopen(_request, timeout):
        raise errors.pop(0)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)

    assert notify.send("hello") is False
    assert notify.send("hello") is False
    assert log.warning.call_args_list == [
        call("telegram_send_failed", status=400, description="Bad Request: chat not found"),
        call("telegram_send_failed", error_type="URLError"),
    ]
    assert "fake-token" not in str(log.mock_calls)


def test_telegram_send_can_use_explicit_host_credentials(monkeypatch):
    import butterfly_guy.notify as notify

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "different-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "different-chat")
    urlopen = MagicMock()
    urlopen.return_value.__enter__.return_value.status = 200
    monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)

    assert notify.send("critical notice", bot_token="host-token", chat_id="host-chat")
    request = urlopen.call_args.args[0]
    assert request.full_url == "https://api.telegram.org/bothost-token/sendMessage"
    assert json.loads(request.data) == {"chat_id": "host-chat", "text": "critical notice"}
    urlopen.reset_mock()
    assert not notify.send("critical notice", bot_token="", chat_id="")
    urlopen.assert_not_called()


@pytest.mark.asyncio
async def test_telegram_senders_log_missing_configuration(monkeypatch):
    import butterfly_guy.notify as notify

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fake-chat")
    log = MagicMock()
    monkeypatch.setattr(notify, "log", log)

    assert notify.send("hello") is False
    assert await notify.send_checked_async("hello") is False
    assert log.warning.call_args_list == [call("telegram_not_configured")] * 2


@pytest.mark.asyncio
async def test_cancelled_checked_telegram_cannot_deliver_later_in_a_worker(monkeypatch):
    import butterfly_guy.notify as notify

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fake-chat")
    entered, release = asyncio.Event(), asyncio.Event()
    delivered = []

    class PendingRequest:
        async def __aenter__(self):
            entered.set()
            await release.wait()
            delivered.append(True)
            return MagicMock(status=200)

        async def __aexit__(self, *_args):
            return False

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.post.return_value = PendingRequest()
    monkeypatch.setattr(notify.aiohttp, "ClientSession", MagicMock(return_value=session))
    task = asyncio.create_task(notify.send_checked_async("warning"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.sleep(0)
    assert not delivered
    session.__aexit__.assert_awaited_once()


@pytest.mark.parametrize(
    "condition,alertname",
    [
        ("broker_ambiguity", "ButterflyGuyBrokerAmbiguity"),
        ("reconciliation_failure", "ButterflyGuyReconciliationFailure"),
        ("settlement_failure", "ButterflyGuySettlementFailure"),
        ("token_expiry", "ButterflyGuyTokenExpiry"),
    ],
)
def test_alertmanager_payload_has_stable_redacted_fingerprint(
    monkeypatch, condition, alertname
):
    requests = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def urlopen(request, timeout):
        requests.append(request)
        assert timeout == 5
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)

    for resolved in (False, False, True):
        assert _send_alertmanager(
            "http://alertmanager:9093",
            condition,
            "xsp",
            resolved=resolved,
        )

    payloads = [json.loads(request.data)[0] for request in requests]
    assert payloads[0]["labels"] == payloads[1]["labels"] == payloads[2]["labels"]
    assert payloads[0]["labels"] == {
        "alertname": alertname,
        "condition": condition,
        "underlying": "XSP",
        "project": "butterflyguy",
        "notify": "discord",
        "severity": "critical",
    }
    assert "XSP" in payloads[0]["annotations"]["summary"]
    assert all(
        sensitive not in json.dumps(payloads).lower()
        for sensitive in ("account", "order_id", "trade_id", "credential")
    )
    assert payloads[2]["endsAt"] < payloads[0]["endsAt"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition",
    ["reconciliation_failure", "broker_ambiguity", "settlement_failure"],
)
async def test_alertmanager_failed_resolution_retries_until_accepted(
    monkeypatch, condition
):
    results = iter((False, True))
    calls = []

    def send_alertmanager(*args, **kwargs):
        calls.append((args, kwargs))
        return next(results)

    monkeypatch.setitem(
        sys.modules,
        "butterfly_guy.notify",
        types.SimpleNamespace(send_alertmanager=send_alertmanager),
    )

    async def to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(
        "butterfly_guy.services.notifier.asyncio.to_thread",
        to_thread,
    )
    notifier = AlertmanagerNotifier("http://alertmanager:9093", "spx")

    assert not await notifier.resolve_critical(condition)
    await notifier.retry_pending_resolutions()

    assert len(calls) == 2
    assert all(call[1] == {"resolved": True} for call in calls)
    assert not notifier._pending_resolutions


@pytest.mark.asyncio
async def test_alertmanager_new_firing_cancels_stale_pending_resolution(monkeypatch):
    calls = []

    def send_alertmanager(*args, **kwargs):
        calls.append((args, kwargs))
        return False if kwargs.get("resolved") else True

    monkeypatch.setitem(
        sys.modules,
        "butterfly_guy.notify",
        types.SimpleNamespace(send_alertmanager=send_alertmanager),
    )

    async def to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(
        "butterfly_guy.services.notifier.asyncio.to_thread",
        to_thread,
    )
    notifier = AlertmanagerNotifier("http://alertmanager:9093", "spx")

    assert not await notifier.resolve_critical("reconciliation_failure")
    assert await notifier.notify_critical("reconciliation_failure")
    await notifier.retry_pending_resolutions()

    assert [kwargs for _args, kwargs in calls] == [{"resolved": True}, {}]
    assert not notifier._pending_resolutions


@pytest.mark.asyncio
async def test_notify_entry_includes_trade_stats():
    notifier = DiscordNotifier("https://example.com/webhook")
    posted: list[str] = []

    async def capture(content: str, **kwargs: object) -> None:
        posted.append(content)

    entry_time = dt.datetime(2026, 6, 6, 10, 15, 30, tzinfo=dt.timezone.utc)

    with patch.object(notifier, "_post", side_effect=capture):
        await notifier.notify_entry(
            trade_id=42,
            underlying="SPX",
            direction="CALL",
            expiration=dt.date(2026, 6, 6),
            lower_strike=6000,
            center_strike=6010,
            upper_strike=6020,
            wing_width=10,
            entry_price=1.25,
            spot=6005.5,
            order_id="PAPER",
            entry_time=entry_time,
            mark_price=1.20,
            ask_price=1.30,
            selected_rr=9.2,
            vix=14.2,
            selection_method="VIX",
            entry_step=1,
            distance_from_spot=4.5,
        )

    assert len(posted) == 1
    msg = posted[0]
    assert "SPX BUTTERFLY ENTERED" in msg
    assert "#42" in msg
    assert "`PAPER`" in msg
    assert "6000 / **6010** / 6020" in msg
    assert "±10 pts" in msg
    assert "Mark $1.20" in msg
    assert "Ask $1.30" in msg
    assert "Fill **$1.25**" in msg
    assert "Spot: 6005.50" in msg
    assert "Center dist: 4.5 pts" in msg
    assert "R/R: 7.0x (scan 9.2x)" in msg
    assert "Breakevens: 6001.25 – 6018.75" in msg
    assert "VIX: 14.20" in msg
    assert "Ladder step: 1" in msg
    assert "Method: VIX" in msg
    assert "Entry: 06:15:30 ET" in msg


@pytest.mark.asyncio
async def test_notify_exit_formats_contract_pnl_as_dollars():
    notifier = DiscordNotifier("https://example.com/webhook")
    posted: list[str] = []

    async def capture(content: str, **kwargs: object) -> None:
        posted.append(content)

    with patch.object(notifier, "_post", side_effect=capture):
        await notifier.notify_exit(
            trade_id=42,
            underlying="SPX",
            direction="CALL",
            exit_reason="cash_settled",
            entry_price=2.0,
            exit_price=3.5,
            pnl=1.5,
            peak_value=4.0,
            quantity=2,
        )

    assert "P&L: **+$300.00** (+75%)" in posted[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [None, "Closed by you in Schwab (filled 11:02:03 ET)."])
async def test_notify_exit_marks_manual_close(detail):
    notifier = DiscordNotifier("https://example.com/webhook")
    posted: list[str] = []

    async def capture(content: str, **kwargs: object) -> None:
        posted.append(content)

    with patch.object(notifier, "_post", side_effect=capture):
        await notifier.notify_exit(
            trade_id=7, underlying="SPX", direction="PUT", exit_reason="manual_close",
            entry_price=0.3, exit_price=0.5, pnl=0.2, peak_value=0.6, manual_detail=detail,
        )

    assert ("BUTTERFLY CLOSED MANUALLY" in posted[0]) == (detail is not None)
    assert ("BUTTERFLY EXITED" in posted[0]) == (detail is None)
    if detail:
        assert detail in posted[0]


@pytest.mark.asyncio
async def test_telegram_send_async_runs_blocking_send_off_loop(monkeypatch):
    import threading

    import butterfly_guy.notify as notify

    loop_thread = threading.get_ident()
    seen = []

    def send(message):
        seen.append((message, threading.get_ident()))
        return True

    monkeypatch.setattr(notify, "send", send)

    assert await notify.send_async("hello") is True
    assert seen[0][0] == "hello"
    assert seen[0][1] != loop_thread


@pytest.mark.asyncio
async def test_notify_text_posts_plain_message():
    notifier = DiscordNotifier("https://example.invalid/webhook")
    with patch.object(notifier, "_post", new=AsyncMock()) as post:
        await notifier.notify_text("WARNING: exit order failed")
    post.assert_awaited_once_with("WARNING: exit order failed")
