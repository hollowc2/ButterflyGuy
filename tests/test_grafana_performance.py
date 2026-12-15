"""Regression checks for the provisioned performance queries.

Set GRAFANA_TEST_PSQL to a psql executable and use the standard PG connection
variables to run the SQL test. Its synthetic rows live in CTEs in a read-only
transaction, so the test needs neither migrations nor writable tables.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

DASHBOARDS = Path(__file__).resolve().parents[1] / "infra/grafana/dashboards"
LIVE_UID = "timescaledb-spx-live"
LIVE_DB_GUARD = "current_database() = 'butterfly_guy_spx_live'"


def dashboard(name):
    return json.loads((DASHBOARDS / f"{name}.json").read_text())


def live_targets():
    return {
        panel["id"]: target["rawSql"]
        for panel in dashboard("performance")["panels"]
        for target in panel.get("targets", [])
        if target["refId"] == f"{LIVE_UID}_A"
    }


def test_live_panels_share_cohort_and_ignore_paper_filters():
    performance = dashboard("performance")
    mode = performance["templating"]["list"][0]
    assert mode["current"]["value"] == "timescaledb"
    assert {option["value"] for option in mode["options"]} == {"timescaledb", LIVE_UID}

    targets = live_targets()
    for sql in targets.values():
        assert sql.startswith(targets[15].split('\nSELECT id AS "Trade"', 1)[0])
        assert LIVE_DB_GUARD in sql
        assert "fill_model:" not in sql
        assert "equity_symbols" not in sql

    history = next(p for p in performance["panels"] if p["id"] == 15)
    assert "var-strategy_datasource=${strategy_datasource:raw}" in json.dumps(history)
    assert "var-trade_id=${__value.raw}" in json.dumps(history)


@pytest.mark.skipif(not os.environ.get("GRAFANA_TEST_PSQL"), reason="GRAFANA_TEST_PSQL is unset")
def test_live_sql_cohort_and_accounting():
    sql = """
    WITH butterfly_trades AS (
      SELECT id, underlying, '2026-12-09'::date AS trade_date, status,
        '2026-12-09 19:00Z'::timestamptz AS exit_time, reason AS exit_reason, 1 AS quantity,
        3.70 AS entry_price, exit_price, ledger AS pnl,
        jsonb_build_object(
          'exit_notification_role', role, 'paper_fill_model', paper_model,
          'broker_cash_pnl', cash, 'manual_close_order_id', manual_order,
          'settlement_source', settlement_source,
          'settlement_provisional', settlement_provisional,
          'broker_fill_evidence', jsonb_build_object(
            'status', 'FILLED', 'order_type', 'NET_CREDIT', 'filled_quantity', 1)
        ) AS metadata
      FROM (VALUES
        (100006, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', NULL,
          '{"fee_status":"confirmed","gross_pnl_usd":330,"actual_fees_usd":9.76,"net_pnl_usd":320.24}'::jsonb,
          'manual-6', NULL, false),
        (100007, 'SPX', 'CLOSED', 'drawdown_morning', 1.65, -2.05, 'live', NULL,
          '{"fee_status":"confirmed","gross_pnl_usd":-205,"actual_fees_usd":9.22,"net_pnl_usd":-214.22}',
          NULL, NULL, false),
        (100008, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', NULL, NULL,
          'manual-8', NULL, false),
        (100009, 'SPX', 'CLOSED', 'cash_settled', 0, -3.749, 'live', NULL, NULL,
          NULL, 'schwab_expiration_transactions', false),
        (100010, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', NULL,
          '{"fee_status":"confirmed","gross_pnl_usd":340,"actual_fees_usd":9.76,"net_pnl_usd":330.24}',
          'manual-10', NULL, false),
        (100011, 'SPX', 'CLOSED', 'cash_settled', 0, -3.749, 'live', NULL, NULL,
          NULL, 'provisional_final_1m_close', true),
        (415, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', NULL, NULL,
          'legacy', NULL, false),
        (100012, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live_rehearsal', NULL, NULL,
          'rehearsal', NULL, false),
        (100013, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', 'ask_entry_v1', NULL,
          'paper', NULL, false),
        (100014, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', NULL, NULL,
          'independent', NULL, false),
        (100015, 'SPX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', NULL, NULL,
          NULL, NULL, false),
        (100016, 'SPX', 'OPEN', NULL, NULL, NULL, 'live', NULL, NULL,
          NULL, NULL, false),
        (100017, 'NDX', 'CLOSED', 'manual_close', 7.00, 3.30, 'live', NULL, NULL,
          'ndx', NULL, false),
        (100018, 'SPX', 'CLOSED', 'drawdown_morning', 7.00, 3.30, 'live', NULL, NULL,
          NULL, NULL, false)
      ) AS fixture(id, underlying, status, reason, exit_price, ledger, role, paper_model,
                  cash, manual_order, settlement_source, settlement_provisional)
    ), broker_order_intents AS (
      SELECT t.id AS trade_id, t.underlying, t.trade_date, 1 AS quantity, s.side,
        'FILLED' AS status, 'order' AS broker_order_id,
        jsonb_build_object('orderId', 'order', 'status', 'FILLED', 'filledQuantity', 1,
          'orderType', CASE s.side WHEN 'ENTRY' THEN 'NET_DEBIT' ELSE 'NET_CREDIT' END
        ) AS raw_broker_payload
      FROM butterfly_trades t CROSS JOIN (VALUES ('ENTRY'), ('EXIT')) AS s(side)
      WHERE (s.side = 'ENTRY' AND t.id <> 100014) OR (s.side = 'EXIT' AND t.id = 100007)
    ),
    """
    cohort = live_targets()[15].split('\nSELECT id AS "Trade"', 1)[0]
    # The synthetic query can run in any scratch database. The shipped query's
    # database guard is checked separately.
    cohort = cohort[cohort.index("WITH fills AS (") + len("WITH "):]
    cohort = cohort.replace(LIVE_DB_GUARD, "true")
    result = subprocess.run(
        [os.environ["GRAFANA_TEST_PSQL"], "-XAt", "-v", "ON_ERROR_STOP=1"],
        input=f"""BEGIN READ ONLY;
        {sql}{cohort}
        SELECT jsonb_agg(jsonb_build_array(id, gross, posted_fees, net, fee_status) ORDER BY id)
        FROM live;
        ROLLBACK;
        """,
        check=True,
        capture_output=True,
        text=True,
    )
    records = json.loads(next(line for line in result.stdout.splitlines() if line.startswith("[")))
    assert records == [
        [100006, 330, 9.76, 320.24, "confirmed"],
        [100007, -205, 9.22, -214.22, "confirmed"],
        [100008, 330, None, 330, "pending"],
        [100009, -370, 4.90, -374.90, "confirmed"],
        [100010, 330, None, 330, "stale"],
        [100011, -370, None, -374.90, "provisional"],
    ]
