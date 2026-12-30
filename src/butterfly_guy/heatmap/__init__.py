"""Read-only SPX Butterfly Fly-Surface Heatmap package."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiohttp import web

    from butterfly_guy.core.config import AppConfig
    from butterfly_guy.heatmap.adapters import AdapterRegistry
    from butterfly_guy.heatmap.models import ChainSnapshot, FlySurfacePayload


def compute_fly_surface(
    snapshot: ChainSnapshot,
    *,
    widths: tuple[int, ...] = (10, 15, 20, 25, 30, 35, 40, 45, 50),
    strike_range: float = 150.0,
    include_bg_overlay: bool = True,
    bg_config: AppConfig | None = None,
    risk_free_rate: float = 0.045,
) -> FlySurfacePayload:
    from butterfly_guy.heatmap.surface import compute_fly_surface as _compute

    return _compute(
        snapshot,
        widths=widths,
        strike_range=strike_range,
        include_bg_overlay=include_bg_overlay,
        bg_config=bg_config,
        risk_free_rate=risk_free_rate,
    )


def create_app(
    registry: AdapterRegistry,
    *,
    bg_config: AppConfig | None = None,
) -> web.Application:
    from butterfly_guy.heatmap.server import create_app as _create_app

    return _create_app(registry, bg_config=bg_config)


__all__ = ["compute_fly_surface", "create_app"]
