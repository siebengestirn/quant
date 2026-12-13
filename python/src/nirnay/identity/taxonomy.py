"""Full-universe instrument taxonomy with explicit field dispositions.

Scope covers every instrument class declared by ``InstrumentClass``:
cash equity, ETF, REIT, InvIT, index, government and corporate debt,
mutual funds, equity/currency/commodity futures and options, plus an
explicitly contracted approval class. Each class carries its own
identity and contract field schema; an equity ISIN is not reused as a
universal instrument identity.

Every data field is described by a ``FieldDisposition`` rather than by a
fabricated value. Inapplicable, unprovided, unentitled, ambiguous and
invalid observations remain visible, and unsupported input fails closed to
``UNKNOWN``. This module performs no I/O, defines no security symbols,
claims no provider qualification, and places no orders: NO TRADE.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISIN_RE = re.compile(r"^[A-Z]{2}[0-9A-Z]{9}[0-9]$")
_OPTION_TYPES = frozenset({"CE", "PE", "CALL", "PUT"})


class InstrumentClass(StrEnum):
    """Declared instrument classes, each with a distinct contract schema."""

    CASH_EQUITY = "CASH_EQUITY"
    ETF = "ETF"
    INDEX = "INDEX"
    EQUITY_FUTURE = "EQUITY_FUTURE"
    EQUITY_OPTION = "EQUITY_OPTION"
    CURRENCY_FUTURE = "CURRENCY_FUTURE"
    CURRENCY_OPTION = "CURRENCY_OPTION"
    COMMODITY_FUTURE = "COMMODITY_FUTURE"
    COMMODITY_OPTION = "COMMODITY_OPTION"
    REIT = "REIT"
    INVIT = "INVIT"
    DEBT_GOVERNMENT = "DEBT_GOVERNMENT"
    DEBT_CORPORATE = "DEBT_CORPORATE"
    MUTUAL_FUND = "MUTUAL_FUND"
    OTHER_APPROVED = "OTHER_APPROVED"


class FieldDisposition(StrEnum):
    """Explicit status of one field for one instrument class."""

    SUPPORTED = "SUPPORTED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    NOT_PROVIDED = "NOT_PROVIDED"
    NOT_ENTITLED = "NOT_ENTITLED"
    UNKNOWN = "UNKNOWN"
    INVALID = "INVALID"


IDENTITY_FIELDS: dict[InstrumentClass, tuple[str, ...]] = {
    InstrumentClass.CASH_EQUITY: (
        "exchange",
        "segment",
        "isin",
        "trading_series",
    ),
    InstrumentClass.ETF: (
        "exchange",
        "segment",
        "isin",
        "ets",
        "series",
    ),
    InstrumentClass.INDEX: (
        "index_id",
        "exchange",
        "segment",
        "currency",
    ),
    InstrumentClass.EQUITY_FUTURE: (
        "exchange",
        "segment",
        "underlying",
        "expiry",
        "lot_size",
        "tick_size",
        "multiplier",
    ),
    InstrumentClass.EQUITY_OPTION: (
        "exchange",
        "segment",
        "underlying",
        "expiry",
        "strike",
        "option_type",
        "lot_size",
        "tick_size",
        "multiplier",
    ),
    InstrumentClass.CURRENCY_FUTURE: (
        "exchange",
        "segment",
        "underlying",
        "quote_convention",
        "expiry",
        "lot_size",
        "tick_size",
        "multiplier",
    ),
    InstrumentClass.CURRENCY_OPTION: (
        "exchange",
        "segment",
        "underlying",
        "quote_convention",
        "expiry",
        "strike",
        "option_type",
        "lot_size",
        "tick_size",
        "multiplier",
    ),
    InstrumentClass.COMMODITY_FUTURE: (
        "exchange",
        "segment",
        "underlying",
        "quote_convention",
        "delivery_mode",
        "settlement_type",
        "expiry",
        "lot_size",
        "tick_size",
        "multiplier",
    ),
    InstrumentClass.COMMODITY_OPTION: (
        "exchange",
        "segment",
        "underlying",
        "quote_convention",
        "delivery_mode",
        "settlement_type",
        "expiry",
        "strike",
        "option_type",
        "lot_size",
        "tick_size",
        "multiplier",
    ),
    InstrumentClass.REIT: (
        "exchange",
        "segment",
        "isin",
        "series",
    ),
    InstrumentClass.INVIT: (
        "exchange",
        "segment",
        "isin",
        "series",
    ),
    InstrumentClass.DEBT_GOVERNMENT: (
        "exchange",
        "segment",
        "isin",
        "series",
    ),
    InstrumentClass.DEBT_CORPORATE: (
        "exchange",
        "segment",
        "isin",
        "series",
    ),
    InstrumentClass.MUTUAL_FUND: (
        "exchange",
        "segment",
        "isin",
        "fund_house_id",
        "scheme_id",
        "plan",
        "option",
    ),
    InstrumentClass.OTHER_APPROVED: (
        "exchange",
        "segment",
        "contract_id",
        "contract_schema_version",
    ),
}



IDENTITY_ALTERNATIVES: dict[InstrumentClass, tuple[tuple[str, ...], ...]] = {
    InstrumentClass.ETF: (("ets", "series"),),
}

ANALYTICS_FIELDS: tuple[str, ...] = (
    "close",
    "volume",
    "open_interest",
    "delta",
    "gamma",
    "theta",
    "vega",
    "rho",
)

_GREEK_FIELDS = frozenset({"delta", "gamma", "theta", "vega", "rho"})
_TEXT_FIELDS = frozenset(
    {
        "exchange",
        "segment",
        "trading_series",
        "ets",
        "series",
        "index_id",
        "currency",
        "underlying",
        "quote_convention",
        "delivery_mode",
        "settlement_type",
        "contract_id",
        "contract_schema_version",
        "fund_house_id",
        "scheme_id",
        "plan",
        "option",
    }
)
_DATE_FIELDS = frozenset({"expiry"})
_DECIMAL_FIELDS = frozenset({"strike", "lot_size", "tick_size", "multiplier"})
_ISIN_CLASSES = frozenset(
    {
        InstrumentClass.CASH_EQUITY,
        InstrumentClass.ETF,
        InstrumentClass.REIT,
        InstrumentClass.INVIT,
        InstrumentClass.DEBT_GOVERNMENT,
        InstrumentClass.DEBT_CORPORATE,
        InstrumentClass.MUTUAL_FUND,
    }
)
_CASH_CLASSES = frozenset(
    {
        InstrumentClass.CASH_EQUITY,
        InstrumentClass.ETF,
        InstrumentClass.REIT,
        InstrumentClass.INVIT,
    }
)
_DEBT_CLASSES = frozenset(
    {InstrumentClass.DEBT_GOVERNMENT, InstrumentClass.DEBT_CORPORATE}
)
_FUTURE_CLASSES = frozenset(
    {
        InstrumentClass.EQUITY_FUTURE,
        InstrumentClass.CURRENCY_FUTURE,
        InstrumentClass.COMMODITY_FUTURE,
    }
)
_OPTION_CLASSES = frozenset(
    {
        InstrumentClass.EQUITY_OPTION,
        InstrumentClass.CURRENCY_OPTION,
        InstrumentClass.COMMODITY_OPTION,
    }
)
_DERIVATIVE_CLASSES = _FUTURE_CLASSES | _OPTION_CLASSES


def _resolve_class(value: Any) -> InstrumentClass | None:
    """Resolve an enum member or canonical string, else return None."""
    if isinstance(value, InstrumentClass):
        return value
    if isinstance(value, str):
        try:
            return InstrumentClass(value.strip().upper())
        except ValueError:
            return None
    return None


def _is_present(value: Any) -> bool:
    """Report whether a field carries an observation, not a blank."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def _valid_text(value: Any) -> bool:
    """Report whether a value is a non-blank string."""
    return isinstance(value, str) and bool(value.strip())


