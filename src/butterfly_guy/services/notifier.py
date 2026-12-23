"""Trading and risk notifications."""

from __future__ import annotations

import asyncio
import datetime as dt
import json

import aiohttp

from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.time_utils import EASTERN, now_eastern

log = get_logger(__name__)


class AlertmanagerNotifier:
    """Sends centrally deduplicated critical alerts through Alertmanager."""

    def __init__(self, url: str, underlying: str, instance_role: str | None = None) -> None:
        self.url = url
        self.underlying = underlying.upper()
        # Passed only when set, so an unset role sends exactly the historical payload.
        self._role_kwargs = {"instance_role": instance_role} if instance_role else {}
        self._pending_resolutions: set[str] = set()

    async def notify_critical(self, condition: str) -> bool:
        from butterfly_guy.notify import send_alertmanager

        self._pending_resolutions.discard(condition)
        sent = await asyncio.to_thread(
            send_alertmanager,
            self.url,
            condition,
            self.underlying,
            **self._role_kwargs,
        )
        (log.info if sent else log.error)(
            "critical_alert",
            condition=condition,
            underlying=self.underlying,
            result="accepted" if sent else "failed",
        )
        return sent

    async def resolve_critical(self, condition: str) -> bool:
        from butterfly_guy.notify import send_alertmanager

        resolved = await asyncio.to_thread(
            send_alertmanager,
            self.url,
            condition,
            self.underlying,
            resolved=True,
            **self._role_kwargs,
        )
        if resolved:
            self._pending_resolutions.discard(condition)
        else:
            self._pending_resolutions.add(condition)
        (log.info if resolved else log.error)(
            "critical_alert_resolution",
            condition=condition,
            underlying=self.underlying,
            result="accepted" if resolved else "failed",
        )
        return resolved

    async def retry_pending_resolutions(self) -> None:
        for condition in tuple(self._pending_resolutions):
            await self.resolve_critical(condition)


