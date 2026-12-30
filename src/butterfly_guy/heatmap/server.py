"""Read-only aiohttp web server for the SPX Butterfly Fly-Surface Heatmap."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import mimetypes
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from butterfly_guy.core.logging import get_logger
from butterfly_guy.core.time_utils import EASTERN
from butterfly_guy.heatmap.models import (
    DEFAULT_WIDTHS,
    ChainSnapshot,
    FlySurfacePayload,
    sanitize_json,
)

if TYPE_CHECKING:
    from butterfly_guy.core.config import AppConfig
    from butterfly_guy.heatmap.adapters import AdapterRegistry

logger = get_logger(__name__)

STATIC_DIR = Path(__file__).with_name("static")
_FALLBACK_STATIC_DIRS: tuple[Path, ...] = (
    Path("/app/src/butterfly_guy/heatmap/static"),
    Path(__file__).resolve().parents[3] / "src" / "butterfly_guy" / "heatmap" / "static",
)


def _resolve_static_dir() -> Path:
    """Resolve static assets, falling back to repo/container paths if wheel omits them."""
    if (STATIC_DIR / "index.html").is_file():
        return STATIC_DIR.resolve()
    for candidate in _FALLBACK_STATIC_DIRS:
        if (candidate / "index.html").is_file():
            return candidate.resolve()
    return STATIC_DIR.resolve()


MAX_WIDTHS = 10
MIN_WIDTH = 1
MAX_WIDTH = 200
MIN_STRIKE_RANGE = 25.0
MAX_STRIKE_RANGE = 200.0
DEFAULT_STRIKE_RANGE = 150.0
DEFAULT_ALLOWED_UNDERLYINGS: tuple[str, ...] = ("SPX",)
COMPUTE_CONCURRENCY = 2
COMPUTE_WAIT_TIMEOUT = 0.5
SURFACE_CACHE_MAX = 64
SURFACE_CACHE_TTL_HISTORICAL = 600.0
SURFACE_CACHE_TTL_TODAY = 4.0
LIVE_CACHE_MAX = 16
LIVE_CACHE_TTL = 4.0
_LIVE_UNAVAILABLE_MSG = "Live market data is temporarily unavailable"
_UNDERLYING_RE = re.compile(r"^[A-Z0-9.$^-]{1,12}$")

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

_EXTRA_MIME_TYPES = {
    ".css": "text/css",
    ".html": "text/html",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
}

SurfaceFn = Callable[..., FlySurfacePayload]


class _ValidationError(ValueError):
    """Raised when HTTP query or path parameters fail validation."""


def _new_request_id() -> str:
    return uuid.uuid4().hex[:8]


def _compute_and_serialize(
    fn: SurfaceFn,
    snapshot: ChainSnapshot,
    *,
    widths: tuple[int, ...],
    strike_range: float,
    include_bg_overlay: bool,
    bg_config: AppConfig | None,
) -> bytes:
    payload = fn(
        snapshot,
        widths=widths,
        strike_range=strike_range,
        include_bg_overlay=include_bg_overlay,
        bg_config=bg_config,
    )
    return json.dumps(sanitize_json(payload.to_dict()), allow_nan=False).encode("utf-8")


def _cache_get(
    cache: OrderedDict[tuple[Any, ...], tuple[float, bytes]],
    key: tuple[Any, ...],
    ttl: float,
    now: float,
) -> bytes | None:
    entry = cache.get(key)
    if entry is None:
        return None
    cached_at, body = entry
    if now - cached_at > ttl:
        cache.pop(key, None)
        return None
    cache.move_to_end(key)
    return body


def _cache_put(
    cache: OrderedDict[tuple[Any, ...], tuple[float, bytes]],
    key: tuple[Any, ...],
    body: bytes,
    now: float,
    max_entries: int,
) -> None:
    cache[key] = (now, body)
    cache.move_to_end(key)
    while len(cache) > max_entries:
        cache.popitem(last=False)


def compute_fly_surface(
    snapshot: ChainSnapshot,
    *,
    widths: tuple[int, ...] = DEFAULT_WIDTHS,
    strike_range: float = DEFAULT_STRIKE_RANGE,
    include_bg_overlay: bool = True,
    bg_config: AppConfig | None = None,
    risk_free_rate: float = 0.045,
) -> FlySurfacePayload:
    """Delegate to the heatmap surface module (lazy import for clean decoupling)."""
    from butterfly_guy.heatmap.surface import compute_fly_surface as _compute

    return _compute(
        snapshot,
        widths=widths,
        strike_range=strike_range,
        include_bg_overlay=include_bg_overlay,
        bg_config=bg_config,
        risk_free_rate=risk_free_rate,
    )


def _json_response(payload: Any, status: int = 200) -> web.Response:
    """Return a strict JSON response with non-finite floats sanitized to null."""
    body = json.dumps(sanitize_json(payload), allow_nan=False)
    return web.Response(text=body, status=status, content_type="application/json")


def _parse_iso_date(raw: str | None, *, name: str, required: bool = False) -> dt.date | None:
    if raw is None or raw.strip() == "":
        if required:
            raise _ValidationError(f"Missing required query parameter '{name}'")
        return None
    text = raw.strip()
    try:
        parsed = dt.date.fromisoformat(text)
    except ValueError as exc:
        raise _ValidationError(
            f"Invalid ISO date for '{name}': {text!r} (expected YYYY-MM-DD)"
        ) from exc
    if text != parsed.isoformat():
        raise _ValidationError(f"Invalid ISO date for '{name}': {text!r} (expected YYYY-MM-DD)")
    return parsed


def _parse_underlying(
    raw: str | None,
    *,
    allowed: frozenset[str] | None = None,
) -> str:
    value = (raw or "SPX").strip().upper()
    if not _UNDERLYING_RE.match(value):
        raise _ValidationError(f"Invalid underlying symbol: {raw!r}")
    if allowed is not None and value not in allowed:
        raise _ValidationError("Unsupported underlying")
    return value


def _parse_source(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip()
    return value or None


def _parse_non_negative_int(raw: str | None, *, name: str, default: int = 0) -> int:
    if raw is None or raw.strip() == "":
        return default
    text = raw.strip()
    try:
        value = int(text)
    except ValueError as exc:
        raise _ValidationError(f"'{name}' must be an integer, got {text!r}") from exc
    if value < 0:
        raise _ValidationError(f"'{name}' must be a non-negative integer, got {value}")
    return value


def _parse_widths(raw: str | None) -> tuple[int, ...]:
    if raw is None:
        return DEFAULT_WIDTHS
    text = raw.strip()
    if not text:
        raise _ValidationError("'widths' cannot be empty")
    parts = text.split(",")
    if len(parts) > MAX_WIDTHS:
        raise _ValidationError(f"'widths' supports at most {MAX_WIDTHS} values")
    parsed: list[int] = []
    for part in parts:
        token = part.strip()
        if not token:
            raise _ValidationError(f"Invalid empty entry in 'widths': {raw!r}")
        try:
            width = int(token)
        except ValueError as exc:
            raise _ValidationError(f"Invalid width value {token!r}; expected integer") from exc
        if width < MIN_WIDTH or width > MAX_WIDTH:
            raise _ValidationError(
                f"Width {width} out of allowed range [{MIN_WIDTH}, {MAX_WIDTH}]"
            )
        parsed.append(width)
    return tuple(sorted(set(parsed)))


def _parse_strike_range(raw: str | None, *, default: float = DEFAULT_STRIKE_RANGE) -> float:
    if raw is None or raw.strip() == "":
        return default
    text = raw.strip()
    try:
        value = float(text)
    except ValueError as exc:
        raise _ValidationError(f"'strike_range' must be a number, got {text!r}") from exc
    if not math.isfinite(value) or value < MIN_STRIKE_RANGE or value > MAX_STRIKE_RANGE:
        raise _ValidationError(
            f"'strike_range' must be between {MIN_STRIKE_RANGE:g} and {MAX_STRIKE_RANGE:g}"
        )
    return value


def _parse_bool(raw: str | None, *, name: str, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    token = raw.strip().lower()
    if token in _TRUE_VALUES:
        return True
    if token in _FALSE_VALUES:
        return False
    raise _ValidationError(f"Invalid boolean for '{name}': {raw!r}")


def _guess_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIME_TYPES:
        return _EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _classify_adapter_error(exc: Exception) -> tuple[int, str, bool] | None:
    try:
        from butterfly_guy.heatmap.adapters import (
            AdapterUnavailableError,
            SessionNotFoundError,
        )
    except ImportError:
        return None
    if isinstance(exc, SessionNotFoundError):
        return 404, str(exc) or "Session not found", False
    if isinstance(exc, AdapterUnavailableError):
        return 503, _LIVE_UNAVAILABLE_MSG, True
    return None


@web.middleware
async def _error_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Any],
) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if request.path.startswith("/api/"):
            return _json_response({"error": exc.reason or "Request error"}, status=exc.status)
        raise
    except _ValidationError as exc:
        return _json_response({"error": str(exc)}, status=400)
    except KeyError as exc:
        detail = exc.args[0] if exc.args else "unknown"
        return _json_response({"error": f"Not found: {detail}"}, status=404)
    except IndexError as exc:
        return _json_response(
            {"error": str(exc) or "Frame index out of range"},
            status=400,
        )
    except NotImplementedError as exc:
        request_id = _new_request_id()
        logger.warning(
            "heatmap_not_implemented",
            path=request.path,
            method=request.method,
            request_id=request_id,
            error=str(exc),
        )
        return _json_response(
            {"error": _LIVE_UNAVAILABLE_MSG, "request_id": request_id},
            status=503,
        )
    except Exception as exc:
        classified = _classify_adapter_error(exc)
        if classified is not None:
            status, message, sanitize = classified
            if sanitize:
                request_id = _new_request_id()
                logger.warning(
                    "heatmap_adapter_unavailable",
                    path=request.path,
                    method=request.method,
                    request_id=request_id,
                    error=str(exc),
                )
                return _json_response(
                    {"error": message, "request_id": request_id},
                    status=status,
                )
            return _json_response({"error": message}, status=status)
        request_id = _new_request_id()
        logger.exception(
            "heatmap_request_error",
            path=request.path,
            method=request.method,
            request_id=request_id,
        )
        return _json_response(
            {"error": "Internal server error", "request_id": request_id},
            status=500,
        )


def create_app(
    registry: AdapterRegistry,
    *,
    bg_config: AppConfig | None = None,
    surface_fn: SurfaceFn | None = None,
    auto_live: bool = False,
    allowed_underlyings: tuple[str, ...] = DEFAULT_ALLOWED_UNDERLYINGS,
    required_sources: tuple[str, ...] = (),
    live_cache_ttl: float = LIVE_CACHE_TTL,
) -> web.Application:
    """Create the read-only aiohttp web application for the Fly-Surface Heatmap."""
    static_root = _resolve_static_dir()
    allowed_set = frozenset(u.strip().upper() for u in allowed_underlyings if u and u.strip())
    normalized_required = tuple(
        dict.fromkeys(name.strip() for name in required_sources if name and name.strip())
    )
    compute_sem = asyncio.Semaphore(COMPUTE_CONCURRENCY)
    surface_cache: OrderedDict[tuple[Any, ...], tuple[float, bytes]] = OrderedDict()
    live_cache: OrderedDict[tuple[Any, ...], tuple[float, bytes]] = OrderedDict()
    key_locks: dict[tuple[Any, ...], asyncio.Lock] = {}
    key_waiters: dict[tuple[Any, ...], int] = {}
    app = web.Application(middlewares=[_error_middleware])

    def _get_surface_fn() -> SurfaceFn:
        return surface_fn if surface_fn is not None else compute_fly_surface

    async def _run_compute(
        snapshot: ChainSnapshot,
        *,
        widths: tuple[int, ...],
        strike_range: float,
        include_bg_overlay: bool,
    ) -> bytes | None:
        try:
            await asyncio.wait_for(compute_sem.acquire(), timeout=COMPUTE_WAIT_TIMEOUT)
        except TimeoutError:
            return None
        try:
            return await asyncio.to_thread(
                _compute_and_serialize,
                _get_surface_fn(),
                snapshot,
                widths=widths,
                strike_range=strike_range,
                include_bg_overlay=include_bg_overlay,
                bg_config=bg_config,
            )
        finally:
            compute_sem.release()

    async def _with_key_lock(
        key: tuple[Any, ...],
        fn: Callable[[], Any],
    ) -> Any:
        lock = key_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            key_locks[key] = lock
        key_waiters[key] = key_waiters.get(key, 0) + 1
        try:
            async with lock:
                return await fn()
        finally:
            remaining = key_waiters.get(key, 1) - 1
            if remaining <= 0:
                key_waiters.pop(key, None)
                key_locks.pop(key, None)
            else:
                key_waiters[key] = remaining

    async def handle_index(request: web.Request) -> web.Response:
        del request
        index_path = (static_root / "index.html").resolve()
        if not index_path.is_relative_to(static_root) or not index_path.is_file():
            return _json_response({"error": "index.html not found"}, status=404)
        return web.Response(
            body=index_path.read_bytes(),
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def handle_static(request: web.Request) -> web.Response:
        filename = request.match_info["filename"]
        if not filename or "\x00" in filename:
            return _json_response({"error": "Invalid static path"}, status=400)
        candidate = (static_root / filename).resolve()
        if not candidate.is_relative_to(static_root):
            return _json_response({"error": "Forbidden"}, status=403)
        if not candidate.is_file():
            return _json_response({"error": "Static file not found"}, status=404)
        content_type = _guess_content_type(candidate)
        return web.Response(
            body=candidate.read_bytes(),
            content_type=content_type,
            headers={"Cache-Control": "no-cache"},
        )

    def _live_source_names() -> list[str]:
        return [
            item["name"] if isinstance(item, dict) else str(item)
            for item in registry.live_sources()
        ]

    async def handle_health(request: web.Request) -> web.Response:
        del request
        sources = registry.list_sources()
        return _json_response(
            {
                "status": "ok",
                "default_source": registry.default_name,
                "sources": [s["name"] for s in sources],
                "live_sources": _live_source_names(),
                "required_sources": list(normalized_required),
                "auto_live": bool(auto_live),
            }
        )

    async def handle_ready(request: web.Request) -> web.Response:
        del request
        source_names = [s["name"] for s in registry.list_sources()]
        unhealthy: list[str] = []
        if not source_names:
            unhealthy.append("no_sources_registered")
        for req_name in normalized_required:
            if req_name not in source_names:
                unhealthy.append(req_name)
                continue
            try:
                adapter = registry.get(req_name)
                ping = getattr(adapter, "ping", None)
                if callable(ping):
                    ok = await ping()
                    if not ok:
                        unhealthy.append(req_name)
            except Exception as exc:
                logger.warning(
                    "heatmap_ready_ping_failed",
                    source=req_name,
                    error=str(exc),
                )
                unhealthy.append(req_name)
        if unhealthy:
            return _json_response(
                {
                    "ready": False,
                    "unhealthy": unhealthy,
                    "sources": source_names,
                },
                status=503,
            )
        return _json_response(
            {
                "ready": True,
                "sources": source_names,
                "required_sources": list(normalized_required),
            }
        )

    async def handle_sources(request: web.Request) -> web.Response:
        del request
        return _json_response(
            {
                "default_source": registry.default_name,
                "sources": registry.list_sources(),
                "auto_live": bool(auto_live),
            }
        )

    async def handle_sessions(request: web.Request) -> web.Response:
        source = _parse_source(request.query.get("source"))
        underlying = _parse_underlying(request.query.get("underlying"), allowed=allowed_set)
        adapter = registry.get(source)
        sessions = await adapter.list_sessions(underlying=underlying)
        return _json_response(
            {
                "source": adapter.name,
                "underlying": underlying,
                "sessions": [s.to_dict() for s in sessions],
            }
        )

    async def handle_timeline(request: web.Request) -> web.Response:
        session_date = _parse_iso_date(request.match_info["date"], name="date", required=True)
        assert session_date is not None
        source = _parse_source(request.query.get("source"))
        underlying = _parse_underlying(request.query.get("underlying"), allowed=allowed_set)
        expiration = _parse_iso_date(request.query.get("expiration"), name="expiration")
        adapter = registry.get(source)
        timeline = await adapter.get_timeline(
            session_date,
            underlying=underlying,
            expiration=expiration,
        )
        return _json_response(timeline.to_dict())

    async def handle_surface(request: web.Request) -> web.Response:
        session_date = _parse_iso_date(request.query.get("date"), name="date", required=True)
        assert session_date is not None
        source = _parse_source(request.query.get("source"))
        idx = _parse_non_negative_int(request.query.get("idx"), name="idx", default=0)
        underlying = _parse_underlying(request.query.get("underlying"), allowed=allowed_set)
        expiration = _parse_iso_date(request.query.get("expiration"), name="expiration")
        widths = _parse_widths(request.query.get("widths"))
        strike_range = _parse_strike_range(request.query.get("strike_range"))
        include_bg_overlay = _parse_bool(
            request.query.get("include_bg_overlay"),
            name="include_bg_overlay",
            default=True,
        )
        adapter = registry.get(source)
        today_et = dt.datetime.now(EASTERN).date()
        ttl = (
            SURFACE_CACHE_TTL_TODAY
            if session_date >= today_et
            else SURFACE_CACHE_TTL_HISTORICAL
        )
        cache_key = (
            "surface",
            adapter.name,
            underlying,
            session_date,
            expiration,
            idx,
            tuple(widths),
            strike_range,
            include_bg_overlay,
        )
        cached = _cache_get(surface_cache, cache_key, ttl, time.monotonic())
        if cached is not None:
            return web.Response(body=cached, content_type="application/json")

        async def _produce() -> web.Response:
            hit = _cache_get(surface_cache, cache_key, ttl, time.monotonic())
            if hit is not None:
                return web.Response(body=hit, content_type="application/json")
            snapshot = await adapter.get_snapshot(
                session_date,
                idx,
                underlying=underlying,
                expiration=expiration,
            )
            body = await _run_compute(
                snapshot,
                widths=widths,
                strike_range=strike_range,
                include_bg_overlay=include_bg_overlay,
            )
            if body is None:
                return _json_response({"error": "Server busy; retry shortly"}, status=503)
            _cache_put(surface_cache, cache_key, body, time.monotonic(), SURFACE_CACHE_MAX)
            return web.Response(body=body, content_type="application/json")

        return await _with_key_lock(cache_key, _produce)

    async def handle_live_surface(request: web.Request) -> web.Response:
        source = _parse_source(request.query.get("source"))
        underlying = _parse_underlying(request.query.get("underlying"), allowed=allowed_set)
        expiration = _parse_iso_date(request.query.get("expiration"), name="expiration")
        widths = _parse_widths(request.query.get("widths"))
        strike_range = _parse_strike_range(request.query.get("strike_range"))
        include_bg_overlay = _parse_bool(
            request.query.get("include_bg_overlay"),
            name="include_bg_overlay",
            default=True,
        )
        if source is not None:
            adapter = registry.get(source)
            if not adapter.supports_live:
                return _json_response(
                    {"error": f"Source '{adapter.name}' does not support live snapshots"},
                    status=503,
                )
        else:
            live_names = _live_source_names()
            if not live_names:
                return _json_response(
                    {"error": "No live data source available"},
                    status=503,
                )
            adapter = registry.get(live_names[0])

        cache_key = (
            "live",
            adapter.name,
            underlying,
            expiration,
            tuple(widths),
            strike_range,
            include_bg_overlay,
        )
        cached = _cache_get(live_cache, cache_key, live_cache_ttl, time.monotonic())
        if cached is not None:
            return web.Response(body=cached, content_type="application/json")

        async def _produce() -> web.Response:
            hit = _cache_get(live_cache, cache_key, live_cache_ttl, time.monotonic())
            if hit is not None:
                return web.Response(body=hit, content_type="application/json")
            try:
                snapshot = await adapter.get_live_snapshot(
                    underlying=underlying,
                    expiration=expiration,
                )
            except (OSError, TimeoutError) as exc:
                request_id = _new_request_id()
                logger.warning(
                    "heatmap_live_upstream_error",
                    source=adapter.name,
                    request_id=request_id,
                    error=str(exc),
                )
                return _json_response(
                    {"error": _LIVE_UNAVAILABLE_MSG, "request_id": request_id},
                    status=503,
                )

            body = await _run_compute(
                snapshot,
                widths=widths,
                strike_range=strike_range,
                include_bg_overlay=include_bg_overlay,
            )
            if body is None:
                return _json_response({"error": "Server busy; retry shortly"}, status=503)
            _cache_put(live_cache, cache_key, body, time.monotonic(), LIVE_CACHE_MAX)
            return web.Response(body=body, content_type="application/json")

        return await _with_key_lock(cache_key, _produce)

    async def _on_cleanup(_app: web.Application) -> None:
        await registry.close_all()

    app.on_cleanup.append(_on_cleanup)
    app.router.add_get("/", handle_index)
    app.router.add_get("/static/{filename:.+}", handle_static)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/ready", handle_ready)
    app.router.add_get("/api/sources", handle_sources)
    app.router.add_get("/api/sessions", handle_sessions)
    app.router.add_get("/api/session/{date}/timeline", handle_timeline)
    app.router.add_get("/api/surface", handle_surface)
    app.router.add_get("/api/live/surface", handle_live_surface)
    return app
