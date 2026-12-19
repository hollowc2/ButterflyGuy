"""Tests for the independent approved-account salted digest guard (Finding 08)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butterfly_guy.core.account_guard import (
    AccountGuardError,
    compute_salted_digest,
    generate_salted_digest,
    load_approved_account_digest,
    parse_salted_digest,
    verify_account_digest,
)
from butterfly_guy.core.config import SchwabSettings
from butterfly_guy.data.schwab_client import SchwabClientWrapper


def test_generate_parse_and_verify_salted_digest():
    acct = "123456789"
    spec = generate_salted_digest(acct)
    salt, digest_hex = parse_salted_digest(spec)
    assert len(salt) == 32
    assert len(digest_hex) == 64
    assert compute_salted_digest(acct, salt) == spec
    assert verify_account_digest(acct, spec) == spec


@pytest.mark.parametrize(
    "bad_spec",
    [
        "",
        "no-colon",
        "short:" + "a" * 64,
        "A" * 32 + ":" + "a" * 64,
        "0" * 32 + ":" + "a" * 63,
        "0" * 32 + ":" + "g" * 64,
    ],
)
def test_parse_rejects_malformed_specs(bad_spec: str):
    with pytest.raises(AccountGuardError):
        parse_salted_digest(bad_spec)


def test_verify_mismatch_does_not_leak_account_number():
    spec = generate_salted_digest("111222333")
    secret_acct = "999888777"
    with pytest.raises(AccountGuardError, match="does not match") as exc_info:
        verify_account_digest(secret_acct, spec)
    assert secret_acct not in str(exc_info.value)


def test_load_approved_account_digest_valid_missing_and_multiline(tmp_path: Path):
    spec = generate_salted_digest("555666777")
    valid = tmp_path / "approved.sha256"
    valid.write_text(f"{spec}\n", encoding="utf-8")
    assert load_approved_account_digest(valid) == spec

    with pytest.raises(AccountGuardError, match="unreadable"):
        load_approved_account_digest(tmp_path / "missing.sha256")

    multiline = tmp_path / "multi.sha256"
    multiline.write_text(f"{spec}\n{spec}\n", encoding="utf-8")
    with pytest.raises(AccountGuardError, match="exactly one line"):
        load_approved_account_digest(multiline)


def _mock_account_response(account_number: str, account_hash: str) -> MagicMock:
    resp = MagicMock(status_code=200)
    resp.json.return_value = [{"accountNumber": account_number, "hashValue": account_hash}]
    return resp


@pytest.mark.asyncio
async def test_schwab_wrapper_verifies_resolved_account_and_enforces_on_reload(tmp_path: Path):
    approved_acct = "444555666"
    spec = generate_salted_digest(approved_acct)
    digest_file = tmp_path / "live-approved-account.sha256"
    digest_file.write_text(f"{spec}\n", encoding="utf-8")

    settings = SchwabSettings(
        api_key="k",
        secret_key="s",
        account_id=approved_acct,
        token_path=str(tmp_path / "tokens.json"),
    )
    wrapper = SchwabClientWrapper(settings)

    first_client = MagicMock(
        get_account_numbers=AsyncMock(return_value=_mock_account_response(approved_acct, "h1")),
        close_async_session=AsyncMock(),
    )
    with patch.object(wrapper, "_build_client", return_value=first_client), patch.object(
        wrapper, "_read_creation_timestamp", return_value=1
    ):
        await wrapper.initialize()

    assert wrapper.verify_approved_account_file(digest_file) == spec

    # A reload resolving a different account number must fail closed and keep the old client.
    bad_client = MagicMock(
        get_account_numbers=AsyncMock(return_value=_mock_account_response("000111222", "h2")),
        close_async_session=AsyncMock(),
    )
    wrapper.settings.account_id = "000111222"
    with patch.object(wrapper, "_build_client", return_value=bad_client), patch.object(
        wrapper, "_read_creation_timestamp", return_value=2
    ), pytest.raises(AccountGuardError):
        await wrapper.reload_if_reauthorized()

    bad_client.close_async_session.assert_awaited_once()
    assert wrapper.account_hash == "h1"

    # A reload resolving the approved account succeeds.
    good_client = MagicMock(
        get_account_numbers=AsyncMock(return_value=_mock_account_response(approved_acct, "h3")),
        close_async_session=AsyncMock(),
    )
    wrapper.settings.account_id = approved_acct
    with patch.object(wrapper, "_build_client", return_value=good_client), patch.object(
        wrapper, "_read_creation_timestamp", return_value=3
    ):
        assert await wrapper.reload_if_reauthorized() is True

    assert wrapper.account_hash == "h3"


@pytest.mark.asyncio
async def test_schwab_wrapper_verify_requires_initialization():
    wrapper = SchwabClientWrapper(SchwabSettings(account_id="123"))
    with pytest.raises(AccountGuardError, match="not resolved"):
        wrapper.verify_approved_account_digest(generate_salted_digest("123"))


def test_generate_approved_account_digest_cli_never_echoes_account(tmp_path: Path):
    acct = "777888999"
    out_file = tmp_path / "approved.sha256"
    proc = subprocess.run(
        [sys.executable, "tools/generate_approved_account_digest.py", "--stdin",
         "--output", str(out_file)],
        input=f"{acct}\n",
        text=True,
        capture_output=True,
        check=True,
    )
    assert acct not in proc.stdout and acct not in proc.stderr
    spec = load_approved_account_digest(out_file)
    assert verify_account_digest(acct, spec) == spec

    env = {**os.environ, "TEST_ACCT_ID": acct}
    proc_stdout = subprocess.run(
        [sys.executable, "tools/generate_approved_account_digest.py",
         "--env-var", "TEST_ACCT_ID", "--output", "-"],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    assert acct not in proc_stdout.stdout and acct not in proc_stdout.stderr
    assert verify_account_digest(acct, proc_stdout.stdout.strip()) == proc_stdout.stdout.strip()
