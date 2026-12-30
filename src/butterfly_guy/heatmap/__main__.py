"""CLI entry point for the read-only SPX Butterfly Fly-Surface Heatmap server."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from butterfly_guy.core.config import load_config
from butterfly_guy.core.logging import get_logger, setup_logging
from butterfly_guy.heatmap.server import create_app

if TYPE_CHECKING:
    from butterfly_guy.core.config import AppConfig

logger = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the heatmap web server."""
    parser = argparse.ArgumentParser(
        prog="python -m butterfly_guy.heatmap",
        description="Run the read-only SPX Butterfly Fly-Surface Heatmap web server.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8088, help="Bind port (default: 8088)")
    parser.add_argument("--parquet-dir", default=None, help="Directory of Parquet chain caches")
    parser.add_argument(
        "--subminute-dir",
        default=None,
        help="Directory of sub-minute JSONL.zst chain recordings",
    )
    parser.add_argument(
        "--no-subminute",
        action="store_true",
        help="Disable the sub-minute JSONL.zst replay adapter",
    )
    parser.add_argument("--db-dsn", default=None, help="Read-only TimescaleDB/Postgres DSN")
    parser.add_argument(
        "--use-db",
        action="store_true",
        help="Resolve TimescaleDB DSN from .env via load_config().database.dsn (zero CLI secrets)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Auto-start the UI in live polling mode when a live-capable source is connected",
    )
    parser.add_argument("--gateway-url", default=None, help="SchwabGateway base URL for live mode")
    parser.add_argument(
        "--gateway-api-key",
        default=None,
        help="SchwabGateway API key (defaults to SCHWAB_GATEWAY_API_KEY when --gateway-url is set)",
    )
    parser.add_argument(
        "--config",
        default="configs/config.yaml",
        help=(
            "Path to Butterfly Guy YAML config for read-only overlay "
            "(default: configs/config.yaml)"
        ),
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=5.0,
        help="Live snapshot poll/cache interval in seconds (default: 5.0)",
    )
    return parser


def _load_overlay_config(config_path: str) -> AppConfig | None:
    path = Path(config_path)
    if not path.exists():
        logger.warning("heatmap_config_missing", config=str(path))
        return None
    try:
        return load_config(path, env_file=os.devnull)
    except Exception as exc:
        logger.warning("heatmap_config_load_failed", config=str(path), error=str(exc))
        return None


async def _serve(args: argparse.Namespace, bg_config: AppConfig | None) -> None:
    gateway_api_key = args.gateway_api_key
    if gateway_api_key is None and args.gateway_url:
        gateway_api_key = os.getenv("SCHWAB_GATEWAY_API_KEY")

    db_dsn = args.db_dsn
    if db_dsn is None and args.use_db:
        try:
            db_cfg = load_config(args.config).database
            db_dsn = db_cfg.dsn
            logger.info(
                "heatmap_db_config_resolved",
                host=db_cfg.host,
                port=db_cfg.port,
                database=db_cfg.name,
            )
        except Exception as exc:
            logger.warning("heatmap_db_config_failed", config=args.config, error=str(exc))

    prefer_source: str | None = None
    if args.gateway_url:
        prefer_source = "live_gateway"
    elif args.use_db or db_dsn:
        prefer_source = "timescaledb"

    env_disable_subminute = os.getenv("HEATMAP_DISABLE_SUBMINUTE", "").strip().lower() in {
        "1",
        "true",
    }
    disable_subminute = bool(args.no_subminute or env_disable_subminute)
    require_db = bool(args.use_db or db_dsn)
    required_sources: tuple[str, ...] = ("timescaledb",) if require_db else ()

    from butterfly_guy.heatmap.adapters import build_default_registry

    registry = await build_default_registry(
        parquet_dir=args.parquet_dir,
        subminute_dir=args.subminute_dir,
        db_dsn=db_dsn,
        gateway_url=args.gateway_url,
        gateway_api_key=gateway_api_key,
        poll_interval=args.poll_interval,
        prefer_source=prefer_source,
        enable_subminute=not disable_subminute,
        require_db=require_db,
    )

    sources = registry.list_sources()
    source_names = [s["name"] for s in sources]
    if (args.use_db or db_dsn) and "timescaledb" not in source_names:
        logger.warning(
            "heatmap_timescaledb_unavailable",
            hint="Verify host/port or SSH tunnel to TimescaleDB; falling back to local replay.",
        )

    live_names = [
        item["name"] if isinstance(item, dict) else str(item)
        for item in registry.live_sources()
    ]
    logger.info(
        "heatmap_starting",
        url=f"http://{args.host}:{args.port}",
        default_source=registry.default_name,
        sources=source_names,
        live_sources=live_names,
        required_sources=list(required_sources),
        subminute_enabled=not disable_subminute,
        auto_live=bool(args.live),
        overlay_config_loaded=bg_config is not None,
    )

    app = create_app(
        registry,
        bg_config=bg_config,
        auto_live=bool(args.live),
        required_sources=required_sources,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=args.host, port=args.port)
    await site.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        await runner.cleanup()


def main(argv: Sequence[str] | None = None) -> None:
    """Parse CLI flags, discover data adapters, and run the aiohttp server."""
    setup_logging(log_level="INFO", json_output=False)
    args = build_parser().parse_args(argv)
    bg_config = _load_overlay_config(args.config)
    try:
        asyncio.run(_serve(args, bg_config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
