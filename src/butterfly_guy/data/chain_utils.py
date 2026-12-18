"""Shared utilities for parsing Schwab option chain responses."""

from __future__ import annotations

import datetime as dt
import math
import re
from collections.abc import Generator, Iterable, Mapping, Sequence
from typing import Any, TypeVar

from butterfly_guy.core.logging import get_logger

log = get_logger(__name__)

# PM-settled roots for the traded underlyings. On monthly-expiration days the index
# chain can list the AM-settled root (SPX, NDX) alongside these under one strike.
PM_SETTLED_ROOTS = frozenset({"SPXW", "NDXP", "XSP"})
AM_SETTLED_ROOTS = frozenset({"SPX", "NDX"})

_ROOT_RE = re.compile(r"^([A-Z]+)")
_OCC_RE = re.compile(r"^([A-Z]+)\s*(\d{6})([CP])\d{8}$")

#: option_chain_snapshots columns that identify one strike's contracts at one snapshot.
SNAPSHOT_CONTRACT_KEY = ("snapshot_time", "strike", "option_type")

RowT = TypeVar("RowT", bound=Mapping[str, Any])


def valid_quote_prices(bid: object, ask: object, mark: object) -> bool:
    """Require explicit finite, nonnegative prices and an uncrossed market."""
    return all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value) and value >= 0
        for value in (bid, ask, mark)
    ) and bid <= ask


def valid_pilot_leg(
    opt: Mapping[str, Any], underlying: str, expiration: dt.date,
    direction: str, strike: float, now: dt.datetime, max_age: float,
) -> bool:
    """Apply the pilot quote clock and verify the SPXW series independently of map keys."""
    timestamp = opt.get("quoteTimeInLong")
    if (
        not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool)
        or not 0 <= now.timestamp() - timestamp / 1000 <= max_age
    ):
        return False
    if underlying != "SPX":
        return True
    expected = f"SPXW  {expiration:%y%m%d}{direction[0]}{round(strike * 1000):08d}"
    if "expirationDate" in opt:
        try:
            if dt.datetime.fromisoformat(opt["expirationDate"]).date() != expiration:
                return False
        except (TypeError, ValueError):
            return False
    return (
        opt.get("symbol") == expected
        and opt.get("settlementType", "P") == "P"
        and opt.get("putCall", direction) == direction
        and opt.get("strikePrice", strike) == strike
    )


def _is_am_settled(opt: Mapping[str, Any]) -> bool:
    """True when the contract is explicitly AM-settled by settlementType or root."""
    if opt.get("settlementType") == "A":
        return True
    match = _ROOT_RE.match(str(opt.get("symbol") or ""))
    if match and match.group(1) in AM_SETTLED_ROOTS:
        return True
    return False


def _is_pm_settled(opt: Mapping[str, Any]) -> bool:
    """True when the contract is PM-settled, by symbol root, else by settlementType."""
    if _is_am_settled(opt):
        return False
    match = _ROOT_RE.match(str(opt.get("symbol") or ""))
    if match:
        return match.group(1) in PM_SETTLED_ROOTS
    return opt.get("settlementType") == "P"