def _valid_date(value: Any) -> bool:
    """Report whether a value is an ISO calendar date string."""
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _positive_decimal(value: Any) -> bool:
    """Report whether a value is a finite, strictly positive decimal."""
    if isinstance(value, bool) or not isinstance(
        value, (int, float, str, Decimal)
    ):
        return False
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return False
    return number.is_finite() and number > 0


def _alternative_satisfied(
    name: str,
    alternatives: tuple[tuple[str, ...], ...],
    fields: Mapping[str, Any],
) -> bool:
    """Report whether an alternative field supplies a required name."""
    return any(
        name in group and any(_is_present(fields.get(item)) for item in group)
        for group in alternatives
    )


def _format_errors(fields: Mapping[str, Any]) -> list[str]:
    """Check the format of every present field with a declared grammar."""
    errors: list[str] = []
    for name in sorted(_TEXT_FIELDS.intersection(fields)):
        value = fields[name]
        if _is_present(value) and not _valid_text(value):
            errors.append(f"invalid {name}: expected non-empty string")
    for name in sorted(_DATE_FIELDS.intersection(fields)):
        value = fields[name]
        if _is_present(value) and not _valid_date(value):
            errors.append(
                f"malformed {name}: expected YYYY-MM-DD calendar date"
            )
    for name in sorted(_DECIMAL_FIELDS.intersection(fields)):
        value = fields[name]
        if _is_present(value) and not _positive_decimal(value):
            errors.append(f"malformed {name}: expected positive decimal")
    if _is_present(fields.get("option_type")):
        value = fields["option_type"]
        if not _valid_text(value) or value.strip().upper() not in _OPTION_TYPES:
            errors.append("malformed option_type: expected CE, PE, CALL or PUT")
    return errors


