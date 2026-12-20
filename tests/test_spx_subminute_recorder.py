"""Tests for the standalone 5s unconditional SPX quote recorder and fill_aware loader."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from butterfly_guy.core.config import load_config
from butterfly_guy.data.spx_subminute_recorder import (
    CircuitBreaker,
    DirectQuoteTransport,
    GatewayQuoteTransport,
    RecorderConfig,
    RecorderRateLimitError,
    SpxSubminuteRecorder,
    discover_symbols_from_chain_journal,
    finalize_session,
    format_spxw_occ_symbol,
    journal_path,
    lock_post_entry_band,
    parse_spxw_occ_symbol,
    select_unconditional_band_symbols,
)
from butterfly_guy.research.fill_aware import cli as fill_aware_cli
from butterfly_guy.research.fill_aware.engine import run_independent_simulation
from butterfly_guy.research.fill_aware.evidence import load_subminute_session
from butterfly_guy.research.fill_aware.models import ScenarioConfig

UTC = dt.timezone.utc
SESSION = dt.date(2026, 12, 21)  # Monday
PREV_DAY = dt.date(2026, 12, 18)  # Friday


def test_parse_and_format_spxw_occ_symbol() -> None:
    sym = format_spxw_occ_symbol(SESSION, "CALL", 7070.0)
    assert sym == "SPXW  261221C07070000"
    assert len(sym) == 21
    assert parse_spxw_occ_symbol(sym) == (SESSION, "CALL", 7070.0)
    # Reject AM-settled root and unpadded strings.
    assert parse_spxw_occ_symbol("SPX   261221C07070000") is None
    assert parse_spxw_occ_symbol("SPXW 261221C07070000") is None
    assert parse_spxw_occ_symbol("SPXW  999999C07070000") is None


def test_select_band_gap_both_cap_and_lock() -> None:
    available = [
        format_spxw_occ_symbol(SESSION, opt_type, float(strike))
        for opt_type in ("CALL", "PUT")
        for strike in range(6500, 7600, 5)
    ]
    # Add an AM-settled contract and a wrong expiration to prove filtering.
    available.extend(
        [
            "SPX   261221C07000000",
            format_spxw_occ_symbol(dt.date(2026, 12, 22), "CALL", 7000.0),
        ]
    )

    call_band, eff_sides, eff_dir = select_unconditional_band_symbols(
        available,
        expiration=SESSION,
        spot=7000.0,
        direction="CALL",
        sides="gap",
        max_option_symbols=98,
    )
    assert (eff_sides, eff_dir) == ("gap", "CALL")
    assert len(call_band) == 98
    assert all(parse_spxw_occ_symbol(s)[1] == "CALL" for s in call_band)  # type: ignore[index]
    strikes = [parse_spxw_occ_symbol(s)[2] for s in call_band]  # type: ignore[index]
    assert min(strikes) <= 6935.0 and max(strikes) >= 7165.0

    put_band, eff_sides_p, eff_dir_p = select_unconditional_band_symbols(
        available,
        expiration=SESSION,
        spot=7000.0,
        direction="PUT",
        sides="gap",
        max_option_symbols=98,
    )
    assert (eff_sides_p, eff_dir_p) == ("gap", "PUT")
    assert len(put_band) == 98
    assert all(parse_spxw_occ_symbol(s)[1] == "PUT" for s in put_band)  # type: ignore[index]

    # Graceful fallback to "both" when direction is unknown.
    fallback_band, fb_sides, fb_dir = select_unconditional_band_symbols(
        available,
        expiration=SESSION,
        spot=7000.0,
        direction=None,
        sides="gap",
        max_option_symbols=98,
    )
    assert (fb_sides, fb_dir) == ("both", None)
    assert len(fallback_band) == 98
    assert sum(1 for s in fallback_band if parse_spxw_occ_symbol(s)[1] == "CALL") == 49  # type: ignore[index]
    assert sum(1 for s in fallback_band if parse_spxw_occ_symbol(s)[1] == "PUT") == 49  # type: ignore[index]

    locked = lock_post_entry_band(
        available,
        expiration=SESSION,
        entry_spot_min=7000.0,
        entry_spot_max=7020.0,
        direction="CALL",
        sides="gap",
        max_option_symbols=98,
        spot_range=100,
        max_wing_width=65,
    )
    locked_strikes = [parse_spxw_occ_symbol(s)[2] for s in locked]  # type: ignore[index]
    assert all(6835.0 <= k <= 7185.0 for k in locked_strikes)


def test_discover_symbols_from_chain_journal(tmp_path: Path) -> None:
    chain_dir = tmp_path / "chains"
    spx_dir = chain_dir / "SPX"
    spx_dir.mkdir(parents=True)
    call_sym = format_spxw_occ_symbol(SESSION, "CALL", 7050.0)
    put_sym = format_spxw_occ_symbol(SESSION, "PUT", 6950.0)
    journal = spx_dir / f"{SESSION.isoformat()}.jsonl"
    lines = [
        json.dumps(
            {
                "ts": "2026-12-21T15:00:00+00:00",
                "spot": 7001.5,
                "quotes": [
                    {"symbol": call_sym, "strike": 7050.0, "type": "CALL"},
                    {"symbol": put_sym, "strike": 6950.0, "type": "PUT"},
                    {"symbol": "SPX   261221C07000000", "strike": 7000.0, "type": "CALL"},
                ],
            }
        ),
        '{"truncated": true',
    ]
    journal.write_text("\n".join(lines) + "\n", encoding="utf-8")

    symbols, spot = discover_symbols_from_chain_journal(SESSION, chain_dir, "SPX")
    assert symbols == sorted([call_sym, put_sym])
    assert spot == 7001.5


@pytest.mark.asyncio
async def test_gateway_transport_chunks_and_maps_rate_limit() -> None:
    from schwab_gateway_sdk.client import GatewayRateLimitError

    ev_ts = dt.datetime(2026, 12, 21, 15, 0, 2, tzinfo=UTC)
    c_sym = format_spxw_occ_symbol(SESSION, "CALL", 7050.0)
    m_sym = format_spxw_occ_symbol(SESSION, "CALL", 7055.0)
    fake_client = AsyncMock()
    fake_client.get_available_quotes.return_value = SimpleNamespace(
        quotes=(
            SimpleNamespace(
                symbol="$SPX",
                last=7010.25,
                mark=7010.0,
                close=7000.0,
                event_timestamp=ev_ts,
                age_seconds=0.4,
            ),
            SimpleNamespace(
                symbol="$VIX",
                last=18.2,
                mark=18.2,
                close=18.0,
                event_timestamp=ev_ts,
                age_seconds=0.4,
            ),
            SimpleNamespace(
                symbol=c_sym,
                bid=3.0,
                ask=3.2,
                mark=3.1,
                bid_size=5,
                ask_size=7,
                volume=120,
                event_timestamp=ev_ts,
                age_seconds=0.5,
                stale=False,
            ),
        ),
        missing_symbols=(m_sym,),
    )
    transport = GatewayQuoteTransport("http://localhost:8011", "k", client=fake_client)
    res = await transport.fetch_quotes([c_sym, m_sym])
    assert res.spot == 7010.25
    assert res.vix == 18.2
    assert res.missing_symbols == (m_sym,)
    assert len(res.quotes) == 1
    assert res.quotes[0].symbol == c_sym
    assert res.quotes[0].event_ts == ev_ts

    # Chunking respects max 100 symbols per request.
    many_syms = [format_spxw_occ_symbol(SESSION, "CALL", 6500.0 + i * 5) for i in range(110)]
    fake_client.get_available_quotes.reset_mock()
    fake_client.get_available_quotes.return_value = SimpleNamespace(quotes=(), missing_symbols=())
    await transport.fetch_quotes(many_syms)
    assert fake_client.get_available_quotes.await_count == 2
    assert len(fake_client.get_available_quotes.await_args_list[0].args[0]) == 100
    assert len(fake_client.get_available_quotes.await_args_list[1].args[0]) == 12

    fake_client.get_available_quotes.side_effect = GatewayRateLimitError("cooldown")
    with pytest.raises(RecorderRateLimitError):
        await transport.fetch_quotes([c_sym])


@pytest.mark.asyncio
async def test_direct_transport_parses_quotes_and_raises_on_429() -> None:
    c_sym = format_spxw_occ_symbol(SESSION, "CALL", 7050.0)
    qts_ms = int(dt.datetime(2026, 12, 21, 15, 0, 2, tzinfo=UTC).timestamp() * 1000)
    ok_resp = SimpleNamespace(
        status_code=200,
        raise_for_status=lambda: None,
        json=lambda: {
            "$SPX": {"quote": {"lastPrice": 7012.0, "quoteTime": qts_ms}},
            "$VIX": {"quote": {"lastPrice": 18.5, "quoteTime": qts_ms}},
            c_sym: {
                "quote": {
                    "bidPrice": 2.1,
                    "askPrice": 2.3,
                    "mark": 2.2,
                    "bidSize": 8,
                    "askSize": 9,
                    "totalVolume": 50,
                    "quoteTime": qts_ms,
                }
            },
        },
    )
    wrapper = SimpleNamespace(
        client=SimpleNamespace(
            Quote=SimpleNamespace(Fields=SimpleNamespace(QUOTE="quote")),
            get_quotes=AsyncMock(return_value=ok_resp),
        ),
        close=AsyncMock(),
    )
    transport = DirectQuoteTransport(wrapper)
    res = await transport.fetch_quotes([c_sym])
    assert res.spot == 7012.0 and res.vix == 18.5
    assert len(res.quotes) == 1
    assert res.quotes[0].bid == 2.1 and res.quotes[0].ask == 2.3
    assert res.quotes[0].event_ts == dt.datetime.fromtimestamp(qts_ms / 1000.0, tz=UTC)

    wrapper.client.get_quotes.return_value = SimpleNamespace(status_code=429)
    with pytest.raises(RecorderRateLimitError):
        await transport.fetch_quotes([c_sym])


def test_circuit_breaker_backoff_and_recovery() -> None:
    cb = CircuitBreaker(
        normal_interval_s=5.0,
        degraded_interval_s=15.0,
        failure_threshold=3,
        cooldown_s=300.0,
        recovery_clean_polls=2,
    )
    assert cb.current_interval(0.0) == 5.0
    cb.record_failure(1.0)
    cb.record_failure(2.0)
    assert not cb.degraded
    cb.record_failure(3.0)
    assert cb.degraded and cb.degraded_transitions == 1
    assert cb.current_interval(4.0) == 15.0

    # Clean polls before cooldown expires do not restore yet.
    cb.record_success(100.0)
    cb.record_success(115.0)
    assert cb.degraded

    # After cooldown expires, clean streak restores normal interval.
    cb.record_success(305.0)
    assert not cb.degraded
    assert cb.current_interval(305.0) == 5.0

    # Rate limit triggers degraded mode immediately.
    cb.record_failure(400.0, is_rate_limit=True)
    assert cb.degraded and cb.degraded_transitions == 2


def test_finalize_and_end_to_end_mode2_mid_walk_touch_only(tmp_path: Path) -> None:
    """Synthetic 5s session proves mid_walk entry, sub-min peak arming, and exit fill."""
    out_dir = tmp_path / "spx-subminute"
    out_dir.mkdir()
    plain = journal_path(SESSION, out_dir)

    s_low = format_spxw_occ_symbol(SESSION, "CALL", 7030.0)
    s_ctr = format_spxw_occ_symbol(SESSION, "CALL", 7070.0)
    s_hi = format_spxw_occ_symbol(SESSION, "CALL", 7110.0)

    def _tick(
        offset_s: int,
        low: tuple[float, float],
        ctr: tuple[float, float],
        hi: tuple[float, float],
    ) -> dict:
        ts = dt.datetime(2026, 12, 21, 15, 0, 2, tzinfo=UTC) + dt.timedelta(seconds=offset_s)
        ev = ts - dt.timedelta(milliseconds=400)
        quotes = []
        for sym, strike, (bid, ask) in (
            (s_low, 7030.0, low),
            (s_ctr, 7070.0, ctr),
            (s_hi, 7110.0, hi),
        ):
            quotes.append(
                {
                    "symbol": sym,
                    "strike": strike,
                    "option_type": "CALL",
                    "bid": bid,
                    "ask": ask,
                    "mark": round(0.5 * (bid + ask), 4),
                    "bid_size": 10,
                    "ask_size": 10,
                    "volume": 100,
                    "event_ts": ev.isoformat(),
                    "age_s": 0.4,
                    "stale": False,
                }
            )
        return {
            "schema_version": "spx_subminute_v1",
            "session_key": SESSION.isoformat(),
            "phase": "entry",
            "scheduled_ts": ts.isoformat(),
            "request_started_ts": (ts + dt.timedelta(milliseconds=50)).isoformat(),
            "receipt_ts": ts.isoformat(),
            "transport": "gateway",
            "band_sides": "gap",
            "band_direction": "CALL",
            "spot": 7010.0,
            "spot_event_ts": ev.isoformat(),
            "spot_age_s": 0.4,
            "vix": 18.0,
            "vix_event_ts": ev.isoformat(),
            "vix_age_s": 0.4,
            "missing_symbols": [],
            "quotes": quotes,
        }

    ticks = [
        # t=0s: step 0 submit -> mark 3.60, bid 3.30, ask 3.90 (limit 3.60 does not touch ask)
        _tick(0, (10.00, 10.20), (3.85, 3.95), (1.20, 1.40)),
        # t=5s: interior 5s touch -> ask drops to 3.60 -> ENTRY fills at 3.60!
        _tick(5, (9.70, 9.80), (3.80, 3.90), (1.30, 1.40)),
        # t=10s: brief sub-minute peak -> mark 4.50 arms ProfitStateMachine
        _tick(10, (11.00, 11.20), (3.90, 4.00), (1.20, 1.40)),
        # t=15s: drawdown to mark 1.50 (66.7% >= 60%) -> EXIT signal; limit 1.50 (> bid 1.20)
        _tick(15, (8.00, 8.20), (3.90, 4.00), (1.20, 1.40)),
        # t=20s: interior 5s touch -> bid rises to 1.50 -> EXIT fills at 1.50!
        _tick(20, (8.40, 8.50), (3.90, 4.00), (1.10, 1.20)),
    ]
    plain.write_text("\n".join(json.dumps(t) for t in ticks) + "\n", encoding="utf-8")

    manifest_file = finalize_session(
        SESSION,
        out_dir,
        metadata={
            "daily_open": 7010.0,
            "prev_close_bars": [[PREV_DAY.isoformat(), 7000.0]],
            "official_close": 7005.0,
            "band_sides": "gap",
            "band_direction": "CALL",
        },
        remove_plain=True,
    )
    assert manifest_file.exists()
    assert not plain.exists()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["tick_count"] == 5
    assert manifest["unique_symbols"] == 3
    assert manifest["compressed_sha256"]

    cfg = load_config("configs/config.yaml")
    sim_input = load_subminute_session(out_dir, SESSION, cfg)
    assert len(sim_input.chain_snapshots) == 5
    assert sim_input.daily_open == 7010.0
    assert sim_input.official_close == 7005.0

    scenario = ScenarioConfig(
        scenario_id="submin_touch_mid_walk",
        availability_policy="wait_for_complete",
        entry_policy_mode="mid_walk",
        fill_policy="touch_only",
        enforce_live_debit_cap=True,
    )
    result = run_independent_simulation(sim_input, cfg, scenario)
    assert result.traded is True
    assert result.outcome_status == "closed"
    assert result.exit_reason == "drawdown_morning"
    assert result.entry_price == pytest.approx(3.60)
    assert result.exit_price == pytest.approx(1.50)
    exit_steps = (
        result.position_result.exit_lifecycle.steps
        if result.position_result.exit_lifecycle
        else ()
    )
    all_steps = [*result.entry_lifecycle.steps, *exit_steps]
    assert all(step.coverage_status != "inadequate_coverage" for step in all_steps)

    # Also verify CLI simulate --subminute-dir runs end-to-end.
    cli_out = tmp_path / "cli_out"
    rc = fill_aware_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(out_dir),
            "--date",
            SESSION.isoformat(),
            "--entry-policy",
            "mid_walk",
            "--fill-policy",
            "touch_only",
            "--out",
            str(cli_out),
            "--run-id",
            "smoke",
        ]
    )
    assert rc == 0
    cli_result = json.loads((cli_out / "smoke" / "result.json").read_text(encoding="utf-8"))
    assert cli_result["outcome_status"] == "closed"
    assert cli_result["exit_reason"] == "drawdown_morning"
    smoke_meta = json.loads((cli_out / "smoke" / "run_metadata.json").read_text("utf-8"))
    assert smoke_meta["session_profile"]["exit_pricing"] == "bid_ladder"

    # Profile overrides reach the session profile recorded with the run.
    overrides = tmp_path / "profile.json"
    overrides.write_text(
        json.dumps({"entry_pricing": "mid_walk", "exit_pricing": "mid_walk"}),
        encoding="utf-8",
    )
    rc = fill_aware_cli.main(
        [
            "simulate",
            "--subminute-dir",
            str(out_dir),
            "--date",
            SESSION.isoformat(),
            "--profile-overrides",
            str(overrides),
            "--fill-policy",
            "touch_only",
            "--out",
            str(cli_out),
            "--run-id",
            "overrides",
        ]
    )
    assert rc == 0
    meta = json.loads((cli_out / "overrides" / "run_metadata.json").read_text("utf-8"))
    assert meta["session_profile"]["entry_pricing"] == "mid_walk"
    assert meta["session_profile"]["exit_pricing"] == "mid_walk"

    with pytest.raises(SystemExit, match="only with --subminute-dir"):
        fill_aware_cli.main(
            ["simulate", "--session-json", "x.json", "--profile-overrides", str(overrides)]
        )


@pytest.mark.asyncio
async def test_recorder_records_and_finalizes_short_session(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    chain_dir = tmp_path / "chains"
    now_ref = dt.datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)
    clock = [now_ref]
    mono = [100.0]

    async def fake_sleep(seconds: float) -> None:
        clock[0] = clock[0] + dt.timedelta(seconds=seconds)
        mono[0] += seconds

    c_sym = format_spxw_occ_symbol(SESSION, "CALL", 7050.0)
    transport = SimpleNamespace(
        transport_name="gateway",
        get_daily_bars=AsyncMock(
            return_value=[
                {
                    "datetime": int(
                        dt.datetime(2026, 12, 18, 21, 0, tzinfo=UTC).timestamp() * 1000
                    ),
                    "close": 7000.0,
                }
            ]
        ),
        get_intraday_bars=AsyncMock(
            return_value=[
                {
                    "datetime": int(
                        dt.datetime(2026, 12, 21, 14, 30, tzinfo=UTC).timestamp() * 1000
                    ),
                    "open": 7010.0,
                }
            ]
        ),
        fetch_quotes=AsyncMock(
            side_effect=lambda syms, include_indices=True: SimpleNamespace(
                request_started_ts=clock[0],
                receipt_ts=clock[0],
                transport="gateway",
                spot=7010.0,
                spot_event_ts=clock[0],
                spot_age_s=0.1,
                vix=18.0,
                vix_event_ts=clock[0],
                vix_age_s=0.1,
                missing_symbols=(),
                quotes=(
                    SimpleNamespace(
                        symbol=c_sym,
                        to_dict=lambda: {
                            "symbol": c_sym,
                            "strike": 7050.0,
                            "option_type": "CALL",
                            "bid": 2.0,
                            "ask": 2.2,
                            "mark": 2.1,
                            "bid_size": 5,
                            "ask_size": 5,
                            "volume": 10,
                            "event_ts": clock[0].isoformat(),
                            "age_s": 0.1,
                            "stale": False,
                        },
                    ),
                ),
            )
        ),
        close=AsyncMock(),
    )
    cfg = RecorderConfig(out_dir=out_dir, chain_cache_dir=chain_dir)
    recorder = SpxSubminuteRecorder(
        cfg,
        transport,  # type: ignore[arg-type]
        _now=lambda: clock[0],
        _monotonic=lambda: mono[0],
        _sleep=fake_sleep,
    )
    manifest_file = await recorder.record_session(SESSION, max_polls=2)
    assert manifest_file is not None and manifest_file.exists()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["tick_count"] == 2
    assert manifest["band_sides"] == "gap"
    assert manifest["band_direction"] == "CALL"


def test_recorder_compose_file_is_isolated() -> None:
    compose_path = Path("infra/docker-compose.spx-recorder.yml")
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert data["name"] == "butterfly-spx-recorder"
    svc = data["services"]["spx_subminute_recorder"]
    assert svc["container_name"] == "butterfly_spx_subminute_recorder"
    assert svc["read_only"] is True
    assert "env_file" not in svc
    assert "../data/chains:/app/data/chains:ro" in svc["volumes"]
    assert "../data/spx-subminute:/app/data/spx-subminute" in svc["volumes"]
    assert "SCHWAB_RECORDER_GATEWAY_API_KEY" in svc["environment"]
    assert not any(v.startswith("DATABASE__") for v in svc["environment"])
    assert not any("token" in v.lower() for v in svc["volumes"])
