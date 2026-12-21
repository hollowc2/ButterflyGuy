"""The phone-sized Today dashboard reads only metrics and tables that really exist."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = json.loads((ROOT / "infra/grafana/dashboards/butterfly_today.json").read_text())
KNOWN_DATASOURCES = {"prometheus", "timescaledb", "timescaledb-spx-live", "-- Mixed --"}


def _targets():
    for panel in DASHBOARD["panels"]:
        for target in panel.get("targets", []):
            yield panel, target


def test_identity_and_phone_layout():
    assert DASHBOARD["uid"] == "butterfly-today"
    assert DASHBOARD["title"] == "Butterfly Today"
    for panel in DASHBOARD["panels"]:
        assert panel["gridPos"]["w"] in (12, 24), panel["title"]
    ids = [panel["id"] for panel in DASHBOARD["panels"]]
    assert len(ids) == len(set(ids))


def test_datasources_are_provisioned_ones():
    for panel, target in _targets():
        assert panel["datasource"]["uid"] in KNOWN_DATASOURCES, panel["title"]
        assert target["datasource"]["uid"] in KNOWN_DATASOURCES, panel["title"]


def test_sql_uses_the_pacific_session_date_not_utc_current_date():
    sql = [target["rawSql"] for _, target in _targets() if "rawSql" in target]
    assert sql
    for query in sql:
        assert "CURRENT_DATE" not in query  # UTC: blanks panels after 17:00 PT
        assert "(NOW() AT TIME ZONE 'America/Los_Angeles')::date" in query


def test_session_metrics_are_ones_the_scripts_write():
    written = (
        (ROOT / "deploy/spx-live/common.sh").read_text()
        + (ROOT / "tools/spx_live_checkin.py").read_text()
    )
    exprs = " ".join(target["expr"] for _, target in _targets() if "expr" in target)
    used = set(re.findall(r"butterfly_spx_live_[a-z_]+", exprs))
    assert used >= {
        "butterfly_spx_live_checkin_session_state",
        "butterfly_spx_live_marker",
        "butterfly_spx_live_health_last_run_timestamp_seconds",
        "butterfly_spx_live_session_window_start_seconds",
    }
    for metric in used:
        assert metric in written, metric


def test_session_watch_is_live_only():
    panel = next(panel for panel in DASHBOARD["panels"] if panel["title"] == "Session watch")
    targets = {target["legendFormat"]: target for target in panel["targets"]}
    assert set(targets) == {"live session", "live bot", "health check age"}
    assert all('job="butterfly_spx"' not in target["expr"] for target in targets.values())

    state = targets["live session"]
    assert "butterfly_spx_live_session_timers_armed" in state["expr"]
    override = next(
        override for override in panel["fieldConfig"]["overrides"]
        if override["matcher"]["options"] == state["refId"]
    )
    mappings = override["properties"][0]["value"][0]["options"]
    assert mappings["1"]["text"] == "ARMED · waiting"
    assert mappings["4"]["text"] == "STOPPED"
    assert mappings["7"]["text"] == "ACTIVATION OVERDUE"
    for legend in ("live bot", "health check age"):
        assert 'marker="activated"' in targets[legend]["expr"]
        assert 'marker="stopped"' in targets[legend]["expr"]
