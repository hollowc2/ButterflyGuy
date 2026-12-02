"""PostgreSQL contract for append-only trade metadata lists."""

from tests.integration.test_exit_notifications_db import (  # noqa: F401 (fixture)
    insert_trade,
    notification_db,
    state,
)


async def test_append_metadata_item_keeps_entries_from_earlier_monitor_starts(
    notification_db,  # noqa: F811
):
    queries, trade_id = await insert_trade(notification_db, close=False)
    first = {"access_mode": "direct", "provider": "DirectSchwabMarketDataProvider"}
    second = {"access_mode": "gateway", "provider": "GatewayAuthoritativeMarketDataProvider"}

    await queries.append_metadata_item(trade_id, "market_data_access", first)
    await queries.merge_metadata(trade_id, {"unrelated": 1})
    await queries.append_metadata_item(trade_id, "market_data_access", second)

    meta = await state(notification_db, trade_id)
    assert meta["market_data_access"] == [first, second]
    assert meta["unrelated"] == 1


async def test_append_metadata_item_never_appends_into_a_non_list_value(
    notification_db,  # noqa: F811
):
    queries, trade_id = await insert_trade(notification_db, close=False)
    await queries.merge_metadata(trade_id, {"market_data_access": {"access_mode": "direct"}})

    await queries.append_metadata_item(trade_id, "market_data_access", {"access_mode": "x"})

    assert (await state(notification_db, trade_id))["market_data_access"] == [
        {"access_mode": "x"},
    ]
