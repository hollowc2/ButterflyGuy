"""Standalone CLI for the unconditional 5-second SPX 0-DTE quote recorder.

Supports:
  - Daemon mode across trading sessions (default)
  - ``--single-session`` (record and finalize one session, then exit)
  - ``--probe --sizes 50,100`` (single-shot read-only batch-size/latency probe)
  - ``--finalize-date YYYY-MM-DD`` (compress and write manifest for an existing .jsonl)
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import signal
import sys
from pathlib import Path
from typing import Literal

from butterfly_guy.core.logging import get_logger, setup_logging
from butterfly_guy.core.time_utils import EASTERN, is_trading_day, market_close_time, now_utc
from butterfly_guy.data.spx_subminute_recorder import (
    DirectQuoteTransport,
    GatewayQuoteTransport,
    QuoteBatchTransport,
    RecorderConfig,
    SpxSubminuteRecorder,
    finalize_session,
    run_probe,
)

log = get_logger(__name__)


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw not in (None, "") else default


def _build_recorder_config() -> RecorderConfig:
    sides_raw = os.getenv("SPX_RECORDER_SIDES", "gap").strip().lower()
    sides: Literal["gap", "both"] = "both" if sides_raw == "both" else "gap"
    return RecorderConfig(
        out_dir=Path(os.getenv("SPX_RECORDER_OUT_DIR", "data/spx-subminute")),
        chain_cache_dir=Path(os.getenv("SPX_RECORDER_CHAIN_CACHE_DIR", "data/chains")),
        interval_seconds=_env_float("SPX_RECORDER_INTERVAL_SECONDS", 5.0),
        degraded_interval_seconds=_env_float("SPX_RECORDER_DEGRADED_INTERVAL_SECONDS", 15.0),
        align_offset_seconds=_env_float("SPX_RECORDER_ALIGN_OFFSET_SECONDS", 2.0),
        sides=sides,
    )


async def _build_transport(transport_name: str) -> QuoteBatchTransport:
    if transport_name == "gateway":
        base_url = os.getenv("SCHWAB_GATEWAY_URL", "http://schwab-gateway:8011")
        api_key = os.getenv("SCHWAB_RECORDER_GATEWAY_API_KEY") or os.getenv(
            "SCHWAB_GATEWAY_API_KEY", ""
        )
        if not api_key:
            raise RuntimeError(
                "SCHWAB_RECORDER_GATEWAY_API_KEY or SCHWAB_GATEWAY_API_KEY is required"
            )
        return GatewayQuoteTransport(base_url, api_key)

    if transport_name == "direct":
        from butterfly_guy.core.config import load_config
        from butterfly_guy.data.schwab_client import SchwabClientWrapper

        cfg = load_config("configs/config.yaml")
        wrapper = SchwabClientWrapper(cfg.schwab)
        await wrapper.initialize()
        return DirectQuoteTransport(wrapper)

    raise ValueError(f"unknown SPX_RECORDER_TRANSPORT: {transport_name!r}")


def _next_session_date(now: dt.datetime) -> dt.date:
    now_et = now.astimezone(EASTERN)
    candidate = now_et.date()
    if is_trading_day(candidate) and now_et.time() < market_close_time(candidate):
        return candidate
    candidate += dt.timedelta(days=1)
    while not is_trading_day(candidate):
        candidate += dt.timedelta(days=1)
    return candidate


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass


async def _run_async(args: argparse.Namespace) -> int:
    cfg = _build_recorder_config()
    if args.finalize_date:
        target_date = dt.date.fromisoformat(args.finalize_date)
        manifest = finalize_session(target_date, cfg.out_dir, remove_plain=not args.keep_plain)
        print(json.dumps({"manifest": str(manifest)}, indent=2))
        return 0

    transport_name = (
        args.transport or os.getenv("SPX_RECORDER_TRANSPORT", "gateway")
    ).strip().lower()
    transport = await _build_transport(transport_name)
    try:
        if args.probe:
            sizes = [int(s.strip()) for s in args.sizes.split(",") if s.strip()]
            probe_date = (
                dt.date.fromisoformat(args.date)
                if args.date
                else _next_session_date(now_utc())
            )
            payload = await run_probe(
                transport,
                session_date=probe_date,
                chain_cache_dir=cfg.chain_cache_dir,
                sizes=sizes,
                spot_fallback=args.spot,
            )
            print(json.dumps(payload, indent=2))
            return 0

        stop_event = asyncio.Event()
        _install_signal_handlers(stop_event)
        recorder = SpxSubminuteRecorder(cfg, transport)

        while not stop_event.is_set():
            target_date = (
                dt.date.fromisoformat(args.date)
                if args.date
                else _next_session_date(now_utc())
            )
            manifest = await recorder.record_session(target_date, stop_event=stop_event)
            if manifest is not None:
                log.info("subminute_session_finalized", manifest=str(manifest))
            if args.single_session or args.date:
                break
            # Sleep briefly so the next iteration advances to the next trading day.
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=60.0)
            except TimeoutError:
                pass
        return 0
    finally:
        await transport.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("gateway", "direct"), default=None)
    parser.add_argument("--date", default=None, help="target session YYYY-MM-DD")
    parser.add_argument("--single-session", action="store_true")
    parser.add_argument("--probe", action="store_true", help="single-shot read-only probe")
    parser.add_argument("--sizes", default="50,100", help="comma-separated batch sizes for --probe")
    parser.add_argument(
        "--spot", type=float, default=None, help="optional spot fallback for off-hours --probe"
    )
    parser.add_argument("--finalize-date", default=None, help="compress & manifest YYYY-MM-DD")
    parser.add_argument("--keep-plain", action="store_true", help="retain .jsonl after finalize")
    return parser


def main(argv: list[str] | None = None) -> int:
    setup_logging(os.getenv("MONITORING__LOG_LEVEL", "INFO"))
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return int(asyncio.run(_run_async(args)))


if __name__ == "__main__":
    raise SystemExit(main())