def _isin_errors(
    instrument_class: InstrumentClass, fields: Mapping[str, Any]
) -> list[str]:
    """Report ISIN misuse; ISIN is not a universal identity field."""
    if not _is_present(fields.get("isin")):
        return []
    if instrument_class not in _ISIN_CLASSES:
        return [
            f"isin present for {instrument_class.value}: "
            "not an identity field"
        ]
    value = fields["isin"]
    if not isinstance(value, str) or not _ISIN_RE.fullmatch(
        value.strip().upper()
    ):
        return ["malformed isin: expected 12-character ISIN"]
    return []


def identity_fields(instrument_class: Any) -> tuple[str, ...]:
    """Return the class-specific identity schema, or () for an unknown."""
    resolved = _resolve_class(instrument_class)
    if resolved is None:
        return ()
    return IDENTITY_FIELDS[resolved]


def validate_identity(
    instrument_class: Any, fields: Mapping[str, Any]
) -> list[str]:
    """Return sorted, precise identity errors for one source record."""
    resolved = _resolve_class(instrument_class)
    if resolved is None:
        return [f"unknown instrument class: {instrument_class!r}"]
    if not isinstance(fields, Mapping):
        return ["identity fields must be a mapping"]
    errors: list[str] = []
    alternatives = IDENTITY_ALTERNATIVES.get(resolved, ())
    fund_basis = resolved is InstrumentClass.MUTUAL_FUND and (
        _is_present(fields.get("isin"))
        or (
            _is_present(fields.get("fund_house_id"))
            and _is_present(fields.get("scheme_id"))
        )
    )
    for name in IDENTITY_FIELDS[resolved]:
        if _is_present(fields.get(name)):
            continue
        if fund_basis and name in {"isin", "fund_house_id", "scheme_id"}:
            continue
        if _alternative_satisfied(name, alternatives, fields):
            continue
        errors.append(f"missing required field: {name}")
    errors.extend(_format_errors(fields))
    errors.extend(_isin_errors(resolved, fields))
    return sorted(errors)


def normalise_disposition(value: Any) -> FieldDisposition:
    """Normalise a disposition label, failing closed to UNKNOWN."""
    if isinstance(value, FieldDisposition):
        return value
    if isinstance(value, str):
        label = value.strip().upper().replace("-", "_").replace(" ", "_")
        try:
            return FieldDisposition(label)
        except ValueError:
            return FieldDisposition.UNKNOWN
    return FieldDisposition.UNKNOWN


def applicable_fields(instrument_class: Any) -> dict[str, FieldDisposition]:
    """Return field dispositions for a class, with no fabricated values.

    Dispositions describe admissibility only; an inapplicable field is not
    represented by a numeric zero. Source-dependent fields stay UNKNOWN
    until a provider contract supplies an observed disposition.
    """
    unknown = {name: FieldDisposition.UNKNOWN for name in ANALYTICS_FIELDS}
    resolved = _resolve_class(instrument_class)
    if resolved is None or resolved is InstrumentClass.OTHER_APPROVED:
        return unknown
    result = {
        name: FieldDisposition.NOT_APPLICABLE for name in ANALYTICS_FIELDS
    }
    result["close"] = FieldDisposition.SUPPORTED
    if resolved in _CASH_CLASSES:
        result["volume"] = FieldDisposition.SUPPORTED
    elif resolved is InstrumentClass.INDEX or resolved in _DEBT_CLASSES:
        result["volume"] = FieldDisposition.UNKNOWN
    elif resolved in _DERIVATIVE_CLASSES:
        result["volume"] = FieldDisposition.SUPPORTED
        result["open_interest"] = FieldDisposition.SUPPORTED
        if resolved in _OPTION_CLASSES:
            for name in _GREEK_FIELDS:
                result[name] = FieldDisposition.SUPPORTED
    return result
