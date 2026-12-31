"""Integration tests for the read-only Fly-Surface Heatmap aiohttp server."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from butterfly_guy.heatmap import server
from butterfly_guy.heatmap.__main__ import build_parser
from butterfly_guy.heatmap.models import (
    DEFAULT_WIDTHS,
    ChainSnapshot,
    FlySurfacePayload,
    SessionSummary,
    SessionTimeline,
    TimelineFrame,
)


class FakeAdapter:
    """Minimal in-memory adapter matching the HeatmapAdapter protocol."""

    def __init__(
        self,
        name: str,
        *,
        label: str | None = None,
        supports_live: bool = False,
        fail_live: Exception | None = None,
        fail_sessions: Exception | None = None,
        fail_timeline: Exception | None = None,
        fail_snapshot: Exception | None = None,
        ping_result: bool | Exception | None = None,
    ) -> None:
        self.name = name
        self.label = label or name.title()
        self.supports_live = supports_live
        self.fail_live = fail_live
        self.fail_sessions = fail_sessions
        self.fail_timeline = fail_timeline
        self.fail_snapshot = fail_snapshot
        self.ping_result = ping_result
        self.last_calls: list[tuple[str, dict[str, Any]]] = []

    async def ping(self) -> bool:
        if isinstance(self.ping_result, Exception):
            raise self.ping_result
        return True if self.ping_result is None else self.ping_result

    async def list_sessions(self, underlying: str = "SPX") -> list[SessionSummary]:
        self.last_calls.append(("list_sessions", {"underlying": underlying}))
        if self.fail_sessions is not None:
            raise self.fail_sessions
        return [
            SessionSummary(
                source=self.name,
                session_date="2026-06-03",
                underlying=underlying,
                expirations=["2026-06-03", "2026-06-04"],
                frame_count=2,
            )
        ]

    async def get_timeline(
        self,
        session_date: dt.date,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> SessionTimeline:
        self.last_calls.append(
            (
                "get_timeline",
                {
                    "session_date": session_date,
                    "underlying": underlying,
                    "expiration": expiration,
                },
            )
        )
        if self.fail_timeline is not None:
            raise self.fail_timeline
        exp = (expiration or session_date).isoformat()
        return SessionTimeline(
            source=self.name,
            underlying=underlying,
            session_date=session_date.isoformat(),
            expiration=exp,
            expirations=[{"date": exp, "label": f"(0) {session_date.strftime('%b')} 3"}],
            open_spot=5800.0,
            high_spot=5820.0,
            high_idx=1,
            low_spot=5795.0,
            low_idx=0,
            close_spot=5815.0,
            frames=[
                TimelineFrame(
                    idx=0,
                    ts="2026-06-03T13:30:00+00:00",
                    time_et="09:30:00",
                    minutes_from_open=0.0,
                    spot=5800.0,
                    vix=15.2,
                ),
                TimelineFrame(
                    idx=1,
                    ts="2026-06-03T14:00:00+00:00",
                    time_et="10:00:00",
                    minutes_from_open=30.0,
                    spot=5820.0,
                    vix=14.8,
                ),
            ],
        )

    async def get_snapshot(
        self,
        session_date: dt.date,
        idx: int,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        self.last_calls.append(
            (
                "get_snapshot",
                {
                    "session_date": session_date,
                    "idx": idx,
                    "underlying": underlying,
                    "expiration": expiration,
                },
            )
        )
        if self.fail_snapshot is not None:
            raise self.fail_snapshot
        if idx >= 2:
            raise IndexError(f"Frame index {idx} out of range (0..1)")
        return ChainSnapshot(
            source=self.name,
            underlying=underlying,
            session_date=session_date,
            expiration=expiration or session_date,
            timestamp=dt.datetime(2026, 6, 3, 13, 30, tzinfo=dt.timezone.utc),
            spot=5800.0 + idx * 10.0,
            vix=15.0,
            open_spot=5800.0,
        )

    async def get_live_snapshot(
        self,
        underlying: str = "SPX",
        expiration: dt.date | None = None,
    ) -> ChainSnapshot:
        self.last_calls.append(
            ("get_live_snapshot", {"underlying": underlying, "expiration": expiration})
        )
        if self.fail_live is not None:
            raise self.fail_live
        today = dt.date(2026, 6, 3)
        return ChainSnapshot(
            source=self.name,
            underlying=underlying,
            session_date=today,
            expiration=expiration or today,
            timestamp=dt.datetime(2026, 6, 3, 15, 0, tzinfo=dt.timezone.utc),
            spot=5812.5,
            vix=14.5,
            open_spot=5800.0,
        )


class FakeRegistry:
    """Minimal in-memory AdapterRegistry for server tests."""

    def __init__(self, adapters: list[FakeAdapter], default_name: str | None = None) -> None:
        self._adapters = {adapter.name: adapter for adapter in adapters}
        self.default_name = (
            default_name if default_name is not None else (adapters[0].name if adapters else None)
        )
        self.closed = False

    def get(self, name: str | None = None) -> FakeAdapter:
        target = name if name is not None else self.default_name
        if target is None or target not in self._adapters:
            raise KeyError(target or "default")
        return self._adapters[target]

    def list_sources(self) -> list[dict[str, Any]]:
        return [
            {
                "name": adapter.name,
                "label": adapter.label,
                "supports_live": adapter.supports_live,
            }
            for adapter in self._adapters.values()
        ]

    def live_sources(self) -> list[str]:
        return [a.name for a in self._adapters.values() if a.supports_live]

    async def close_all(self) -> None:
        self.closed = True


def _fake_surface_fn(
    snapshot: ChainSnapshot,
    *,
    widths: tuple[int, ...] = DEFAULT_WIDTHS,
    strike_range: float = 150.0,
    include_bg_overlay: bool = True,
    bg_config: Any = None,
    risk_free_rate: float = 0.045,
) -> FlySurfacePayload:
    del risk_free_rate
    return FlySurfacePayload(
        source=snapshot.source,
        underlying=snapshot.underlying,
        session_date=snapshot.session_date.isoformat(),
        expiration=snapshot.expiration.isoformat(),
        dte=snapshot.dte or 0,
        expiration_label="(0) Jun 3",
        timestamp=snapshot.timestamp.isoformat(),
        time_et="09:30:00",
        spot=snapshot.spot,
        open_spot=snapshot.open_spot,
        spot_change=float("nan"),  # verify strict JSON sanitization -> null
        vix=float("inf"),  # verify strict JSON sanitization -> null
        xsp_approx=snapshot.spot / 10.0,
        atm_strike=round(snapshot.spot / 5.0) * 5.0,
        expected_move_1s=18.0,
        sigma_low=snapshot.spot - 18.0,
        sigma_high=snapshot.spot + 18.0,
        strikes=[5795.0, 5800.0, 5805.0],
        widths=list(widths),
        calls={},
        puts={},
        butterfly_guy_overlay={
            "enabled": include_bg_overlay,
            "strike_range": strike_range,
            "has_config": bg_config is not None,
        },
    )


async def test_health_and_sources_and_cleanup() -> None:
    registry = FakeRegistry(
        [
            FakeAdapter("parquet", label="Parquet Cache"),
            FakeAdapter("gateway", label="Live Gateway", supports_live=True),
        ]
    )
    app = server.create_app(registry, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/health")
        assert resp.status == 200
        assert await resp.json() == {
            "status": "ok",
            "default_source": "parquet",
            "sources": ["parquet", "gateway"],
            "live_sources": ["gateway"],
            "required_sources": [],
            "auto_live": False,
        }

        resp = await client.get("/api/sources")
        assert resp.status == 200
        data = await resp.json()
        assert data["default_source"] == "parquet"
        assert data["auto_live"] is False
        assert [s["name"] for s in data["sources"]] == ["parquet", "gateway"]

    app_auto = server.create_app(registry, surface_fn=_fake_surface_fn, auto_live=True)
    async with TestClient(TestServer(app_auto)) as client:
        assert (await (await client.get("/api/health")).json())["auto_live"] is True
        assert (await (await client.get("/api/sources")).json())["auto_live"] is True

    assert registry.closed is True


async def test_sessions_and_timeline() -> None:
    parquet = FakeAdapter("parquet")
    registry = FakeRegistry([parquet])
    app = server.create_app(registry, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/sessions?underlying=spx")
        assert resp.status == 200
        data = await resp.json()
        assert data["source"] == "parquet"
        assert data["underlying"] == "SPX"
        assert data["sessions"][0]["session_date"] == "2026-06-03"

        resp = await client.get("/api/sessions?source=missing")
        assert resp.status == 404
        assert "error" in await resp.json()

        resp = await client.get("/api/sessions?underlying=bad!sym")
        assert resp.status == 400
        assert "error" in await resp.json()

        resp = await client.get("/api/session/2026-06-03/timeline?expiration=2026-06-04")
        assert resp.status == 200
        tl = await resp.json()
        assert tl["session_date"] == "2026-06-03"
        assert tl["expiration"] == "2026-06-04"
        assert len(tl["frames"]) == 2

        resp = await client.get("/api/session/20260603/timeline")
        assert resp.status == 400
        assert "error" in await resp.json()

        resp = await client.get("/api/session/not-a-date/timeline")
        assert resp.status == 400
        assert "error" in await resp.json()


async def test_surface_sanitizes_non_finite_and_validates_query() -> None:
    adapter = FakeAdapter("parquet")
    registry = FakeRegistry([adapter])
    app = server.create_app(registry, bg_config=object(), surface_fn=_fake_surface_fn)  # type: ignore[arg-type]
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(
            "/api/surface?date=2026-06-03&idx=1&widths=20,10,20&strike_range=120"
            "&include_bg_overlay=0"
        )
        assert resp.status == 200
        raw_text = await resp.text()
        assert "NaN" not in raw_text
        assert "Infinity" not in raw_text
        payload = json.loads(
            raw_text,
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"Non-JSON constant: {c}")),
        )
        assert payload["spot"] == 5810.0
        assert payload["spot_change"] is None
        assert payload["vix"] is None
        assert payload["widths"] == [10, 20]
        assert "t_years" in payload
        assert "risk_free_rate" in payload
        assert payload["butterfly_guy_overlay"] == {
            "enabled": False,
            "strike_range": 120.0,
            "has_config": True,
        }

        bad_queries = [
            "/api/surface",
            "/api/surface?date=2026-13-01",
            "/api/surface?date=2026-06-03&idx=-1",
            "/api/surface?date=2026-06-03&idx=abc",
            "/api/surface?date=2026-06-03&idx=9",  # IndexError -> 400
            "/api/surface?date=2026-06-03&widths=",
            "/api/surface?date=2026-06-03&widths=0,10",
            "/api/surface?date=2026-06-03&widths=201",
            "/api/surface?date=2026-06-03&widths=" + ",".join(str(i) for i in range(1, 12)),
            "/api/surface?date=2026-06-03&strike_range=24",
            "/api/surface?date=2026-06-03&strike_range=201",
            "/api/surface?date=2026-06-03&strike_range=nan",
            "/api/surface?date=2026-06-03&include_bg_overlay=maybe",
        ]
        for query in bad_queries:
            bad = await client.get(query)
            assert bad.status == 400, f"Expected 400 for {query}, got {bad.status}"
            body = await bad.json()
            assert isinstance(body.get("error"), str) and body["error"]


async def test_live_surface_and_error_mapping() -> None:
    parquet_only = FakeRegistry([FakeAdapter("parquet", supports_live=False)])
    app_no_live = server.create_app(parquet_only, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app_no_live)) as client:
        resp = await client.get("/api/live/surface")
        assert resp.status == 503
        assert "error" in await resp.json()

        resp = await client.get("/api/live/surface?source=parquet")
        assert resp.status == 503
        assert "error" in await resp.json()

        resp = await client.get("/api/live/surface?source=unknown")
        assert resp.status == 404
        assert "error" in await resp.json()

    live_ok = FakeRegistry(
        [
            FakeAdapter("parquet", supports_live=False),
            FakeAdapter("gateway", supports_live=True),
        ]
    )
    app_live = server.create_app(live_ok, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app_live)) as client:
        resp = await client.get("/api/live/surface?widths=15,25")
        assert resp.status == 200
        body = await resp.json()
        assert body["source"] == "gateway"
        assert body["widths"] == [15, 25]

    live_fail = FakeRegistry(
        [
            FakeAdapter(
                "gateway",
                supports_live=True,
                fail_live=TimeoutError("secret upstream host 10.0.0.1 timed out"),
            )
        ]
    )
    app_fail = server.create_app(live_fail, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app_fail)) as client:
        resp = await client.get("/api/live/surface")
        assert resp.status == 503
        body = await resp.json()
        assert body["error"] == "Live market data is temporarily unavailable"
        assert isinstance(body.get("request_id"), str) and len(body["request_id"]) == 8
        assert "10.0.0.1" not in json.dumps(body)

    live_not_impl = FakeRegistry(
        [FakeAdapter("gateway", supports_live=True, fail_live=NotImplementedError("disabled"))]
    )
    app_not_impl = server.create_app(live_not_impl, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app_not_impl)) as client:
        resp = await client.get("/api/live/surface")
        assert resp.status == 503
        body = await resp.json()
        assert body["error"] == "Live market data is temporarily unavailable"
        assert isinstance(body.get("request_id"), str) and len(body["request_id"]) == 8
        assert "disabled" not in json.dumps(body)

    from butterfly_guy.heatmap.adapters import AdapterUnavailableError

    adapter_down = FakeRegistry(
        [FakeAdapter("parquet", fail_sessions=AdapterUnavailableError("db-pw-leak"))]
    )
    app_down = server.create_app(adapter_down, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app_down)) as client:
        resp = await client.get("/api/sessions")
        assert resp.status == 503
        body = await resp.json()
        assert body["error"] == "Live market data is temporarily unavailable"
        assert isinstance(body.get("request_id"), str) and len(body["request_id"]) == 8
        assert "db-pw-leak" not in json.dumps(body)

    crash_registry = FakeRegistry([FakeAdapter("parquet", fail_sessions=RuntimeError("secret!"))])
    app_crash = server.create_app(crash_registry, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app_crash)) as client:
        resp = await client.get("/api/sessions")
        assert resp.status == 500
        body = await resp.json()
        assert body["error"] == "Internal server error"
        assert isinstance(body.get("request_id"), str) and len(body["request_id"]) == 8
        assert "secret!" not in json.dumps(body)


async def test_monkeypatch_compute_fly_surface_and_unknown_api_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def stub_surface(snapshot: ChainSnapshot, **kwargs: Any) -> FlySurfacePayload:
        nonlocal called
        called = True
        return _fake_surface_fn(snapshot, **kwargs)

    monkeypatch.setattr(server, "compute_fly_surface", stub_surface)
    registry = FakeRegistry([FakeAdapter("parquet")])
    app = server.create_app(registry)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/surface?date=2026-06-03")
        assert resp.status == 200
        assert called is True

        missing = await client.get("/api/does-not-exist")
        assert missing.status == 404
        assert "error" in await missing.json()


async def test_static_serving_and_path_traversal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html><body>heatmap</body></html>", encoding="utf-8")
    (static_dir / "styles.css").write_text("body { color: #fff; }", encoding="utf-8")
    (tmp_path / "models.py").write_text("SECRET = 1\n", encoding="utf-8")
    monkeypatch.setattr(server, "STATIC_DIR", static_dir)

    registry = FakeRegistry([FakeAdapter("parquet")])
    app = server.create_app(registry, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app)) as client:
        root = await client.get("/")
        assert root.status == 200
        assert root.headers["Cache-Control"] == "no-cache"
        assert "text/html" in root.headers["Content-Type"]
        assert "heatmap" in await root.text()

        css = await client.get("/static/styles.css")
        assert css.status == 200
        assert css.headers["Cache-Control"] == "no-cache"
        assert "text/css" in css.headers["Content-Type"]
        assert "color: #fff" in await css.text()

        missing = await client.get("/static/missing.js")
        assert missing.status == 404

        norm_trav = await client.get("/static/../models.py")
        assert norm_trav.status in {403, 404}
        assert "SECRET" not in await norm_trav.text()

        # Pass an un-normalized encoded URL so it reaches handle_static directly.
        enc_trav = await client.get(URL("/static/..%2Fmodels.py", encoded=True))
        assert enc_trav.status == 403
        assert "SECRET" not in await enc_trav.text()

        escape_link = static_dir / "escape.py"
        escape_link.symlink_to(tmp_path / "models.py")
        sym_trav = await client.get("/static/escape.py")
        assert sym_trav.status == 403
        assert "SECRET" not in await sym_trav.text()


def test_cli_parser_and_script_import() -> None:
    args = build_parser().parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 8088
    assert args.config == "configs/config.yaml"
    assert args.poll_interval == 5.0
    assert args.use_db is False
    assert args.live is False
    assert args.no_subminute is False

    parsed = build_parser().parse_args(
        [
            "--host",
            "0.0.0.0",
            "--port",
            "9090",
            "--gateway-url",
            "https://gw.local",
            "--use-db",
            "--live",
            "--no-subminute",
        ]
    )
    assert parsed.host == "0.0.0.0"
    assert parsed.port == 9090
    assert parsed.gateway_url == "https://gw.local"
    assert parsed.use_db is True
    assert parsed.live is True
    assert parsed.no_subminute is True

    from butterfly_guy.scripts import run_heatmap

    assert callable(run_heatmap.main)


async def test_ready_endpoint() -> None:
    empty_app = server.create_app(FakeRegistry([]), surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(empty_app)) as client:
        resp = await client.get("/api/ready")
        assert resp.status == 503
        body = await resp.json()
        assert body["ready"] is False
        assert "no_sources_registered" in body["unhealthy"]

    ok_registry = FakeRegistry([FakeAdapter("timescaledb", ping_result=True)])
    ok_app = server.create_app(
        ok_registry,
        surface_fn=_fake_surface_fn,
        required_sources=("timescaledb",),
    )
    async with TestClient(TestServer(ok_app)) as client:
        resp = await client.get("/api/ready")
        assert resp.status == 200
        assert await resp.json() == {
            "ready": True,
            "sources": ["timescaledb"],
            "required_sources": ["timescaledb"],
        }
        health = await (await client.get("/api/health")).json()
        assert health["required_sources"] == ["timescaledb"]

    missing_app = server.create_app(
        FakeRegistry([FakeAdapter("parquet")]),
        surface_fn=_fake_surface_fn,
        required_sources=("timescaledb",),
    )
    async with TestClient(TestServer(missing_app)) as client:
        resp = await client.get("/api/ready")
        assert resp.status == 503
        body = await resp.json()
        assert body == {
            "ready": False,
            "unhealthy": ["timescaledb"],
            "sources": ["parquet"],
        }

    bad_ping_app = server.create_app(
        FakeRegistry([FakeAdapter("timescaledb", ping_result=False)]),
        surface_fn=_fake_surface_fn,
        required_sources=("timescaledb",),
    )
    async with TestClient(TestServer(bad_ping_app)) as client:
        resp = await client.get("/api/ready")
        assert resp.status == 503
        assert (await resp.json())["unhealthy"] == ["timescaledb"]

    err_ping_app = server.create_app(
        FakeRegistry([FakeAdapter("timescaledb", ping_result=RuntimeError("conn refused"))]),
        surface_fn=_fake_surface_fn,
        required_sources=("timescaledb",),
    )
    async with TestClient(TestServer(err_ping_app)) as client:
        resp = await client.get("/api/ready")
        assert resp.status == 503
        assert (await resp.json())["unhealthy"] == ["timescaledb"]


async def test_surface_and_live_surface_caching() -> None:
    calls = 0

    def counting_surface(snapshot: ChainSnapshot, **kwargs: Any) -> FlySurfacePayload:
        nonlocal calls
        calls += 1
        return _fake_surface_fn(snapshot, **kwargs)

    parquet = FakeAdapter("parquet")
    gateway = FakeAdapter("gateway", supports_live=True)
    app = server.create_app(
        FakeRegistry([parquet, gateway]),
        surface_fn=counting_surface,
        live_cache_ttl=60.0,
    )
    async with TestClient(TestServer(app)) as client:
        r1 = await client.get("/api/surface?date=2026-06-03&idx=0&widths=20,10,20&strike_range=100")
        r2 = await client.get("/api/surface?date=2026-06-03&idx=0&widths=10,20&strike_range=100")
        assert r1.status == 200 and r2.status == 200
        assert await r1.read() == await r2.read()
        assert calls == 1
        assert len(parquet.last_calls) == 1

        l1 = await client.get("/api/live/surface?widths=15,25&strike_range=100")
        l2 = await client.get("/api/live/surface?widths=25,15,25&strike_range=100")
        assert l1.status == 200 and l2.status == 200
        assert await l1.read() == await l2.read()
        assert calls == 2
        assert len(gateway.last_calls) == 1


async def test_unsupported_underlying_rejected() -> None:
    registry = FakeRegistry(
        [
            FakeAdapter("parquet"),
            FakeAdapter("gateway", supports_live=True),
        ]
    )
    app = server.create_app(registry, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app)) as client:
        for url in (
            "/api/sessions?underlying=NDX",
            "/api/session/2026-06-03/timeline?underlying=NDX",
            "/api/surface?date=2026-06-03&underlying=NDX",
            "/api/live/surface?underlying=NDX",
        ):
            resp = await client.get(url)
            assert resp.status == 400, f"Expected 400 for {url}, got {resp.status}"
            assert await resp.json() == {"error": "Unsupported underlying"}

    app_multi = server.create_app(
        registry,
        surface_fn=_fake_surface_fn,
        allowed_underlyings=("SPX", "NDX"),
    )
    async with TestClient(TestServer(app_multi)) as client:
        ok = await client.get("/api/sessions?underlying=ndx")
        assert ok.status == 200
        assert (await ok.json())["underlying"] == "NDX"


async def test_real_adapter_registry_live_sources_compat() -> None:
    from butterfly_guy.heatmap.adapters import AdapterRegistry

    class RealContractFakeAdapter(FakeAdapter):
        def metadata(self) -> dict[str, Any]:
            return {
                "name": self.name,
                "label": self.label,
                "supports_live": self.supports_live,
            }

        async def close(self) -> None:
            return None

    registry = AdapterRegistry()
    registry.register(RealContractFakeAdapter("parquet", supports_live=False))
    registry.register(RealContractFakeAdapter("gateway", supports_live=True))

    app = server.create_app(registry, surface_fn=_fake_surface_fn)
    async with TestClient(TestServer(app)) as client:
        health = await client.get("/api/health")
        assert health.status == 200
        assert (await health.json())["live_sources"] == ["gateway"]

        live = await client.get("/api/live/surface")
        assert live.status == 200
        assert (await live.json())["source"] == "gateway"


def test_frontend_uses_subpath_safe_relative_urls() -> None:
    static_dir = Path(server.__file__).with_name("static")
    for name in ("index.html", "app.js"):
        text = (static_dir / name).read_text(encoding="utf-8")
        assert '"/static/' not in text, f"{name} contains root-absolute /static/ URL"
        assert '`/static/' not in text, f"{name} contains root-absolute /static/ URL"
        assert '"/api/' not in text, f"{name} contains root-absolute /api/ URL"
        assert '`/api/' not in text, f"{name} contains root-absolute /api/ URL"
