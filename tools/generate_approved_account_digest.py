"""Generate a salted SHA-256 digest file for the approved live Schwab account.

Reads the account identifier from ``--env-var`` or stdin without printing it, and
writes ``<salt_hex>:<sha256_hex>`` to ``--output`` (or stdout when ``--output -``).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from butterfly_guy.core.account_guard import generate_salted_digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--env-var",
        help="Environment variable containing the approved Schwab account number",
    )
    source.add_argument(
        "--stdin",
        action="store_true",
        help="Read the approved Schwab account number from stdin",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output file path, or '-' to write the salted digest to stdout",
    )
    args = parser.parse_args(argv)

    if args.env_var:
        account_number = os.environ.get(args.env_var, "").strip()
        if not account_number:
            print(f"Environment variable {args.env_var} is empty or unset", file=sys.stderr)
            return 2
    else:
        account_number = sys.stdin.read().strip()
        if not account_number:
            print("Stdin did not provide an account number", file=sys.stderr)
            return 2

    spec = generate_salted_digest(account_number)
    if args.output == "-":
        print(spec)
    else:
        out_path = Path(args.output)
        out_path.write_text(f"{spec}\n", encoding="utf-8")
        os.chmod(out_path, 0o644)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