def _coerce_date(value: Any) -> dt.date | None:
    """Extract a calendar date from date, datetime, or ISO-date string values."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _occ_matches(
    opt: Mapping[str, Any],
    expiration: dt.date | None,
    option_type: str | None,
) -> bool:
    """When symbol is a standard OCC contract, verify its expiry date and call/put flag."""
    symbol = str(opt.get("symbol") or "").strip()
    match = _OCC_RE.match(symbol)
    if not match:
        return True
    _, yymmdd, cp = match.groups()
    if expiration is not None and yymmdd != expiration.strftime("%y%m%d"):
        return False
    if option_type and cp != option_type[0].upper():
        return False
    return True


def select_strike_contract(options: Sequence[RowT], **log_context: Any) -> RowT | None:
    """Return the contract to trade among those listed under one strike.

    A lone explicitly AM-settled contract (e.g. third-Friday SPX/NDX or
    settlementType='A') is rejected. Any other singleton is returned as-is.
    Several contracts (e.g. SPX and SPXW on a monthly expiration) resolve to the
    single PM-settled one; if there is not exactly one, None is returned with a
    warning rather than guessing.
    """
    if len(options) == 1:
        if _is_am_settled(options[0]):
            log.warning(
                "chain_strike_am_settled_contract_rejected",
                **log_context,
                symbol=options[0].get("symbol"),
                settlement_type=options[0].get("settlementType"),
            )
            return None
        return options[0]
    pm_settled = [opt for opt in options if _is_pm_settled(opt)]
    if len(pm_settled) == 1:
        return pm_settled[0]
    log.warning(
        "chain_strike_ambiguous_contracts",
        **log_context,
        symbols=[opt.get("symbol") for opt in options],
        pm_settled_count=len(pm_settled),
    )
    return None


def find_chain_contracts_by_symbol(
    chain_data: dict,
    expiration: dt.date,
    direction: str,
    target_symbols: Mapping[float, str],
) -> dict[float, dict]:
    """Return exact held contracts keyed by strike from *chain_data*.

    Rejects empty expected symbols, AM-settled contracts, OCC expiration/type
    mismatches, and duplicate entries sharing the same held symbol at one strike.
    """
    map_key = "callExpDateMap" if direction == "CALL" else "putExpDateMap"
    exp_map = chain_data.get(map_key, {})
    exp_str = str(expiration)
    matched: dict[float, dict] = {}
    ambiguous: set[float] = set()

    for exp_key, strikes in exp_map.items():
        if exp_key.split(":", 1)[0] != exp_str:
            continue
        for strike_str, options in strikes.items():
            if not options:
                continue
            strike = float(strike_str)
            expected = target_symbols.get(strike)
            if not expected:
                continue
            hits = [opt for opt in options if opt.get("symbol") == expected]
            if not hits:
                continue
            if (
                len(hits) == 1 and strike not in matched and strike not in ambiguous
                and not _is_am_settled(hits[0])
                and _occ_matches(hits[0], expiration, direction)
            ):
                matched[strike] = hits[0]
            else:
                ambiguous.add(strike)
                matched.pop(strike, None)
                log.warning(
                    "chain_held_symbol_ambiguous",
                    strike=strike,
                    symbol=expected,
                    matches=len(hits),
                )
    return matched


def select_pm_settled_rows(
    rows: Iterable[RowT],
    key_fields: Sequence[str] = SNAPSHOT_CONTRACT_KEY,
    *,
    expiration: dt.date | None = None,
) -> list[RowT]:
    """Apply the live parser's one-contract-per-strike rule to option_chain_snapshots rows.

    The collector stores every contract a strike lists; selection and replay must see the
    same single contract live trading would. Rows are grouped by *key_fields* (missing
    fields count as None) and order of first appearance is kept. Standard OCC symbols
    must also match the expected expiration (when passed or present on the row) and
    ``option_type``, matching ``iter_chain_options``.
    """
    groups: dict[tuple, list[RowT]] = {}
    for row in rows:
        groups.setdefault(tuple(row.get(field) for field in key_fields), []).append(row)
    selected: list[RowT] = []
    for key, options in groups.items():
        contract = select_strike_contract(options, key=[str(part) for part in key])
        if contract is None:
            continue
        row_expiration = (
            expiration if expiration is not None else _coerce_date(contract.get("expiration"))
        )
        option_type = contract.get("option_type")
        if _occ_matches(
            contract,
            row_expiration,
            str(option_type) if option_type is not None else None,
        ):
            selected.append(contract)
    return selected


def iter_chain_options(
    chain_data: dict,
    expiration: dt.date,
    direction: str | None = None,
) -> Generator[tuple[float, str, dict], None, None]:
    """Yield (strike, option_type, opt_dict) for each option matching the expiration.

    A strike with one contract yields it. A strike with several contracts (e.g. SPX
    and SPXW on a monthly expiration) yields the single PM-settled one; if there is
    not exactly one, the strike is skipped with a warning rather than guessed.

    Args:
        chain_data: Raw Schwab option chain response.
        expiration: Target expiration date to filter on.
        direction: "CALL", "PUT", or None for both.
    """
    pairs: list[tuple[str, str]] = []
    if direction != "PUT":
        pairs.append(("CALL", "callExpDateMap"))
    if direction != "CALL":
        pairs.append(("PUT", "putExpDateMap"))

    exp_str = str(expiration)
    for option_type, map_key in pairs:
        exp_map = chain_data.get(map_key, {})
        for exp_key, strikes in exp_map.items():
            if exp_key.split(":", 1)[0] != exp_str:
                continue
            for strike_str, options in strikes.items():
                if not options:
                    continue
                contract = select_strike_contract(
                    options, strike=strike_str, option_type=option_type
                )
                if contract is not None and _occ_matches(contract, expiration, option_type):
                    yield float(strike_str), option_type, contract
