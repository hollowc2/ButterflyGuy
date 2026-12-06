"""Post the 10:00 ET SPX butterfly snapshot to the ButterflyGuy trades channel.

Read-only: gateway market data only; never touches orders, positions or the database.
Posts through DISCORD_WEBHOOK_URL, the channel that carries SPX trade posts and EOD
charts. Archives each report under reports/spx_snapshot/.

Cron: weekdays 14:00 and 15:00 UTC; the job runs only in the 10:00 ET slot, so one
of the two fires in either daylight or standard time. See infra/cron/spx_snapshot.cron.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from dotenv import dotenv_values
from schwab_gateway_sdk.client import GatewayMarketDataClient

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from send_daily_report_card import load_report_gateway_settings  # noqa: E402

from butterfly_guy.core.config import load_config  # noqa: E402
from butterfly_guy.core.logging import setup_logging  # noqa: E402
from butterfly_guy.core.time_utils import is_market_open, now_eastern  # noqa: E402
from butterfly_guy.reports.spx_snapshot import (  # noqa: E402
    collect_spx_snapshot,
    format_spx_snapshot,
)
from butterfly_guy.services.notifier import DiscordNotifier  # noqa: E402

SLOT_START = dt.time(10, 0)
SLOT_END = dt.time(10, 5)


async def main() -> int:
    parser = argparse.ArgumentParser(description="Post the SPX butterfly snapshot to Discord")
    parser.add_argument("--config", default="configs/config.yaml")
    parser.add_argument("--report-dir", default="reports/spx_snapshot")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print and archive the report without posting; runs outside the 10:00 ET slot",
    )
    args = parser.parse_args()

    setup_logging()
    started = now_eastern()
    if not is_market_open(started) or started.time() < dt.time(9, 31):
        print("Skipped: outside the cash session")
        return 0
    if not args.dry_run and not SLOT_START <= started.time() < SLOT_END:
        print("Skipped: outside the 10:00 ET slot")
        return 0

    webhook = os.environ.get("DISCORD_WEBHOOK_URL") or dotenv_values(ROOT / ".env").get(
        "DISCORD_WEBHOOK_URL", ""
    )
    if not args.dry_run and not webhook:
        print("ERROR: DISCORD_WEBHOOK_URL not configured")
        return 1

    config = load_config(args.config)
    settings = load_report_gateway_settings()
    client = GatewayMarketDataClient(
        settings.gateway_url, settings.gateway_api_key.get_secret_value()
    )
    try:
        snapshot = await collect_spx_snapshot(client, started, config)
    finally:
        await client.close()

    report = format_spx_snapshot(snapshot)
    directory = Path(args.report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stem = started.strftime("%Y-%m-%d_%H%M%S")
    (directory / f"{stem}.md").write_text(report + "\n")
    (directory / f"{stem}.json").write_text(json.dumps(asdict(snapshot), indent=2) + "\n")

    if args.dry_run:
        print(report)
        return 0
    if not await DiscordNotifier(webhook).send_checked(report):
        print("ERROR: Discord rejected the SPX snapshot")
        return 1
    print(f"OK: sent SPX snapshot (archive {stem})")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
