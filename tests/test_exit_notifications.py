"""Exit transport contracts and channel selection; no network or broker calls."""

import datetime as dt
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from butterfly_guy.reports.trade_accounting import posted_trade_accounting, trade_accounting
from butterfly_guy.services.exit_notifications import ExitNotifications, trade_notifier
from butterfly_guy.services.notifier import DiscordNotifier
from tests.test_live_trade_accounting import evidence, live_trade


@pytest.mark.parametrize("status,accepted", [(200, True), (204, True), (400, False),
                                            (429, False), (500, False)])
async def test_exit_reports_transport_acceptance(monkeypatch, status, accepted):
    response = MagicMock(status=status)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.post.return_value = response
    monkeypatch.setattr("butterfly_guy.services.notifier.aiohttp.ClientSession",
                        MagicMock(return_value=session))
    notifier = DiscordNotifier("https://invalid.example/isolated")
    assert await notifier.notify_exit(1, "SPX", "CALL", "end_of_day", 3.75, 3.38,
                                      -0.37, 3.83) is accepted
    assert session.post.call_args.kwargs["timeout"].total == 10


async def test_exit_timeout_redacts_exception_details(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr("butterfly_guy.services.notifier.log", logger)
    monkeypatch.setattr("butterfly_guy.services.notifier.aiohttp.ClientSession",
                        MagicMock(side_effect=TimeoutError("secret-webhook-and-credentials")))
    assert not await DiscordNotifier("private").notify_exit(
        1, "SPX", "CALL", "end_of_day", 3.75, 3.38, -0.37, 3.83,
    )
    logger.error.assert_called_once_with("discord_error", error_type="TimeoutError")


@pytest.mark.parametrize("role,expected", [(None, "paper"), ("paper", "paper"),
                                          ("live", "live"), ("live_rehearsal", "live")])
def test_trade_channel_role_routing(role, expected):
    notifier = trade_notifier("SPX", role, "paper", "live")
    assert notifier.webhook_url == expected
    assert trade_notifier("NDX", role, "paper", "live") is None
    assert trade_notifier("XSP", role, "paper", "live") is None
    if role in {"live", "live_rehearsal"}:
        assert trade_notifier("SPX", role, "paper", "") is None


def test_standalone_live_without_declared_role_uses_live_channel():
    assert trade_notifier("SPX", None, "paper", "live", paper_trading=False).webhook_url == "live"
    assert trade_notifier("SPX", None, "paper", "", paper_trading=False) is None


async def test_reconstructed_exit_uses_persisted_time_quantity_and_role():
    notifier = DiscordNotifier("unused")
    notifier._post = AsyncMock(return_value=True)
    assert await notifier.notify_exit(
        100001, "SPX", "CALL", "end_of_day", 3.75, 3.38, -0.37, 3.83,
        entry_time=dt.datetime(2026, 11, 23, 16, 0, tzinfo=dt.timezone.utc),
        exit_time=dt.datetime(2026, 11, 23, 16, 7, tzinfo=dt.timezone.utc),
        quantity=3, instance_role="live_rehearsal",
    )
    message = notifier._post.await_args.args[0]
    assert "-$111.00" in message
    assert "11:07:00 ET | Held: 7m" in message
    assert "[LIVE_REHEARSAL] SPX" in message


@pytest.mark.parametrize("posted", [False, True])
async def test_live_receipt_distinguishes_posted_fees_from_pending(posted):
    trade = live_trade()
    cash = (posted_trade_accounting(evidence()["transactions"], trade) if posted
            else trade_accounting(trade))
    notifier = DiscordNotifier("unused")
    notifier._post = AsyncMock(return_value=True)
    assert await notifier.notify_exit(
        100001, "SPX", "CALL", "drawdown_morning", 3.85, 1.8, -2.05, 4.1,
        accounting=cash, instance_role="live",
    )
    message = notifier._post.await_args.args[0]
    assert "Gross: **$-205.00**" in message
    if posted:
        assert "Posted broker fees: **$9.22**" in message
        assert "Net: **$-214.22**" in message
    else:
        assert "Broker fees: pending; net unavailable" in message
        assert "$0.00" not in message


async def test_fee_update_is_clearly_distinct_from_an_exit():
    notifier = DiscordNotifier("unused")
    notifier._post = AsyncMock(return_value=True)
    await notifier.notify_exit(
        100001, "SPX", "CALL", "drawdown_morning", 3.85, 1.8, -2.05, 4.1,
        accounting=posted_trade_accounting(evidence()["transactions"], live_trade()),
        fee_update=True,
    )
    message = notifier._post.await_args.args[0]
    assert "BUTTERFLY FEE UPDATE" in message
    assert "BUTTERFLY EXITED" not in message
    assert "EOD chart follows" not in message


async def test_stale_cash_receipt_formats_unknown_fees_and_still_sends():
    trade = live_trade()
    trade["metadata"]["broker_cash_pnl"] = posted_trade_accounting(
        evidence()["transactions"], trade,
    )
    trade["exit_price"] = 1.75
    notifier = DiscordNotifier("unused")
    notifier._post = AsyncMock(return_value=True)
    assert await notifier.notify_exit(
        100001, "SPX", "CALL", "drawdown_morning", 3.85, 1.75, -2.05, 4.1,
        accounting=trade_accounting(trade),
    )
    assert "Broker fees: stale; net unavailable" in notifier._post.await_args.args[0]


async def test_fee_reconciliation_syncs_risk_state_once_and_reuses_the_outbox():
    trade = live_trade()
    pool = SimpleNamespace(fetch=AsyncMock(return_value=[trade]), execute=AsyncMock())
    broker = SimpleNamespace(get_transactions_for_day=AsyncMock(
        return_value=evidence()["transactions"],
    ))
    worker = ExitNotifications(SimpleNamespace(pool=pool), "SPX", "live", None,
                               enabled=True, broker=broker, paper_trading=False,
                               max_daily_loss=500.0)
    now = dt.datetime(2026, 12, 1, 16, tzinfo=dt.timezone.utc)
    await worker._reconcile_fees(now)
    sql, trade_id, patch, requeue_sent, checked_at, fee_delta, max_daily_loss = (
        pool.execute.await_args.args
    )
    import json
    cash = json.loads(patch)["broker_cash_pnl"]
    assert cash["actual_fees_usd"] == 9.22 and cash["net_pnl_usd"] == -214.22
    assert trade_id == 100001 and requeue_sent is True
    assert fee_delta == 9.22 and max_daily_loss == 500.0
    assert "daily_risk_state" in sql and "risk_fees_reconciled" in sql
    assert "realized_pnl = drs.realized_pnl - $5::numeric" in sql
    assert "exit_notification_kind" in sql and "fee_update" in sql
    assert checked_at == now
    broker.get_transactions_for_day.assert_awaited_once()


async def test_non_confirmed_fee_reconciliation_does_not_deduct_risk_state():
    trade = live_trade()
    pool = SimpleNamespace(fetch=AsyncMock(return_value=[trade]), execute=AsyncMock())
    broker = SimpleNamespace(get_transactions_for_day=AsyncMock(return_value=[]))
    worker = ExitNotifications(SimpleNamespace(pool=pool), "SPX", "live", None,
                               enabled=True, broker=broker, paper_trading=False,
                               max_daily_loss=500.0)
    now = dt.datetime(2026, 12, 1, 16, tzinfo=dt.timezone.utc)
    await worker._reconcile_fees(now)
    _, _, patch, requeue_sent, _, fee_delta, max_daily_loss = pool.execute.await_args.args
    import json
    cash = json.loads(patch)["broker_cash_pnl"]
    assert cash["fee_status"] == "pending"
    assert requeue_sent is False
    assert fee_delta is None and max_daily_loss == 500.0


@pytest.mark.parametrize("update_result,logged", [("UPDATE 1", True), ("UPDATE 0", False)])
async def test_unavailable_fee_attribution_is_logged_once_for_manual_review(
    update_result, logged,
):
    from structlog.testing import capture_logs

    transactions = evidence()["transactions"]
    transactions[0]["netAmount"] = 999
    pool = SimpleNamespace(fetch=AsyncMock(return_value=[live_trade()]),
                           execute=AsyncMock(return_value=update_result))
    broker = SimpleNamespace(get_transactions_for_day=AsyncMock(return_value=transactions))
    worker = ExitNotifications(SimpleNamespace(pool=pool), "SPX", "live", None,
                               enabled=True, broker=broker, paper_trading=False)
    with capture_logs() as logs:
        await worker._reconcile_fees(dt.datetime(2026, 12, 1, 16, tzinfo=dt.timezone.utc))
    review = [e for e in logs if e["event"] == "exit_fee_manual_review_required"]
    assert len(review) == (1 if logged else 0)
    if logged:
        assert review[0]["trade_id"] == 100001 and review[0]["log_level"] == "warning"
        assert set(review[0]) == {"event", "log_level", "trade_id", "fee_status", "role"}


@pytest.mark.parametrize("paper", [False, True])
async def test_failed_fee_lookup_cannot_prevent_original_exit_delivery(paper):
    trade = live_trade()
    connection = SimpleNamespace(fetchrow=AsyncMock(return_value=trade), execute=AsyncMock())

    @asynccontextmanager
    async def transaction():
        yield

    @asynccontextmanager
    async def acquire():
        yield connection

    connection.transaction = transaction
    pool = SimpleNamespace(acquire=acquire, fetch=AsyncMock(return_value=[trade]),
                           execute=AsyncMock())
    broker = SimpleNamespace(get_transactions_for_day=AsyncMock(side_effect=TimeoutError))
    notifier = SimpleNamespace(notify_exit=AsyncMock(return_value=True))
    worker = ExitNotifications(SimpleNamespace(pool=pool), "SPX", "live", notifier,
                               enabled=True, broker=broker, paper_trading=paper)
    await worker.tick(dt.datetime(2026, 12, 1, 16, tzinfo=dt.timezone.utc))
    assert notifier.notify_exit.await_args.kwargs["pnl"] == -2.05
    assert broker.get_transactions_for_day.await_count == (0 if paper else 1)
    assert pool.execute.await_count == (0 if paper else 1)
    if not paper:
        import json
        cash = json.loads(pool.execute.await_args.args[2])["broker_cash_pnl"]
        assert cash["fee_status"] == "read_error"
        assert cash["next_check_at"] == "2026-12-01T16:15:00+00:00"
