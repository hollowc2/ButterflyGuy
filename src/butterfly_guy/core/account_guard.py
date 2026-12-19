"""Independent salted-digest verification for the approved live Schwab account.

Stores only ``<salt_hex>:<sha256_hex>`` outside ``.env`` so activation and startup
verify the broker-resolved ``accountNumber`` without logging or duplicating raw IDs.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from pathlib import Path

_DIGEST_RE = re.compile(r"^([0-9a-f]{16,}):([0-9a-f]{64})$")
_SALT_RE = re.compile(r"^[0-9a-f]{16,}$")


class AccountGuardError(RuntimeError):
    """Raised when the approved-account digest file is invalid or does not match."""


def parse_salted_digest(spec: str) -> tuple[str, str]:
    """Validate and split a ``<salt_hex>:<sha256_hex>`` specification."""
    cleaned = spec.strip()
    match = _DIGEST_RE.fullmatch(cleaned)
    if match is None:
        raise AccountGuardError(
            "Approved account digest must use lowercase '<salt_hex>:<sha256_hex>' format"
        )
    return match.group(1), match.group(2)


def compute_salted_digest(account_number: str, salt: str) -> str:
    """Compute ``<salt_hex>:<sha256_hex>`` for ``account_number`` using ``salt``."""
    acct = account_number.strip()
    if not acct:
        raise AccountGuardError("Resolved broker account number is empty")
    salt_hex = salt.strip()
    if _SALT_RE.fullmatch(salt_hex) is None:
        raise AccountGuardError("Salt must be at least 16 lowercase hexadecimal characters")
    digest = hashlib.sha256(f"{salt_hex}:{acct}".encode()).hexdigest()
    return f"{salt_hex}:{digest}"


def generate_salted_digest(account_number: str) -> str:
    """Generate a fresh random-salted digest for ``account_number``."""
    return compute_salted_digest(account_number, secrets.token_hex(16))


def load_approved_account_digest(path: str | Path) -> str:
    """Load and validate a single-line salted digest file, failing closed on errors."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise AccountGuardError(
            f"Approved account digest file is unreadable: {target}"
        ) from exc
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) != 1:
        raise AccountGuardError(
            f"Approved account digest file must contain exactly one line: {target}"
        )
    salt, expected_hex = parse_salted_digest(lines[0])
    return f"{salt}:{expected_hex}"


def verify_account_digest(account_number: str, expected_spec: str) -> str:
    """Verify ``account_number`` matches ``expected_spec`` in constant time.

    Never embeds ``account_number`` in error messages or return values.
    """
    salt, expected_hex = parse_salted_digest(expected_spec)
    actual_spec = compute_salted_digest(account_number, salt)
    _, actual_hex = parse_salted_digest(actual_spec)
    if not hmac.compare_digest(actual_hex, expected_hex):
        raise AccountGuardError(
            "Resolved Schwab account does not match the approved account digest"
        )
    return actual_spec
