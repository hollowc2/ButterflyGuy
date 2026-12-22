"""Operational notices use the shared errors channel, with urgent Telegram copies."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butterfly_guy.data import collector as collector_module
from butterfly_guy.data.collector import OptionChainCollector
from butterfly_guy.services.exit_notifications import pages_live_channel, trade_notifier
from butterfly_guy.services.notifier import TelegramNotifier
from butterfly_guy.services.position_service import PositionService


@pytest.mark.parametrize(
    ("role", "paper", "pages"),
    [
        ("live", False, True),
        ("live_rehearsal", True, True),
        (None, False, True),
        ("paper", True, False),
        (None, True, False),
    ],
)
def test_pages_live_channel_matches_trade_notifier_routing(role, paper, pages):
    assert pages_live_channel(role, paper_trading=paper) is pages
    notifier = trade_notifier("SPX", role, "https://paper", "https://live", paper_trading=paper)
    assert notifier.webhook_url == ("https://live" if pages else "https://paper")


def _collector(notifier):
    return OptionChainCollector(MagicMock(), MagicMock(), MagicMock(), MagicMock(),
                                notifier=notifier)


@pytest.mark.asyncio
async def test_collector_alert_goes_only_to_errors_discord():
    discord = MagicMock(send_checked=AsyncMock(return_value=True))
    with patch.object(collector_module, "notify", AsyncMock(return_value=True)) as telegram:
        await _collector(discord)._alert("⚠️ SPX data collection has failed 3 times")
    telegram.assert_not_awaited()
    discord.send_checked.assert_awaited_once_with("⚠️ SPX data collection has failed 3 times")


@pytest.mark.asyncio
async def test_collector_alert_without_discord_is_telegram_only():
    with patch.object(collector_module, "notify", AsyncMock(return_value=True)) as telegram:
        await _collector(None)._alert("x")
    telegram.assert_awaited_once_with("x")


@pytest.mark.asyncio
async def test_collector_alert_survives_both_channels_failing():
    discord = MagicMock(send_checked=AsyncMock(return_value=False))
    with patch.object(collector_module, "notify", AsyncMock(side_effect=RuntimeError("down"))):
        await _collector(discord)._alert("x")  # must not raise into the collection loop
    discord.send_checked.assert_awaited_once()


@pytest.mark.asyncio
async def test_consecutive_loss_warning_goes_only_to_errors_discord():
    discord = MagicMock(send_checked=AsyncMock(return_value=True))
    with patch("butterfly_guy.notify.send", return_value=False) as telegram:
        await TelegramNotifier(instance_role="live", discord=discord) \
            .notify_consecutive_loss_warning("SPX", 5, [-100.0, -90.0])
    telegram.assert_not_called()
    text = discord.send_checked.await_args.args[0]
    assert text.startswith("⚠️ [LIVE] SPX RISK WARNING") and "5 consecutive losses" in text


@pytest.mark.asyncio
async def test_consecutive_loss_warning_without_discord_is_unchanged():
    with patch("butterfly_guy.notify.send", return_value=True) as telegram:
        await TelegramNotifier(instance_role="paper").notify_consecutive_loss_warning(
            "SPX", 5, [-1.0]
        )
    telegram.assert_called_once()


@pytest.mark.asyncio
async def test_market_data_recovery_notice_follows_alert_to_discord():
    service = PositionService.__new__(PositionService)
    service.notifier = MagicMock(notify_text=AsyncMock())
    service.error_notifier = MagicMock(notify_text=AsyncMock())
    service.config = MagicMock()
    service.config.execution.paper_trading = False
    with patch(
        "butterfly_guy.services.position_service.notify_telegram",
        new=AsyncMock(return_value=True),
    ) as telegram:
        await service._send_recovery_ok(42)
    text = telegram.await_args.args[0]
    assert text.startswith("OK: position market data recovered for trade 42")
    service.error_notifier.notify_text.assert_awaited_once_with(text)
    service.notifier.notify_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_discord_copy_never_raises():
    service = PositionService.__new__(PositionService)
    service.error_notifier = MagicMock(notify_text=AsyncMock(side_effect=RuntimeError("boom")))
    await service._notify_discord_copy("OK", context="test")
    service.error_notifier = None
    await service._notify_discord_copy("OK", context="test")


@pytest.mark.asyncio
async def test_critical_telegram_independent_of_discord_failure():
    service = PositionService.__new__(PositionService)
    service.error_notifier = MagicMock(notify_text=AsyncMock(side_effect=RuntimeError("down")))
    service.notifier = MagicMock(notify_text=AsyncMock())
    with patch("butterfly_guy.services.position_service.notify_telegram",
               new=AsyncMock(return_value=True)) as telegram:
        await service._notify_incident("critical", context="test", critical=True)
    telegram.assert_awaited_once_with("critical")
    service.error_notifier.notify_text.assert_awaited_once_with("critical")
    service.notifier.notify_text.assert_not_awaited()
