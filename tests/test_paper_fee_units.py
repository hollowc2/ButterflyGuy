"""Hand-calculated ask_entry_v1 accounting; quantity changes aggregate dollars only."""

from unittest.mock import AsyncMock, patch

import pytest

from butterfly_guy.execution.order_manager import LiveSpread
from butterfly_guy.reports.live_performance import trade_pnl_dollars
from tests.test_order_manager import make_candidate, make_order_manager, make_settings


@pytest.mark.parametrize("quantity,side_fee,net_pnl", [(1, 4.88, -67), (2, 9.76, -134),
                                                   (3, 14.64, -201)])
async def test_ask_entry_mark_exit_and_aggregate_dollars(quantity, side_fee, net_pnl):
    # Four contracts per fly at $1.22 each (posted 2026-12-02) = $4.88 per fly per side
    # = .0488 pts. Entry ask 4.00 + .0488 -> 4.05. Exit mark 3.43 - .0488 -> 3.38.
    # After rounding: -.67 points = -$67/fly: $30 crossing from mid 3.70 to the ask,
    # $27 mark move, $10 embedded fees. Do not subtract fees again.
    manager, broker = make_order_manager(make_settings(
        paper_trading=True, paper_commission_per_contract=1.22,
        paper_slippage_per_spread=2.0,
    ), underlying="SPX")
    candidate = make_candidate(7320, 7360, 7400, 3.70)
    spread = LiveSpread(bid=3.0, mark=3.70, ask=4.0)
    with patch.object(manager, "_fetch_live_spread", new=AsyncMock(return_value=spread)):
        entry = await manager.execute_single_attempt(candidate, limit_price=4, quantity=quantity)
        exit_fill = await manager.execute_exit(candidate, current_value=3.43, quantity=quantity)
    assert entry["fill_price"] == 4.05
    assert exit_fill["fill_price"] == 3.38
    assert manager._commission() * 100 * quantity == pytest.approx(side_fee)
    assert trade_pnl_dollars(
        exit_fill["fill_price"] - entry["fill_price"], quantity,
    ) == pytest.approx(net_pnl)
    assert (4.05 - 4.00 + 3.43 - 3.38) * 100 * quantity == pytest.approx(10 * quantity)
    broker.place_order.assert_not_awaited()