class DiscordNotifier:
    """Sends trading notifications to Discord via webhook."""

    def __init__(self, webhook_url: str, *, prefix: str = "") -> None:
        self.webhook_url = webhook_url
        self.prefix = prefix

    async def _post(
        self,
        content: str,
        *,
        image_png: bytes | None = None,
        image_name: str = "chart.png",
        redact_errors: bool = False,
    ) -> bool:
        if self.prefix:
            content = (self.prefix + content)[:2000]
            redact_errors = True
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                if image_png:
                    payload = {
                        "content": content,
                        "embeds": [{"image": {"url": f"attachment://{image_name}"}}],
                    }
                    form = aiohttp.FormData()
                    form.add_field(
                        "payload_json",
                        json.dumps(payload),
                        content_type="application/json",
                    )
                    form.add_field(
                        "file",
                        image_png,
                        filename=image_name,
                        content_type="image/png",
                    )
                    request = session.post(
                        self.webhook_url,
                        data=form,
                        timeout=aiohttp.ClientTimeout(total=15),
                    )
                else:
                    request = session.post(
                        self.webhook_url,
                        json={"content": content, "allowed_mentions": {"parse": []}} if self.prefix
                        else {"content": content},
                        timeout=aiohttp.ClientTimeout(total=10),
                    )
                async with request as resp:
                    if resp.status not in (200, 204):
                        log.warning("discord_post_failed", status=resp.status)
                        return False
                    return True
        except Exception as e:
            if redact_errors:
                log.error("discord_error", error_type=type(e).__name__)
            else:
                log.error("discord_error", error=str(e))
            return False

    async def send_checked(self, text: str) -> bool:
        """Report acceptance so durable risk alerts can retry failed delivery."""
        return await self._post(text, redact_errors=True)

    async def notify_text(self, text: str) -> None:
        """Post a plain-text message."""
        await self._post(text)

    async def notify_entry(
        self,
        trade_id: int,
        underlying: str,
        direction: str,
        expiration: "dt.date",
        lower_strike: float,
        center_strike: float,
        upper_strike: float,
        wing_width: int,
        entry_price: float,
        spot: float,
        order_id: str = "",
        entry_time: "dt.datetime | None" = None,
        mark_price: float | None = None,
        ask_price: float | None = None,
        selected_rr: float | None = None,
        vix: float | None = None,
        selection_method: str = "",
        entry_step: int = 0,
        distance_from_spot: float | None = None,
        chart_png: bytes | None = None,
    ) -> None:
        max_profit = wing_width - entry_price
        fill_rr = max_profit / entry_price if entry_price > 0 else 0
        order_str = (
            f" `{order_id}`"
            if order_id and order_id != "PAPER"
            else (" `PAPER`" if order_id == "PAPER" else "")
        )
        if entry_time is not None:
            entry_et = entry_time.astimezone(EASTERN)
        else:
            entry_et = now_eastern()
        time_str = entry_et.strftime("%H:%M:%S ET")

        method_str = f" | Method: {selection_method}" if selection_method else ""
        quote_parts: list[str] = []
        if mark_price is not None:
            quote_parts.append(f"Mark ${mark_price:.2f}")
        if ask_price is not None:
            quote_parts.append(f"Ask ${ask_price:.2f}")
        quote_parts.append(f"Fill **${entry_price:.2f}**")
        quotes_str = " | ".join(quote_parts)

        rr_str = f"{fill_rr:.1f}x"
        if selected_rr is not None:
            rr_str += f" (scan {selected_rr:.1f}x)"

        spot_parts = [f"Spot: {spot:.2f}"]
        if distance_from_spot is not None:
            spot_parts.append(f"Center dist: {distance_from_spot:.1f} pts")
        spot_str = " | ".join(spot_parts)

        extras: list[str] = []
        if vix is not None:
            extras.append(f"VIX: {vix:.2f}")
        if entry_step > 0:
            extras.append(f"Ladder step: {entry_step}")
        extras_str = " | ".join(extras)

        msg = (
            f"🦋 **{underlying} BUTTERFLY ENTERED** #{trade_id}{order_str}\n"
            f"> **{direction}** | Exp: {expiration}{method_str}\n"
            f"> Strikes: {lower_strike:.0f} / **{center_strike:.0f}** / "
            f"{upper_strike:.0f}  (±{wing_width} pts)\n"
            f"> {quotes_str}\n"
            f"> {spot_str}\n"
            f"> Max Profit: ${max_profit:.2f} | R/R: {rr_str}\n"
            f"> Breakevens: {lower_strike + entry_price:.2f} – {upper_strike - entry_price:.2f}\n"
        )
        if extras_str:
            msg += f"> {extras_str}\n"
        msg += f"> Entry: {time_str}"
        await self._post(msg, image_png=chart_png, image_name="entry_chart.png")

    async def notify_exit(
        self,
        trade_id: int,
        underlying: str,
        direction: str,
        exit_reason: str,
        entry_price: float,
        exit_price: float,
        pnl: float,
        peak_value: float,
        entry_time: "dt.datetime | None" = None,
        quantity: int = 1,
        manual_detail: str | None = None,
        exit_time: "dt.datetime | None" = None,
        instance_role: str | None = None,
        accounting: dict | None = None,
        fee_update: bool = False,
    ) -> bool:
        """Post an exit; *manual_detail* marks a close the operator made in Schwab."""
        emoji = "✅" if pnl > 0 else "❌"
        pnl_dollars = pnl * 100.0 * quantity
        pnl_str = (
            f"+${pnl_dollars:.2f}" if pnl > 0 else f"-${abs(pnl_dollars):.2f}"
        )
        pnl_pct = (pnl / entry_price * 100) if entry_price > 0 else 0
        pnl_pct_str = f"+{pnl_pct:.0f}%" if pnl_pct >= 0 else f"{pnl_pct:.0f}%"
        now_et = (exit_time or now_eastern()).astimezone(EASTERN)
        duration_str = ""
        if entry_time is not None:
            try:
                held = now_et - entry_time.astimezone(EASTERN)
                mins = int(held.total_seconds() // 60)
                duration_str = f" | Held: {mins}m"
            except Exception:
                pass
        title = "BUTTERFLY CLOSED MANUALLY" if manual_detail else "BUTTERFLY EXITED"
        if fee_update:
            title = "BUTTERFLY FEE UPDATE"
        role_prefix = f"[{instance_role.upper()}] " if instance_role else ""
        manual_line = f"> 🖐️ {manual_detail}\n" if manual_detail else ""
        accounting_line = ""
        pnl_label = "P&L"
        if accounting is not None:
            pnl_label = "Ledger P&L"
            gross = accounting.get("gross_pnl_usd")
            status = accounting["fee_status"]
            if gross is not None:
                accounting_line = f"> Gross: **${gross:+.2f}** | "
            else:
                accounting_line = "> "
            if status == "confirmed":
                accounting_line += (
                    f"Posted broker fees: **${accounting['actual_fees_usd']:.2f}** | "
                    f"Net: **${accounting['net_pnl_usd']:+.2f}**\n"
                )
            elif status == "provisional":
                accounting_line += (
                    "Broker fees/settlement pending; provisional net: "
                    f"${accounting['net_pnl_usd']:+.2f}\n"
                )
            else:
                accounting_line += f"Broker fees: {status}; net unavailable\n"
        update_line = (
            "> Accounting update for the previously reported close.\n" if fee_update else ""
        )
        footer = ("Posted fee reconciliation." if fee_update
                  else "EOD chart follows after market close.")
        msg = (
            f"{emoji} **{role_prefix}{underlying} {title}** #{trade_id}\n"
            f"{update_line}"
            f"> **{direction}** | Reason: `{exit_reason}`\n"
            f"{manual_line}"
            f"> Entry: ${entry_price:.2f} → Exit: ${exit_price:.2f}\n"
            f"> {pnl_label}: **{pnl_str}** ({pnl_pct_str}) | Peak: ${peak_value:.2f}\n"
            f"{accounting_line}"
            f"> Time: {now_et.strftime('%H:%M:%S ET')}{duration_str}\n"
            f"> {footer}"
        )
        return await self._post(msg, redact_errors=True)

    async def notify_eod_chart(
        self,
        trade_id: int,
        underlying: str,
        trade_date: "dt.date",
        direction: str,
        exit_reason: str,
        pnl: float,
        quantity: int,
        tent_hit: bool | None,
        chart_png: bytes,
    ) -> None:
        tent_label = "HIT" if tent_hit else "MISSED" if tent_hit is not None else "N/A"
        pnl_dollars = pnl * 100.0 * quantity
        pnl_str = (
            f"+${pnl_dollars:.2f}" if pnl > 0 else f"-${abs(pnl_dollars):.2f}"
        )
        msg = (
            f"📈 **{underlying} EOD CHART** #{trade_id} ({trade_date})\n"
            f"> **{direction}** | Exit: `{exit_reason}` | P&L: **{pnl_str}**\n"
            f"> Profit tent: **{tent_label}**"
        )
        await self._post(msg, image_png=chart_png, image_name="eod_chart.png")

    async def notify_daily_summary(
        self,
        date: dt.date,
        trades: int,
        total_pnl: float,
        win_rate: float,
    ) -> None:
        emoji = "📊"
        pnl_str = f"+${total_pnl:.2f}" if total_pnl >= 0 else f"-${abs(total_pnl):.2f}"
        msg = (
            f"{emoji} **DAILY SUMMARY** {date}\n"
            f"> Trades: {trades}\n"
            f"> Total P&L: {pnl_str}\n"
            f"> Win Rate: {win_rate * 100:.0f}%"
        )
        await self._post(msg)

    async def notify_consecutive_loss_warning(
        self,
        underlying: str,
        loss_count: int,
        recent_pnls: list[float],
    ) -> None:
        pnl_text = ", ".join(f"${pnl:.2f}" for pnl in recent_pnls[:10])
        msg = (
            f"⚠️ **{underlying} RISK WARNING**\n"
            f"> Recent closed trades show **{loss_count} consecutive losses**.\n"
            f"> Trading is **not blocked** by this warning.\n"
            f"> Recent P&L: {pnl_text}\n"
            f"> Suggested action: review strategy health and decide whether to pause, "
            f"reset, or adjust risk manually."
        )
        await self._post(msg)

    async def notify_weekly_calendar(self, calendar_text: str) -> None:
        await self._post(calendar_text)

    async def notify_error(self, error: str, context: str = "") -> None:
        msg = f"🚨 **ERROR** {context}\n```{error[:1500]}```"
        await self._post(msg)

    async def notify_messages(self, messages: list[str]) -> None:
        """Post one or more plain-text messages (e.g. morning equity scan)."""
        for message in messages:
            if message.strip():
                await self._post(message)


class TelegramNotifier:
    """Send non-blocking risk warnings to the shared Discord errors channel.

    Retain Telegram as a fallback for runtimes without the error webhook.
    """

    def __init__(
        self, instance_role: str | None = None, discord: DiscordNotifier | None = None,
    ) -> None:
        # A paper and a live bot share the Telegram chat; the role tells them apart.
        self.prefix = f"[{instance_role.upper()}] " if instance_role else ""
        self.discord = discord

    async def notify_consecutive_loss_warning(
        self,
        underlying: str,
        loss_count: int,
        recent_pnls: list[float],
    ) -> None:
        pnl_text = ", ".join(f"${pnl:.2f}" for pnl in recent_pnls[:10])
        msg = (
            f"⚠️ {self.prefix}{underlying} RISK WARNING\n"
            f"Recent closed trades show {loss_count} consecutive losses.\n"
            f"Trading is not blocked by this warning.\n"
            f"Recent P&L: {pnl_text}\n"
            "Suggested action: review strategy health and decide whether to pause, "
            "reset, or adjust risk manually."
        )
        if self.discord is not None:
            if not await self.discord.send_checked(msg):
                log.warning("discord_post_failed", context="consecutive_loss_warning")
            return
        try:
            from butterfly_guy.notify import send as send_telegram
        except ModuleNotFoundError:
            log.warning("telegram_notify_unavailable")
        else:
            if not send_telegram(msg):
                log.warning("telegram_post_failed", context="consecutive_loss_warning")
