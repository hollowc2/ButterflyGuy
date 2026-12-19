"""Historical replacements must not hide active or unknown replacement orders."""
import runpy
from unittest.mock import AsyncMock, Mock, patch

import pytest


def order(status):
    return {
        "status": status,
        "orderLegCollection": [{"instrument": {"symbol": "SPXW  261028C07700000"}}],
    }


@pytest.mark.parametrize("replacement_status", ["FILLED", "WORKING", "NEW_STATE", None])
def test_deploy_gate_checks_replacement_independently(replacement_status):
    replaced = order("REPLACED")
    replaced["childOrderStrategies"] = [order(replacement_status)]
    response = Mock()
    response.json.return_value = [replaced]
    client = Mock(
        initialize=AsyncMock(), close=AsyncMock(),
        _retry=AsyncMock(return_value=response),
        get_account_snapshot=AsyncMock(return_value={"securitiesAccount": {"positions": []}}),
    )
    with patch("butterfly_guy.data.schwab_client.SchwabClientWrapper", return_value=client):
        if replacement_status == "FILLED":
            runpy.run_path("tools/deploy_broker_flat_check.py")
        elif replacement_status == "WORKING":  # read fine, not flat: exit 3 (Phase 1C)
            with pytest.raises(SystemExit) as stopped:
                runpy.run_path("tools/deploy_broker_flat_check.py")
            assert stopped.value.code == 3
        else:  # unknown is a failure to read, not "not flat"
            with pytest.raises(RuntimeError, match="Broker has (unmapped|missing) SPX order"):
                runpy.run_path("tools/deploy_broker_flat_check.py")
    client.close.assert_awaited_once()


@pytest.mark.parametrize(
    "snapshot",
    [{}, {"securitiesAccount": {}}, {"securitiesAccount": {"currentBalances": {}}}],
)
def test_deploy_gate_refuses_an_incomplete_account_snapshot(snapshot):
    """Review 2026-12-15 finding 01: an unreadable account is not a flat one."""
    from butterfly_guy.data.schwab_client import BrokerStateUnknownError

    response = Mock()
    response.json.return_value = []
    client = Mock(
        initialize=AsyncMock(), close=AsyncMock(),
        _retry=AsyncMock(return_value=response),
        get_account_snapshot=AsyncMock(return_value=snapshot),
    )
    with patch(
        "butterfly_guy.data.schwab_client.SchwabClientWrapper", return_value=client
    ), pytest.raises(BrokerStateUnknownError):
        runpy.run_path("tools/deploy_broker_flat_check.py")
    client.close.assert_awaited_once()


def _held(symbol):
    return {"securitiesAccount": {"positions": [{
        "longQuantity": 1,
        "instrument": {"assetType": "OPTION", "symbol": symbol, "underlyingSymbol": "SPXW"},
    }]}}


@pytest.mark.parametrize(
    ("argv", "symbol", "now", "flat"),
    [
        # Schwab lists 11-19's expired legs until its overnight posting.
        (["-", "--ignore-expired"], "SPXW  261119C07435000", (2026, 11, 19, 16, 15), True),
        (["-", "--ignore-expired"], "SPXW  261119C07435000", (2026, 11, 20, 6, 35), True),
        (["-", "--ignore-expired"], "SPXW  261119C07435000", (2026, 11, 19, 15, 59), False),
        (["-", "--ignore-expired"], "SPXW  261120C07435000", (2026, 11, 19, 16, 15), False),
        (["-", "--ignore-expired"], "NOT-AN-OCC-SYMBOL", (2026, 11, 19, 16, 15), False),
        (["-"], "SPXW  261119C07435000", (2026, 11, 19, 16, 15), False),
    ],
)
def test_close_out_gate_ignores_only_expired_legs(argv, symbol, now, flat):
    import datetime as dt

    from butterfly_guy.core.time_utils import EASTERN

    response = Mock()
    response.json.return_value = []
    client = Mock(
        initialize=AsyncMock(), close=AsyncMock(),
        _retry=AsyncMock(return_value=response),
        get_account_snapshot=AsyncMock(return_value=_held(symbol)),
    )
    with patch("butterfly_guy.data.schwab_client.SchwabClientWrapper", return_value=client), \
         patch("butterfly_guy.core.time_utils.now_eastern",
               return_value=dt.datetime(*now, tzinfo=EASTERN)), \
         patch("sys.argv", argv):
        if flat:
            runpy.run_path("tools/deploy_broker_flat_check.py")
        else:
            with pytest.raises(SystemExit) as stopped:
                runpy.run_path("tools/deploy_broker_flat_check.py")
            assert stopped.value.code == 3  # read fine, holds a position (Phase 1C)


def test_deploy_gate_verifies_approved_account_digest(capsys):
    from butterfly_guy.core.account_guard import AccountGuardError, generate_salted_digest

    approved_spec = generate_salted_digest("123456789")
    response = Mock()
    response.json.return_value = []

    ok_client = Mock(
        initialize=AsyncMock(),
        close=AsyncMock(),
        _retry=AsyncMock(return_value=response),
        get_account_snapshot=AsyncMock(return_value={"securitiesAccount": {"positions": []}}),
        verify_approved_account_digest=Mock(return_value=approved_spec),
    )
    with patch("butterfly_guy.data.schwab_client.SchwabClientWrapper", return_value=ok_client), \
         patch("sys.argv", ["-", "--approved-account-digest", approved_spec]):
        runpy.run_path("tools/deploy_broker_flat_check.py")
    ok_client.verify_approved_account_digest.assert_called_once_with(approved_spec)
    assert f"approved_account_digest={approved_spec}" in capsys.readouterr().out
    ok_client.close.assert_awaited_once()

    bad_client = Mock(
        initialize=AsyncMock(),
        close=AsyncMock(),
        _retry=AsyncMock(return_value=response),
        get_account_snapshot=AsyncMock(return_value={"securitiesAccount": {"positions": []}}),
        verify_approved_account_digest=Mock(side_effect=AccountGuardError("mismatch")),
    )
    with patch("butterfly_guy.data.schwab_client.SchwabClientWrapper", return_value=bad_client), \
         patch("sys.argv", ["-", "--approved-account-digest", approved_spec]), \
         pytest.raises(AccountGuardError, match="mismatch"):
        runpy.run_path("tools/deploy_broker_flat_check.py")
    bad_client.close.assert_awaited_once()
