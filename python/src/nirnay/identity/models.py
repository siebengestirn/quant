"""Universal instrument taxonomy v2 (additive over identity v1).

Canonical, broker-independent instrument identity for India + US multi-asset
coverage. See ``governance/instrument-taxonomy-v2.md`` for the specification.

Backward compatibility is exact: scopes/classes already covered by the v1
contract delegate to ``nirnay.identity.identity.derive_instrument_id`` and
produce identical identifiers (including legacy ``NSE-CASH-…``). Only new
scopes (non-legacy cash equities) and new classes (REIT, INVIT, debt, funds)
use the v2 derivation domain.

This module performs no I/O, contacts no provider or broker, claims no data
rights or entitlements, and places no orders. The shipped capability registry
is empty (default DENY). Calendar ids referenced here are names only; no
calendar is qualified for production use (see calendar qualification contract).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nirnay.identity.identity import (
    canonical_json,
    derive_instrument_id,
    identity_definition_digest,
    sha256_hex,
)

DOMAIN_SEPARATOR_V2 = b"NIRNAY-INSTRUMENT-IDENTITY-v2\x00"
CONTRACT_VERSION_V2 = "v2"

_ISIN_RE = re.compile(r"^[A-Z]{2}[0-9A-Z]{9}[0-9]$")
_CUSIP_RE = re.compile(r"^[0-9A-Z]{9}$")
_FIGI_RE = re.compile(r"^[0-9A-Z]{12}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

IDENTIFIER_SCHEMES = frozenset({"ISIN", "CUSIP", "FIGI"})
OPTION_TYPES = frozenset({"CE", "PE", "CALL", "PUT"})


class TaxonomyError(ValueError):
    """Raised when a taxonomy/identity/capability rule is violated."""


class AliasCollisionError(TaxonomyError):
    """Raised when live alias intervals would overlap ambiguously."""


class AmbiguousAliasError(TaxonomyError):
    """Raised when alias resolution finds more than one live candidate."""


class InstrumentClassV2(StrEnum):
    CASH_EQUITY = "CASH_EQUITY"
    ETF = "ETF"
    REIT = "REIT"
    INVIT = "INVIT"
    INDEX = "INDEX"
    EQUITY_FUTURE = "EQUITY_FUTURE"
    EQUITY_OPTION = "EQUITY_OPTION"
    CURRENCY_FUTURE = "CURRENCY_FUTURE"
    CURRENCY_OPTION = "CURRENCY_OPTION"
    COMMODITY_FUTURE = "COMMODITY_FUTURE"
    COMMODITY_OPTION = "COMMODITY_OPTION"
    DEBT_GOVERNMENT = "DEBT_GOVERNMENT"
    DEBT_CORPORATE = "DEBT_CORPORATE"
    MUTUAL_FUND = "MUTUAL_FUND"
    OTHER_APPROVED = "OTHER_APPROVED"


V1_CLASSES = frozenset(
    {
        "CASH_EQUITY",
        "ETF",
        "INDEX",
        "EQUITY_FUTURE",
        "EQUITY_OPTION",
        "CURRENCY_FUTURE",
        "CURRENCY_OPTION",
        "COMMODITY_FUTURE",
        "COMMODITY_OPTION",
        "OTHER_APPROVED",
    }
)


@dataclass(frozen=True)
class Segment:
    code: str
    calendar_id: str
    instrument_classes: frozenset[str]


@dataclass(frozen=True)
class Venue:
    code: str
    mic: str
    jurisdiction: str
    timezone: str
    segments: tuple[Segment, ...]

    def segment(self, code: str) -> Segment:
        for seg in self.segments:
            if seg.code == code:
                return seg
        raise TaxonomyError(f"unknown segment {code!r} for venue {self.code}")


def _seg(code: str, calendar_id: str, classes: tuple[str, ...]) -> Segment:
    return Segment(code, calendar_id, frozenset(classes))


# Registry immutability: the venue registry is an immutable mapping of frozen Venue/Segment
# objects. Callers cannot add/remove/replace venues at runtime; a new registry
# version is a code/schema change, not in-process mutation.
_VENUES: dict[str, Venue] = {
    "NSE": Venue(
        "NSE", "XNSE", "IN", "Asia/Kolkata",
        (
            _seg("NSE_EQ", "nse:equity", ("CASH_EQUITY", "ETF", "REIT", "INVIT", "INDEX")),
            _seg("NSE_FO", "nse:derivatives", ("EQUITY_FUTURE", "EQUITY_OPTION")),
            _seg("NSE_CD", "nse:currency", ("CURRENCY_FUTURE", "CURRENCY_OPTION")),
            _seg("NSE_INDEX", "nse:index", ("INDEX",)),
            _seg("NSE_GSEC", "nse:gsec", ("DEBT_GOVERNMENT", "DEBT_CORPORATE")),
            _seg("NSE_FUND", "nse:fund", ("MUTUAL_FUND",)),
        ),
    ),
    "BSE": Venue(
        "BSE", "XBOM", "IN", "Asia/Kolkata",
        (
            _seg("BSE_EQ", "bse:equity", ("CASH_EQUITY", "ETF", "REIT", "INVIT", "INDEX")),
            _seg("BSE_FO", "bse:derivatives", ("EQUITY_FUTURE", "EQUITY_OPTION")),
            _seg("BSE_GSEC", "bse:gsec", ("DEBT_GOVERNMENT", "DEBT_CORPORATE")),
        ),
    ),
    "MCX": Venue(
        # MIC registry validation: ISO 10383 MIC for Multi Commodity Exchange of India is XIMC
        # (XMCE is an expired Spanish market in the same dataset).
        "MCX", "XIMC", "IN", "Asia/Kolkata",
        (_seg("MCX_COM", "mcx:commodity", ("COMMODITY_FUTURE", "COMMODITY_OPTION")),),
    ),
    "NCDEX": Venue(
        "NCDEX", "XNCD", "IN", "Asia/Kolkata",
        (_seg("NCDEX_AGRI", "ncdex:commodity", ("COMMODITY_FUTURE", "COMMODITY_OPTION")),),
    ),
    "NYSE": Venue(
        "NYSE", "XNYS", "US", "America/New_York",
        (
            _seg("NYSE_EQ", "us:nyse-equity", ("CASH_EQUITY", "ETF", "REIT")),
            _seg("NYSE_DEBT", "us:nyse-debt", ("DEBT_GOVERNMENT", "DEBT_CORPORATE")),
        ),
    ),
    "NASDAQ": Venue(
        "NASDAQ", "XNAS", "US", "America/New_York",
        (
            _seg("NASDAQ_EQ", "us:nasdaq-equity", ("CASH_EQUITY", "ETF", "REIT")),
            _seg("NASDAQ_DEBT", "us:nasdaq-debt", ("DEBT_CORPORATE",)),
        ),
    ),
    "ARCA": Venue(
        # MIC registry validation: NYSE Arca MIC is ARCX (ISO 10383); XASE is NYSE American.
        "ARCA", "ARCX", "US", "America/New_York",
        (_seg("ARCA_EQ", "us:arca-equity", ("ETF",)),),
    ),
    "AMEX": Venue(
        "AMEX", "XASE", "US", "America/New_York",
        (_seg("AMEX_EQ", "us:amex-equity", ("CASH_EQUITY", "ETF")),),
    ),
    "CME": Venue(
        "CME", "XCME", "US", "America/Chicago",
        (
            _seg(
                "CME_FUT",
                "us:cme-futures",
                ("EQUITY_FUTURE", "COMMODITY_FUTURE", "CURRENCY_FUTURE"),
            ),
            _seg(
                "CME_OPT",
                "us:cme-options",
                ("EQUITY_OPTION", "COMMODITY_OPTION", "CURRENCY_OPTION"),
            ),
        ),
    ),
    # Pseudo-venues for non-exchange-traded fund units (no MIC).
    "FUND_IN": Venue(
        "FUND_IN", "NONE", "IN", "Asia/Kolkata",
        (_seg("MF_IN", "fund:in", ("MUTUAL_FUND",)),),
    ),
    "FUND_US": Venue(
        "FUND_US", "NONE", "US", "America/New_York",
        (_seg("MF_US", "fund:us", ("MUTUAL_FUND",)),),
    ),
}

VENUES: Mapping[str, Venue] = MappingProxyType(_VENUES)


def venue_registry_document() -> dict[str, Any]:
    """Return the venue registry as a schema-shaped document."""
    return {
        "schema_version": 1,
        "venues": [
            {
                "code": v.code,
                "mic": v.mic,
                "jurisdiction": v.jurisdiction,
                "timezone": v.timezone,
                "segments": [
                    {
                        "code": s.code,
                        "calendar_id": s.calendar_id,
                        "instrument_classes": sorted(s.instrument_classes),
                    }
                    for s in v.segments
                ],
            }
            for v in VENUES.values()
        ],
    }


def _resolve_class(value: Any) -> InstrumentClassV2:
    if isinstance(value, InstrumentClassV2):
        return value
    if isinstance(value, str):
        try:
            return InstrumentClassV2(value)
        except ValueError:
            pass
    raise TaxonomyError(f"unknown instrument class: {value!r}")


def _token(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaxonomyError(f"{field_name} must be a non-empty string")
    return value.strip()


def _valid_date(value: Any) -> bool:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _positive_decimal(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return False
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return False
    return number.is_finite() and number > 0


# Identity fields used only on the v2 derivation path.
# Rule immutability: canonical derivation rules are immutable at runtime. Rule changes
# are versioned code/schema changes, never in-process mutation.
V2_IDENTITY_FIELDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "CASH_EQUITY": ("identifier_scheme", "identifier_value", "series"),
        "REIT": ("isin", "series"),
        "INVIT": ("isin", "series"),
        "DEBT_GOVERNMENT": ("isin", "series"),
        "DEBT_CORPORATE": ("isin", "series"),
        "MUTUAL_FUND": ("plan", "option"),
    }
)


def _normalize_v2_fields(instrument_class: str, fields: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(fields, Mapping):
        raise TaxonomyError("fields must be an object")
    allowed = set(V2_IDENTITY_FIELDS[instrument_class])
    if instrument_class == "MUTUAL_FUND":
        # ISIN is optional for funds; scheme identity is an alternative.
        allowed |= {"isin", "fund_house_id", "scheme_id"}
    unknown = set(fields) - allowed
    if unknown:
        raise TaxonomyError(f"unknown v2 identity fields for {instrument_class}: {sorted(unknown)}")
    normalized: dict[str, str] = {}
    for name in sorted(set(fields) & allowed):
        value = fields[name]
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        normalized[name] = _token(value, name) if not isinstance(value, str) else value.strip()
    required = set(V2_IDENTITY_FIELDS[instrument_class])
    if instrument_class == "MUTUAL_FUND":
        # Mutual fund identity basis: ISIN alone, or AMC/scheme pair alone.
        # Both bases together are a conflicting combination and are rejected
        # so equivalent inputs cannot derive different ids.
        if "isin" in normalized and (
            "fund_house_id" in normalized or "scheme_id" in normalized
        ):
            raise TaxonomyError(
                "conflicting mutual-fund identity basis: isin with fund_house_id/scheme_id"
            )
        has_scheme = "isin" in normalized or (
            "fund_house_id" in normalized and "scheme_id" in normalized
        )
        if not has_scheme:
            raise TaxonomyError(
                "missing required field: isin or (fund_house_id + scheme_id)"
            )
        required = {"plan", "option"}
        for enum_field, vocabulary in (
            ("plan", {"DIRECT", "REGULAR"}),
            ("option", {"GROWTH", "IDCW"}),
        ):
            raw = normalized.get(enum_field)
            if raw is not None:
                normalized[enum_field] = raw.upper()
                if normalized[enum_field] not in vocabulary:
                    raise TaxonomyError(
                        f"unknown mutual-fund {enum_field}: {raw!r} (expected {sorted(vocabulary)})"
                    )
    missing = sorted(required - set(normalized))
    if missing:
        raise TaxonomyError(f"missing required field: {missing[0]}")
    scheme = normalized.get("identifier_scheme")
    if scheme is not None:
        scheme = scheme.upper()
        normalized["identifier_scheme"] = scheme
        value = normalized.get("identifier_value", "").upper()
        normalized["identifier_value"] = value
        if scheme not in IDENTIFIER_SCHEMES:
            raise TaxonomyError(f"unknown identifier_scheme: {scheme!r}")
        pattern = {"ISIN": _ISIN_RE, "CUSIP": _CUSIP_RE, "FIGI": _FIGI_RE}[scheme]
        if not pattern.fullmatch(value):
            raise TaxonomyError(f"malformed {scheme} identifier_value")
    if "isin" in normalized:
        normalized["isin"] = normalized["isin"].upper()
        if not _ISIN_RE.fullmatch(normalized["isin"]):
            raise TaxonomyError("malformed ISIN identifier")
    return normalized


# --- Identifier-standard validation --------------------------------
# Derivation enforces identifier *shape* only. Admission-grade validation
# (check digits) lives here and in validate_identity_record; synthetic XX
# fixture identifiers are shape-valid test material, not admission evidence.


def _isin_check_digit(body11: str) -> int:
    digits: list[int] = []
    for char in body11:
        if char.isdigit():
            digits.append(int(char))
        else:
            value = ord(char) - ord("A") + 10
            digits.append(value // 10)
            digits.append(value % 10)
    total = 0
    # Double every second digit counting from the right of the body.
    for index, digit in enumerate(reversed(digits)):
        doubled = digit * 2 if index % 2 == 0 else digit
        total += doubled // 10 + doubled % 10
    return (10 - total % 10) % 10


def _cusip_check_digit(body8: str) -> int:
    values: dict[str, int] = {str(i): i for i in range(10)}
    for offset in range(26):
        values[chr(ord("A") + offset)] = 10 + offset
    values.update({"*": 36, "@": 37, "#": 38})
    total = 0
    for index, char in enumerate(body8):
        value = values.get(char)
        if value is None:
            raise TaxonomyError(f"invalid CUSIP character: {char!r}")
        if index % 2 == 1:
            value *= 2
        total += value // 10 + value % 10
    return (10 - total % 10) % 10


def validate_identifier(scheme: Any, value: Any) -> list[str]:
    """Standard-specific identifier validation; sorted errors (empty = valid)."""
    if not isinstance(scheme, str):
        return ["identifier scheme must be a string"]
    scheme = scheme.strip().upper()
    if scheme not in IDENTIFIER_SCHEMES and scheme not in {"CIK"}:
        return [f"unsupported identifier scheme: {scheme!r}"]
    if not isinstance(value, str) or not value.strip():
        return ["identifier value must be a non-empty string"]
    candidate = value.strip().upper()
    if scheme == "ISIN":
        if not _ISIN_RE.fullmatch(candidate):
            return ["malformed ISIN: expected 12-character ISIN"]
        if _isin_check_digit(candidate[:11]) != int(candidate[11]):
            return ["ISIN check digit mismatch"]
        return []
    if scheme == "CUSIP":
        if not _CUSIP_RE.fullmatch(candidate):
            return ["malformed CUSIP: expected 9-character CUSIP"]
        if not candidate[8].isdigit():
            return ["CUSIP check digit mismatch"]
        try:
            expected = _cusip_check_digit(candidate[:8])
        except TaxonomyError as exc:
            return [str(exc)]
        if expected != int(candidate[8]):
            return ["CUSIP check digit mismatch"]
        return []
    if scheme == "FIGI":
        # Format/namespace only (12 chars, alphanumeric). No FIGI check-digit
        # claim is made here; see spec s2.1 layering note.
        if not _FIGI_RE.fullmatch(candidate):
            return ["malformed FIGI: expected 12-character FIGI"]
        return []
    # CIK: 1-10 digit SEC identifier, no check digit.
    if not candidate.isdigit() or len(candidate) > 10:
        return ["malformed CIK: expected 1-10 digit identifier"]
    return []


def _is_legacy_cash(instrument_class: str, venue: str, segment: str) -> bool:
    return instrument_class == "CASH_EQUITY" and venue == "NSE" and segment == "NSE_EQ"


def derive_instrument_id_v2(
    instrument_class: Any, venue_code: Any, segment_code: Any, fields: Mapping[str, Any]
) -> str:
    """Derive a canonical instrument id under v2 dispatch (see spec §2)."""
    cls = _resolve_class(instrument_class).value
    venue_code = _token(venue_code, "venue")
    segment_code = _token(segment_code, "segment")
    venue = VENUES.get(venue_code)
    if venue is None:
        raise TaxonomyError(f"unknown venue: {venue_code!r}")
    segment = venue.segment(segment_code)
    if cls not in segment.instrument_classes:
        raise TaxonomyError(
            f"instrument class {cls} is not defined for segment {venue_code}/{segment_code}"
        )
    if cls in V1_CLASSES and not (
        cls == "CASH_EQUITY" and not _is_legacy_cash(cls, venue_code, segment_code)
    ):
        # Exact legacy derivation (covers legacy cash + all v1 generic scopes).
        return derive_instrument_id(cls, venue_code, segment_code, fields)
    normalized = _normalize_v2_fields(cls, fields)
    definition = {
        "exchange": venue_code,
        "fields": normalized,
        "identity_schema_version": CONTRACT_VERSION_V2,
        "instrument_class": cls,
        "segment": segment_code,
    }
    digest = sha256_hex(DOMAIN_SEPARATOR_V2 + canonical_json(definition))
    return f"NIRNAY-{cls}-{digest[:32]}"


def validate_identity_record(record: Any) -> list[str]:
    """Canonical identity-record validator with schema parity.

    Enforces document shape, venue/segment/class/jurisdiction consistency,
    class-specific identity fields (via derivation), identifier standards
    (check digits via :func:`validate_identifier`), and canonical-id match
    when present. Returns sorted errors; empty means valid.

    This is the canonical v2 record validator: it mirrors every required
    top-level field of ``instrument-identity-v2.schema.json`` (including
    ``exchange``, ``jurisdiction`` and ``identity_schema_version``), so a
    document violating the schema cannot pass here. Registry schema validation.
    """
    if not isinstance(record, Mapping):
        return ["identity record must be an object"]
    errors: list[str] = []
    required = (
        "instrument_class",
        "venue",
        "exchange",
        "segment",
        "jurisdiction",
        "identity_schema_version",
        "fields",
    )
    allowed = set(required) | {"canonical_instrument_id", "identity_definition_digest"}
    for name in sorted(set(record) - allowed):
        errors.append(f"unexpected top-level field: {name}")
    for name in required:
        if name not in record:
            errors.append(f"missing required field: {name}")
    if errors:
        return sorted(errors)
    if record.get("identity_schema_version") != "v2":
        errors.append("identity_schema_version must be 'v2' for canonical v2 records")
    if record.get("exchange") != record.get("venue"):
        errors.append("exchange must equal venue for canonical v2 records")
    cls_value = record.get("instrument_class")
    venue_code = record.get("venue")
    segment_code = record.get("segment")
    fields = record.get("fields")
    if not isinstance(fields, Mapping):
        return ["identity record fields must be an object"]
    try:
        cls = _resolve_class(cls_value).value
    except TaxonomyError as exc:
        return [str(exc)]
    venue = VENUES.get(venue_code) if isinstance(venue_code, str) else None
    if venue is None:
        return [f"unknown venue: {venue_code!r}"]
    if "jurisdiction" in record and record["jurisdiction"] != venue.jurisdiction:
        errors.append(
            f"jurisdiction {record['jurisdiction']!r} disagrees with venue "
            f"{venue_code} jurisdiction {venue.jurisdiction!r}"
        )
    try:
        derived = derive_instrument_id_v2(cls, venue_code, segment_code, fields)
    except TaxonomyError as exc:
        return sorted([*errors, str(exc)])
    # Identifier-standard check digits (admission-grade layer).
    scheme = fields.get("identifier_scheme")
    if scheme is not None and fields.get("identifier_value") is not None:
        errors.extend(validate_identifier(scheme, fields["identifier_value"]))
    if fields.get("isin") is not None:
        errors.extend(f"isin: {e}" for e in validate_identifier("ISIN", fields["isin"]))
    expected = record.get("canonical_instrument_id")
    if expected is not None and expected != derived:
        errors.append(f"canonical_instrument_id mismatch: record={expected!r} derived={derived!r}")
    if "identity_definition_digest" in record:
        if cls in V1_CLASSES:
            expected_digest = identity_definition_digest(cls, venue_code, segment_code, fields)
        else:
            definition = {
                "exchange": venue_code,
                "fields": _normalize_v2_fields(cls, fields),
                "identity_schema_version": CONTRACT_VERSION_V2,
                "instrument_class": cls,
                "segment": segment_code,
            }
            expected_digest = sha256_hex(DOMAIN_SEPARATOR_V2 + canonical_json(definition))
        if record["identity_definition_digest"] != expected_digest:
            errors.append(
                "identity_definition_digest mismatch: definition bytes do not match"
            )
    return sorted(errors)


@dataclass(frozen=True)
class ContractValidation:
    """Structured contract-field outcome.

    status: VALID (complete + well-formed), INCOMPLETE (required fields
    missing, nothing supplied is malformed), INVALID (supplied data breaks
    a rule; INVALID takes precedence over INCOMPLETE when both occur).
    ``missing`` lists required-but-absent fields; ``errors`` lists malformed
    supplied fields. No defaults are fabricated for missing terms.
    """

    status: str
    missing: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "VALID"


ISO4217_CODES = frozenset({
    "AED", "AUD", "BDT", "BRL", "CAD", "CHF", "CLP", "CNY", "COP", "CZK",
    "DKK", "EGP", "EUR", "GBP", "HKD", "HUF", "IDR", "ILS", "INR", "JPY",
    "KES", "KRW", "MXN", "MYR", "NGN", "NOK", "NZD", "PHP", "PKR", "PLN",
    "SEK", "SGD", "THB", "TRY", "TWD", "USD", "VND", "ZAR",
})
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _currency_valid(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value == value.strip()
        and bool(_CURRENCY_RE.fullmatch(value))
        and value in ISO4217_CODES
    )


def _required_contract_fields(cls: str, fields: Mapping[str, Any]) -> set[str]:
    required: set[str] = set()
    if cls.endswith("_FUTURE") or cls.endswith("_OPTION"):
        required |= {"expiry", "multiplier", "lot_size", "tick_size", "settlement_type"}
    if cls.endswith("_OPTION"):
        required |= {"strike", "exercise_style", "settlement_style"}
        style = str(fields.get("settlement_style") or "").strip().upper()
        stype = str(fields.get("settlement_type") or "").strip().upper()
        if style == "PHYSICAL" or stype == "PHYSICAL":
            required.add("deliverable")
    if cls in {"COMMODITY_FUTURE", "COMMODITY_OPTION"}:
        required.add("delivery_mode")
        mode = str(fields.get("delivery_mode") or "").strip().upper()
        if mode == "PHYSICAL":
            required |= {"delivery_unit", "delivery_centre"}
    if cls in {"DEBT_GOVERNMENT", "DEBT_CORPORATE"}:
        required |= {"maturity_date", "face_value", "currency", "day_count"}
        coupon = fields.get("coupon_rate")
        try:
            positive = coupon is not None and Decimal(str(coupon)) > 0
        except (InvalidOperation, ValueError):
            positive = False
        if positive:
            required.add("coupon_frequency")
    if cls == "MUTUAL_FUND":
        required |= {"nav_currency", "cutoff_time"}
    if cls in {"CASH_EQUITY", "ETF", "REIT", "INVIT"}:
        required |= {"quote_currency", "lot_size", "tick_size"}
    if cls == "INDEX":
        required.add("currency")
    if cls == "OTHER_APPROVED":
        required.add("contract_schema_version")
    if cls in {"DEBT_GOVERNMENT", "DEBT_CORPORATE"}:
        required |= {"issuer_ref", "coupon_rate"}
    return required


def validate_contract_fields(instrument_class: Any, fields: Mapping[str, Any]) -> ContractValidation:
    """Validate definition (non-identity) contract fields.

    Returns ContractValidation distinguishing VALID / INCOMPLETE / INVALID.
    Missing required terms are INCOMPLETE, never silently valid.
    """
    try:
        cls = _resolve_class(instrument_class).value
    except TaxonomyError as exc:
        return ContractValidation("INVALID", (), (str(exc),))
    if not isinstance(fields, Mapping):
        return ContractValidation("INVALID", (), ("contract fields must be a mapping",))
    errors: list[str] = []

    def require_decimal(name: str) -> None:
        if name in fields and fields[name] is not None and not _positive_decimal(fields[name]):
            errors.append(f"malformed {name}: expected positive decimal")

    def require_enum(name: str, values: frozenset[str]) -> None:
        value = fields.get(name)
        if value is not None and (not isinstance(value, str) or value.strip().upper() not in values):
            errors.append(f"malformed {name}: expected one of {sorted(values)}")

    def require_date(name: str) -> None:
        if name in fields and fields[name] is not None and not _valid_date(fields[name]):
            errors.append(f"malformed {name}: expected YYYY-MM-DD calendar date")

    if cls.endswith("_FUTURE") or cls.endswith("_OPTION"):
        require_date("expiry")
        for name in ("multiplier", "lot_size", "tick_size"):
            require_decimal(name)
        require_enum("settlement_type", frozenset({"CASH", "PHYSICAL"}))
    if cls.endswith("_OPTION"):
        require_decimal("strike")
        require_enum("exercise_style", frozenset({"AMERICAN", "EUROPEAN"}))
        require_enum("settlement_style", frozenset({"CASH", "PHYSICAL"}))
    if cls in {"COMMODITY_FUTURE", "COMMODITY_OPTION"}:
        require_enum("delivery_mode", frozenset({"PHYSICAL", "CASH", "NONE"}))
    if cls in {"DEBT_GOVERNMENT", "DEBT_CORPORATE"}:
        require_date("maturity_date")
        require_date("issue_date")
        require_decimal("face_value")
        coupon = fields.get("coupon_rate")
        if coupon is not None:
            try:
                rate = Decimal(str(coupon))
                if not rate.is_finite() or rate < 0:
                    errors.append("malformed coupon_rate: expected finite decimal >= 0")
            except (InvalidOperation, ValueError):
                errors.append("malformed coupon_rate: expected finite decimal >= 0")
        require_enum(
            "coupon_frequency", frozenset({"ANNUAL", "SEMIANNUAL", "QUARTERLY", "MONTHLY"})
        )
        require_enum(
            "day_count", frozenset({"ACT_ACT", "ACT_365", "ACT_360", "THIRTY_360"})
        )
        currency = fields.get("currency")
        if currency is not None and not _currency_valid(currency):
            errors.append("malformed currency: expected canonical ISO 4217 code")
        if _valid_date(fields.get("issue_date")) and _valid_date(fields.get("maturity_date")):
            if date.fromisoformat(fields["maturity_date"]) <= date.fromisoformat(
                fields["issue_date"]
            ):
                errors.append("malformed maturity_date: must be after issue_date")
    if cls == "MUTUAL_FUND":
        currency = fields.get("nav_currency")
        if currency is not None and not _currency_valid(currency):
            errors.append("malformed nav_currency: expected canonical ISO 4217 code")
        cutoff = fields.get("cutoff_time")
        if cutoff is not None and (not isinstance(cutoff, str) or not _TIME_RE.fullmatch(cutoff)):
            errors.append("malformed cutoff_time: expected HH:MM")

    if cls in {"CASH_EQUITY", "ETF", "REIT", "INVIT"}:
        require_decimal("lot_size")
        require_decimal("tick_size")
        quote = fields.get("quote_currency")
        if quote is not None and not _currency_valid(quote):
            errors.append("malformed quote_currency: expected canonical ISO 4217 code")
    if cls == "INDEX":
        index_currency = fields.get("currency")
        if index_currency is not None and not _currency_valid(index_currency):
            errors.append("malformed currency: expected canonical ISO 4217 code")
    if cls == "OTHER_APPROVED":
        schema_version = fields.get("contract_schema_version")
        if schema_version is not None and not (
            isinstance(schema_version, str) and schema_version.strip()
        ):
            errors.append("malformed contract_schema_version: expected non-empty string")
    if cls in {"DEBT_GOVERNMENT", "DEBT_CORPORATE"}:
        issuer = fields.get("issuer_ref")
        if issuer is not None and not (isinstance(issuer, str) and issuer.strip()):
            errors.append("malformed issuer_ref: expected non-empty string")

    required = _required_contract_fields(cls, fields)
    missing = tuple(
        sorted(
            name
            for name in required
            if fields.get(name) is None
            or (isinstance(fields.get(name), str) and not fields.get(name).strip())
        )
    )
    sorted_errors = tuple(sorted(errors))
    if sorted_errors:
        return ContractValidation("INVALID", missing, sorted_errors)
    if missing:
        return ContractValidation("INCOMPLETE", missing, ())
    return ContractValidation("VALID", (), ())


# --- Effective-dated aliases -------------------------------------------------

ALIAS_SCHEMES = frozenset(
    {"EXCHANGE_SYMBOL", "PROVIDER_TOKEN", "BROKER_TOKEN", "ISIN", "CUSIP", "FIGI", "CIK"}
)
ALIAS_STATUSES = frozenset({"ACTIVE", "SUSPENDED", "SUPERSEDED", "RETIRED"})


@dataclass(frozen=True)
class InstrumentAlias:
    instrument_id: str
    scheme: str
    value: str
    venue: str | None
    valid_from: str | None
    valid_to: str | None
    known_from_ns: int
    known_to_ns: int | None
    source_ref: str
    source_digest: str
    status: str = "ACTIVE"

    def validate(self) -> None:
        if self.scheme not in ALIAS_SCHEMES:
            raise TaxonomyError(f"unknown alias scheme: {self.scheme!r}")
        if self.status not in ALIAS_STATUSES:
            raise TaxonomyError(f"unknown alias status: {self.status!r}")
        if not isinstance(self.instrument_id, str) or not self.instrument_id.strip():
            raise TaxonomyError("instrument_id must be a non-empty string")
        if not isinstance(self.value, str) or not self.value.strip():
            raise TaxonomyError("alias value must be a non-empty string")
        # Alias scheme validation: value must satisfy its declared scheme standard.
        if self.scheme in {"ISIN", "CUSIP", "FIGI", "CIK"}:
            id_errors = validate_identifier(self.scheme, self.value)
            if id_errors:
                raise TaxonomyError(
                    f"alias value invalid for scheme {self.scheme}: {id_errors}"
                )
        elif self.scheme in {"EXCHANGE_SYMBOL", "PROVIDER_TOKEN", "BROKER_TOKEN"}:
            if any(ch.isspace() for ch in self.value) or not all(
                33 <= ord(ch) <= 126 for ch in self.value
            ):
                raise TaxonomyError(
                    f"alias value invalid for scheme {self.scheme}: "
                    "expected non-whitespace printable token"
                )
        if self.venue is not None and self.venue not in VENUES:
            raise TaxonomyError(f"unknown alias venue: {self.venue!r}")
        for name in ("valid_from", "valid_to"):
            value = getattr(self, name)
            if value is not None and not _valid_date(value):
                raise TaxonomyError(f"malformed {name}: expected YYYY-MM-DD or null")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise TaxonomyError("valid_to precedes valid_from")
        if type(self.known_from_ns) is not int or self.known_from_ns <= 0:
            raise TaxonomyError("known_from_ns must be a positive integer")
        if self.known_to_ns is not None and (
            type(self.known_to_ns) is not int or self.known_to_ns <= self.known_from_ns
        ):
            raise TaxonomyError("known_to_ns must be after known_from_ns")
        if not _SHA256_RE.fullmatch(self.source_digest or ""):
            raise TaxonomyError("source_digest must be a SHA-256 digest")
        if not isinstance(self.source_ref, str) or not self.source_ref.strip():
            raise TaxonomyError("source_ref must be a non-empty string")

    def _valid_on(self, day: str) -> bool:
        if self.valid_from is not None and day < self.valid_from:
            return False
        return not (self.valid_to is not None and day > self.valid_to)

    def _known_at(self, known_at_ns: int) -> bool:
        if known_at_ns < self.known_from_ns:
            return False
        return self.known_to_ns is None or known_at_ns < self.known_to_ns

    def overlaps_live(self, other: InstrumentAlias) -> bool:
        if self.status != "ACTIVE" or other.status != "ACTIVE":
            return False
        if (self.scheme, self.value) != (other.scheme, other.value):
            return False
        if self.venue is not None and other.venue is not None and self.venue != other.venue:
            return False
        valid_overlap = not (
            (self.valid_to is not None and other.valid_from is not None and self.valid_to < other.valid_from)
            or (other.valid_to is not None and self.valid_from is not None and other.valid_to < self.valid_from)
        )
        known_overlap = not (
            (self.known_to_ns is not None and self.known_to_ns <= other.known_from_ns)
            or (other.known_to_ns is not None and other.known_to_ns <= self.known_from_ns)
        )
        return valid_overlap and known_overlap


class AliasRegistry:
    """Append-only bitemporal alias registry.

    Records are never mutated or deleted. A correction is a new ACTIVE
    record plus an append-only closure fact closing the previous record's
    knowledge interval at the correction instant. Historical queries
    (``known_at_ns`` before the correction) still resolve the old mapping;
    queries at/after the correction resolve the new one. Market-validity
    intervals are independent of knowledge intervals.
    """

    def __init__(self) -> None:
        self._aliases: list[InstrumentAlias] = []
        # (closed alias, correction known_from_ns, corrected alias)
        self._closures: list[tuple[InstrumentAlias, int, InstrumentAlias]] = []

    def _effective_known_to(self, alias: InstrumentAlias) -> int | None:
        effective = alias.known_to_ns
        for closed, correction_ns, _corrected in self._closures:
            if closed == alias and (effective is None or correction_ns < effective):
                effective = correction_ns
        return effective

    def _known_at_effective(self, alias: InstrumentAlias, known_at_ns: int) -> bool:
        if known_at_ns < alias.known_from_ns:
            return False
        effective_to = self._effective_known_to(alias)
        return effective_to is None or known_at_ns < effective_to

    def _live_overlap(self, a: InstrumentAlias, b: InstrumentAlias) -> bool:
        if a.status != "ACTIVE" or b.status != "ACTIVE":
            return False
        if (a.scheme, a.value) != (b.scheme, b.value):
            return False
        if a.venue is not None and b.venue is not None and a.venue != b.venue:
            return False
        valid_overlap = not (
            (a.valid_to is not None and b.valid_from is not None and a.valid_to < b.valid_from)
            or (b.valid_to is not None and a.valid_from is not None and b.valid_to < a.valid_from)
        )
        a_to = self._effective_known_to(a)
        b_to = self._effective_known_to(b)
        known_overlap = not (
            (a_to is not None and a_to <= b.known_from_ns)
            or (b_to is not None and b_to <= a.known_from_ns)
        )
        return valid_overlap and known_overlap

    @staticmethod
    def _normalize(alias: InstrumentAlias) -> InstrumentAlias:
        if alias.scheme in {"ISIN", "CUSIP", "FIGI", "CIK"}:
            return replace(alias, value=alias.value.strip().upper())
        return alias

    def register(self, alias: InstrumentAlias) -> InstrumentAlias:
        alias = self._normalize(alias)
        alias.validate()
        for existing in self._aliases:
            if self._live_overlap(existing, alias):
                raise AliasCollisionError(
                    f"live alias collision for {alias.scheme}={alias.value!r} "
                    f"venue={alias.venue!r}: overlaps {existing.instrument_id}"
                )
        self._aliases.append(alias)
        return alias

    def register_correction(
        self, previous: InstrumentAlias, corrected: InstrumentAlias
    ) -> InstrumentAlias:
        """Append a correcting alias and close ``previous`` at its known_from.

        ``previous`` must already be registered (exact record). ``corrected``
        must be ACTIVE, share scheme/value scope with ``previous`` (venue may
        narrow/widen only via a compatible scope), and its knowledge interval
        must start at/after ``previous.known_from_ns``. The previous record is
        preserved verbatim; only the append-only closure list changes.
        """
        previous = self._normalize(previous)
        corrected = self._normalize(corrected)
        previous.validate()
        corrected.validate()
        if previous not in self._aliases:
            raise TaxonomyError("correction previous alias is not registered")
        # Correction scope: ordinary correction applies only to the current ACTIVE
        # head with an open knowledge interval. Historical repair of
        # superseded/retired records needs a distinct audited operation.
        if previous.status != "ACTIVE":
            raise TaxonomyError("correction previous alias must be ACTIVE")
        if self._effective_known_to(previous) is not None:
            raise TaxonomyError("previous alias knowledge interval is already closed")
        later_heads = [
            a
            for a in self._aliases
            if a is not previous
            and a.status == "ACTIVE"
            and a.scheme == previous.scheme
            and a.value == previous.value
            and (a.venue is None or previous.venue is None or a.venue == previous.venue)
            and a.known_from_ns > previous.known_from_ns
            and self._effective_known_to(a) is None
        ]
        if later_heads:
            raise TaxonomyError("previous alias is not the current ACTIVE head for its scope")
        if corrected.status != "ACTIVE":
            raise TaxonomyError("corrected alias must be ACTIVE (new knowledge version)")
        if (corrected.scheme, corrected.value) != (previous.scheme, previous.value):
            raise TaxonomyError("corrected alias must keep the same scheme/value scope")
        if corrected.known_from_ns <= previous.known_from_ns:
            raise TaxonomyError("correction must know from after the previous record")
        if any(closed == previous for closed, _ns, _c in self._closures):
            raise TaxonomyError("previous alias is already closed by a correction")
        for existing in self._aliases:
            if existing == previous:
                continue
            if self._live_overlap(existing, corrected):
                raise AliasCollisionError(
                    f"live alias collision for {corrected.scheme}={corrected.value!r} "
                    f"venue={corrected.venue!r}: overlaps {existing.instrument_id}"
                )
        self._aliases.append(corrected)
        self._closures.append((previous, corrected.known_from_ns, corrected))
        return corrected

    def corrections(self) -> tuple[tuple[InstrumentAlias, int, InstrumentAlias], ...]:
        return tuple(self._closures)

    def resolve(
        self, scheme: str, value: str, venue: str | None, valid_on: str, known_at_ns: int
    ) -> InstrumentAlias | None:
        if scheme not in ALIAS_SCHEMES:
            raise TaxonomyError(f"unknown alias scheme: {scheme!r}")
        if not _valid_date(valid_on):
            raise TaxonomyError("valid_on must be YYYY-MM-DD")
        if type(known_at_ns) is not int or known_at_ns <= 0:
            raise TaxonomyError("known_at_ns must be a positive integer")
        matches = [
            a
            for a in self._aliases
            if a.scheme == scheme
            and a.value == value
            and (a.venue is None or venue is None or a.venue == venue)
            and a.status == "ACTIVE"
            and a._valid_on(valid_on)
            and self._known_at_effective(a, known_at_ns)
        ]
        if len(matches) > 1:
            raise AmbiguousAliasError(
                f"ambiguous alias {scheme}={value!r}: {[m.instrument_id for m in matches]}"
            )
        return matches[0] if matches else None

    def aliases_for(self, instrument_id: str) -> tuple[InstrumentAlias, ...]:
        return tuple(a for a in self._aliases if a.instrument_id == instrument_id)


# --- Capability registry (declarative, default DENY) --------------------------

CAPABILITY_OPERATIONS = frozenset(
    {
        "DISCOVER", "HISTORY_RETRIEVAL", "CAPTURE", "STORE", "REPLAY",
        "RESEARCH", "BACKTEST", "PAPER", "ORDER_ENTRY", "MODIFY", "CANCEL", "RECONCILE",
    }
)
CAPABILITY_STATES = (
    "DISCOVERED", "SPECIFIED", "RIGHTS_APPROVED", "ENTITLED", "NORMALIZED",
    "RESEARCH_QUALIFIED", "BACKTEST_QUALIFIED", "PAPER_QUALIFIED", "LIVE_QUALIFIED",
    "BLOCKED", "DEGRADED", "EXPIRED", "REVOKED", "RETIRED",
)
_STATE_RANK: Mapping[str, int] = MappingProxyType(
    {name: i for i, name in enumerate(CAPABILITY_STATES[:9])}
)
_MINIMUM_STATE: Mapping[str, str] = MappingProxyType({
    "DISCOVER": "DISCOVERED",
    "HISTORY_RETRIEVAL": "RESEARCH_QUALIFIED",
    "CAPTURE": "RESEARCH_QUALIFIED",
    "STORE": "RESEARCH_QUALIFIED",
    "REPLAY": "RESEARCH_QUALIFIED",
    "RESEARCH": "RESEARCH_QUALIFIED",
    "BACKTEST": "BACKTEST_QUALIFIED",
    "PAPER": "PAPER_QUALIFIED",
    "ORDER_ENTRY": "LIVE_QUALIFIED",
    "MODIFY": "LIVE_QUALIFIED",
    "CANCEL": "LIVE_QUALIFIED",
    "RECONCILE": "LIVE_QUALIFIED",
})


# Provider registry: canonical provider identifiers (versioned registry).
# Grammar: lowercase snake_case token. Known providers map to their primary
# role; provider_kind on a record declares the role claimed for that scope.
# Case variants ("Upstox") are rejected, never silently normalized, so one
# provider cannot fork into multiple capability scopes.
PROVIDERS: Mapping[str, str] = MappingProxyType(
    {
        "upstox": "BROKER",
        "fyers": "DATA_VENDOR",
        "zerodha_kite": "BROKER",
    }
)
PROVIDER_KINDS = frozenset({"BROKER", "DATA_VENDOR", "EXCHANGE", "DISTRIBUTOR", "CLEARING", "OTHER"})
# Jurisdiction registry: extensible jurisdiction codes (ISO 3166-1 alpha-2 registry +
# MULTI pseudo for future multi-jurisdiction constructs). HK is a valid
# code; no HK venue is seeded, so HK scopes remain unresolvable/default-deny.
JURISDICTIONS = frozenset({"IN", "US", "HK", "MULTI"})
_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


def canonical_provider(value: Any) -> str:
    """Validate + return a canonical provider id, or raise TaxonomyError."""
    if not isinstance(value, str) or not _PROVIDER_RE.fullmatch(value or ""):
        raise TaxonomyError(
            f"non-canonical provider id: {value!r} (expected lowercase snake_case token)"
        )
    return value


@dataclass(frozen=True)
class CapabilityRecord:
    jurisdiction: str
    venue: str
    segment: str
    instrument_class: str
    provider: str
    operation: str
    state: str
    rights_ref: str | None = None
    evidence_digest: str | None = None
    test_only: bool = False
    provider_kind: str = "OTHER"
    record_version: int = 1
    supersedes_digest: str | None = None
    effective_from_ns: int = 1
    effective_to_ns: int | None = None
    recorded_at_ns: int = 1
    schema_version: int = 2

    def scope_key(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.jurisdiction,
            self.venue,
            self.segment,
            self.instrument_class,
            self.provider,
            self.operation,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "jurisdiction": self.jurisdiction,
            "venue": self.venue,
            "segment": self.segment,
            "instrument_class": self.instrument_class,
            "provider": self.provider,
            "provider_kind": self.provider_kind,
            "operation": self.operation,
            "state": self.state,
            "rights_ref": self.rights_ref,
            "evidence_digest": self.evidence_digest,
            "test_only": self.test_only,
            "record_version": self.record_version,
            "supersedes_digest": self.supersedes_digest,
            "effective_from_ns": self.effective_from_ns,
            "effective_to_ns": self.effective_to_ns,
            "recorded_at_ns": self.recorded_at_ns,
            "schema_version": self.schema_version,
        }

    def digest(self) -> str:
        return sha256_hex(canonical_json(self.as_dict()))

    def validate(self) -> None:
        # Capability scope fields must be canonical and scope-consistent.
        for name in ("jurisdiction", "venue", "segment"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise TaxonomyError(f"capability {name} must be a non-empty canonical string")
        canonical_provider(self.provider)
        if self.provider_kind not in PROVIDER_KINDS:
            raise TaxonomyError(f"unknown provider_kind: {self.provider_kind!r}")
        # Provider kind validation: known providers must declare their registered primary
        # kind; unknown providers may exist only at DISCOVERED (no lifecycle
        # progression until formally registered).
        if self.provider in PROVIDERS:
            if self.provider_kind != PROVIDERS[self.provider]:
                raise TaxonomyError(
                    f"provider_kind {self.provider_kind!r} disagrees with registered "
                    f"kind {PROVIDERS[self.provider]!r} for provider {self.provider!r}"
                )
        elif self.state != "DISCOVERED":
            raise TaxonomyError(
                f"unknown provider {self.provider!r} may only be DISCOVERED until registered"
            )
        if self.jurisdiction not in JURISDICTIONS:
            raise TaxonomyError(f"unknown jurisdiction: {self.jurisdiction!r}")
        if self.operation not in CAPABILITY_OPERATIONS:
            raise TaxonomyError(f"unknown operation: {self.operation!r}")
        if self.state not in CAPABILITY_STATES:
            raise TaxonomyError(f"unknown capability state: {self.state!r}")
        if self.schema_version != 2:
            raise TaxonomyError("capability schema_version must be 2")
        if type(self.record_version) is not int or self.record_version < 1:
            raise TaxonomyError("record_version must be a positive integer")
        if self.record_version == 1 and self.supersedes_digest is not None:
            raise TaxonomyError("version 1 records must not supersede anything")
        if self.record_version > 1 and not (
            self.supersedes_digest and _SHA256_RE.fullmatch(self.supersedes_digest)
        ):
            raise TaxonomyError("version >1 records require supersedes_digest (predecessor digest)")
        for name in ("effective_from_ns", "recorded_at_ns"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise TaxonomyError(f"{name} must be a positive integer")
        if self.effective_to_ns is not None and (
            type(self.effective_to_ns) is not int or self.effective_to_ns <= self.effective_from_ns
        ):
            raise TaxonomyError("effective_to_ns must be after effective_from_ns")
        cls = _resolve_class(self.instrument_class).value
        if self.venue not in VENUES:
            raise TaxonomyError(f"unknown capability venue: {self.venue!r}")
        venue = VENUES[self.venue]
        if self.jurisdiction != venue.jurisdiction:
            raise TaxonomyError(
                f"capability jurisdiction {self.jurisdiction!r} disagrees with "
                f"venue {self.venue} jurisdiction {venue.jurisdiction!r}"
            )
        segment = venue.segment(self.segment)
        if cls not in segment.instrument_classes:
            raise TaxonomyError(
                f"instrument class {cls} is not defined for segment {self.venue}/{self.segment}"
            )
        if self.evidence_digest is not None and not _SHA256_RE.fullmatch(self.evidence_digest):
            raise TaxonomyError("evidence_digest must be a SHA-256 digest or null")
        if self.rights_ref is not None and not (
            isinstance(self.rights_ref, str) and self.rights_ref.strip()
        ):
            raise TaxonomyError("rights_ref must be a non-empty string or null")


class CapabilityConflictError(TaxonomyError):
    """Raised on duplicate/conflicting capability scope registration."""


@dataclass(frozen=True)
class CapabilityDecision:
    allowed: bool
    state: str
    reason: str


_TERMINAL_STATES = frozenset({"BLOCKED", "EXPIRED", "REVOKED", "RETIRED"})


class DenyAllEvidenceVerifier:
    """Default evidence verifier: nothing is verified, nothing authorizes.

    Production authorization requires an injected verifier implementing
    ``verify(record) -> bool`` that authenticates evidence bound to the
    exact scope/provider/operation/rights/digest/validity/issuer. Until a
    real admission authority is wired, the shipped registry denies every
    qualified decision (Evidence verification).
    """

    def verify(self, record: CapabilityRecord) -> bool:
        return False


@dataclass(frozen=True)
class MigrationAttestation:
    """Owner-approved migration proof for importing a qualified scope."""

    attestor_id: str
    approval_ref: str
    record_digest: str


class CapabilityRegistry:
    """Versioned capability lifecycle registry (Lifecycle and evidence verification).

    Immutable records form a per-scope chain with digest-linked
    supersession. Ordinary genesis must start at DISCOVERED; lifecycle
    progression advances one adjacent gate at a time with gate evidence;
    DEGRADED recovery may only return to the pre-degradation state (or a
    terminal deny state). Qualified genesis is possible only via
    ``register_migration`` with a verifier-approved attestation bound to
    the exact record digest. Evaluation requires explicit trusted time
    (``as_of_ns`` or injected clock) and, for qualified states, a successful
    evidence verification. Forks/conflicts deny. Ships empty.
    """

    _allow_test_only = False

    def __init__(self, *, evidence_verifier=None, clock=None) -> None:
        self._records: list[CapabilityRecord] = []
        self._evidence_verifier = evidence_verifier or DenyAllEvidenceVerifier()
        self._clock = clock

    def _head(self, scope: tuple[str, ...]) -> CapabilityRecord | None:
        heads = [r for r in self._records if r.scope_key() == scope]
        if not heads:
            return None
        return max(heads, key=lambda r: r.record_version)

    def _pre_degradation_state(self, scope: tuple[str, ...]) -> str | None:
        chain = sorted(
            (r for r in self._records if r.scope_key() == scope),
            key=lambda r: r.record_version,
        )
        for index in range(len(chain) - 1, -1, -1):
            if chain[index].state == "DEGRADED":
                return chain[index - 1].state if index > 0 else None
        return None

    def _check_transition(self, previous: CapabilityRecord, record: CapabilityRecord) -> None:
        if previous.state in _TERMINAL_STATES:
            raise CapabilityConflictError(
                f"cannot transition out of terminal state {previous.state}"
            )
        if record.state in {"BLOCKED", "REVOKED", "EXPIRED", "RETIRED", "DEGRADED"}:
            return
        if previous.state == "DEGRADED":
            allowed = self._pre_degradation_state(record.scope_key())
            if record.state != allowed:
                raise CapabilityConflictError(
                    f"DEGRADED recovery must return to pre-degradation state {allowed!r}, "
                    f"not escalate to {record.state!r}"
                )
            return
        if previous.state in _STATE_RANK and record.state in _STATE_RANK:
            if _STATE_RANK[record.state] != _STATE_RANK[previous.state] + 1:
                raise CapabilityConflictError(
                    f"lifecycle must advance one adjacent gate: "
                    f"{previous.state} -> {record.state} is not permitted"
                )
            # Gate evidence required at registration time (presence only;
            # evaluation additionally requires verifier success).
            if _STATE_RANK[record.state] >= _STATE_RANK["RIGHTS_APPROVED"] and not (
                record.rights_ref and record.rights_ref.strip()
            ):
                raise CapabilityConflictError(
                    f"transition to {record.state} requires rights_ref gate evidence"
                )
            if _STATE_RANK[record.state] >= _STATE_RANK["ENTITLED"] and not (
                record.evidence_digest and _SHA256_RE.fullmatch(record.evidence_digest)
            ):
                raise CapabilityConflictError(
                    f"transition to {record.state} requires evidence_digest gate evidence"
                )
            return
        raise CapabilityConflictError(
            f"invalid lifecycle transition {previous.state} -> {record.state}"
        )

    def register(self, record: CapabilityRecord) -> CapabilityRecord:
        record.validate()
        if record.test_only and not self._allow_test_only:
            raise CapabilityConflictError(
                "TEST_ONLY capability records cannot enter the production registry; "
                "use the test-support registry in tests"
            )
        scope = record.scope_key()
        siblings = [r for r in self._records if r.scope_key() == scope]
        if not siblings:
            if record.record_version != 1:
                raise CapabilityConflictError("new scope must start at record_version 1 (genesis)")
            if record.state != "DISCOVERED":
                raise CapabilityConflictError(
                    "ordinary genesis must start at DISCOVERED; qualified genesis "
                    "requires register_migration with verified attestation"
                )
        else:
            head = max(siblings, key=lambda r: r.record_version)
            if any(r.record_version == record.record_version for r in siblings):
                raise CapabilityConflictError(
                    f"duplicate capability scope version {record.record_version} for {scope!r}"
                )
            if record.supersedes_digest != head.digest():
                raise CapabilityConflictError(
                    "successor must supersede the current head by digest "
                    "(fork or stale-head registration rejected)"
                )
            if record.record_version != head.record_version + 1:
                raise CapabilityConflictError(
                    "record_version must increment by exactly one per supersession"
                )
            if record.effective_from_ns < head.effective_from_ns or record.recorded_at_ns < head.recorded_at_ns:
                raise CapabilityConflictError(
                    "successor effective_from_ns/recorded_at_ns must be monotonic non-decreasing"
                )
            self._check_transition(head, record)
        self._records.append(record)
        return record

    def register_migration(
        self, record: CapabilityRecord, attestation: MigrationAttestation
    ) -> CapabilityRecord:
        """Import an already-qualified scope via verified attestation only."""
        record.validate()
        if record.test_only and not self._allow_test_only:
            raise CapabilityConflictError("TEST_ONLY records cannot migrate into production registry")
        if record.record_version != 1 or record.supersedes_digest is not None:
            raise CapabilityConflictError("migration import must be a version-1 genesis record")
        if attestation.record_digest != record.digest():
            raise CapabilityConflictError("migration attestation is not bound to the exact record digest")
        if not (attestation.attestor_id.strip() and attestation.approval_ref.strip()):
            raise CapabilityConflictError("migration attestation requires attestor_id and approval_ref")
        if any(r.scope_key() == record.scope_key() for r in self._records):
            raise CapabilityConflictError("scope already exists; migration cannot replace lifecycle")
        verify_migration = getattr(self._evidence_verifier, "verify_migration", None)
        if verify_migration is None:
            raise CapabilityConflictError(
                "migration requires an attestation verifier bound to the approval authority"
            )
        if not verify_migration(record, attestation):
            raise CapabilityConflictError(
                "migration attestation not verified by the approval authority"
            )
        self._records.append(record)
        return record

    def evaluate(
        self,
        jurisdiction: str,
        venue: str,
        segment: str,
        instrument_class: str,
        provider: str,
        operation: str,
        *,
        as_of_ns: int | None = None,
        known_at_ns: int | None = None,
    ) -> CapabilityDecision:
        if operation not in CAPABILITY_OPERATIONS:
            raise TaxonomyError(f"unknown operation: {operation!r}")
        try:
            canonical_provider(provider)
        except TaxonomyError:
            return CapabilityDecision(False, "UNKNOWN", "non-canonical provider (fail closed)")
        for name, value in (
            ("jurisdiction", jurisdiction),
            ("venue", venue),
            ("segment", segment),
        ):
            if not isinstance(value, str) or not value.strip():
                return CapabilityDecision(False, "UNKNOWN", f"empty {name} (fail closed)")
        if jurisdiction not in JURISDICTIONS:
            return CapabilityDecision(False, "UNKNOWN", "unknown jurisdiction (fail closed)")
        effective_now = as_of_ns
        if effective_now is None and self._clock is not None:
            effective_now = self._clock()
        if effective_now is None:
            return CapabilityDecision(
                False, "UNKNOWN", "missing evaluation time: as_of_ns or injected clock required"
            )
        if type(effective_now) is not int or effective_now <= 0:
            raise TaxonomyError("as_of_ns must be a positive integer")
        known_now = known_at_ns if known_at_ns is not None else effective_now
        if type(known_now) is not int or known_now <= 0:
            raise TaxonomyError("known_at_ns must be a positive integer")
        scope = (jurisdiction, venue, segment, instrument_class, provider, operation)
        siblings = [
            r for r in self._records
            if r.scope_key() == scope and r.recorded_at_ns <= known_now
        ]
        if not siblings:
            return CapabilityDecision(False, "UNKNOWN", "no capability record (default DENY)")
        versions = [r.record_version for r in siblings]
        if len(versions) != len(set(versions)):
            return CapabilityDecision(False, "CONFLICT", "duplicate capability versions (fail closed)")
        heads = [
            r for r in siblings
            if not any(
                other.supersedes_digest == r.digest() for other in siblings if other is not r
            )
        ]
        if len(heads) != 1:
            return CapabilityDecision(False, "CONFLICT", "forked capability heads (fail closed)")
        eligible = [r for r in siblings if r.effective_from_ns <= effective_now]
        if not eligible:
            return CapabilityDecision(False, "UNKNOWN", "no capability effective at as_of (default DENY)")
        record = max(eligible, key=lambda r: r.record_version)
        if record.effective_to_ns is not None and effective_now >= record.effective_to_ns:
            return CapabilityDecision(False, "EXPIRED", "capability expired at as_of")
        if record.test_only and not self._allow_test_only:
            return CapabilityDecision(False, record.state, "TEST_ONLY record in production registry")
        if record.state not in _STATE_RANK:
            return CapabilityDecision(False, record.state, "state is not a qualified state")
        minimum = _MINIMUM_STATE[operation]
        if _STATE_RANK[record.state] < _STATE_RANK[minimum]:
            return CapabilityDecision(
                False, record.state, f"requires >= {minimum} for {operation}"
            )
        if _STATE_RANK[record.state] >= _STATE_RANK["RIGHTS_APPROVED"]:
            if not (record.rights_ref and record.rights_ref.strip()):
                return CapabilityDecision(False, record.state, "missing rights_ref (fail closed)")
            if not (record.evidence_digest and _SHA256_RE.fullmatch(record.evidence_digest)):
                return CapabilityDecision(False, record.state, "missing evidence_digest (fail closed)")
            if not self._evidence_verifier.verify(record):
                return CapabilityDecision(
                    False, record.state, "evidence not verified by admission verifier (fail closed)"
                )
        return CapabilityDecision(True, record.state, "qualified with verified evidence")

    def history(self, scope: tuple[str, ...]) -> tuple[CapabilityRecord, ...]:
        return tuple(
            sorted(
                (r for r in self._records if r.scope_key() == scope),
                key=lambda r: r.record_version,
            )
        )


def validate_venue_registry(venues: Mapping[str, Venue] = VENUES) -> list[str]:
    """Integrity-check the shipped venue registry; sorted errors."""
    errors: list[str] = []
    seen_codes: set[str] = set()
    seen_mics: dict[str, str] = {}
    for code, venue in sorted(venues.items()):
        if venue.code != code:
            errors.append(f"venue key mismatch: {code} vs {venue.code}")
        if code in seen_codes:
            errors.append(f"duplicate venue code: {code}")
        seen_codes.add(code)
        if venue.mic != "NONE":
            if venue.mic in seen_mics:
                errors.append(f"duplicate MIC {venue.mic}: {code} and {seen_mics[venue.mic]}")
            seen_mics[venue.mic] = code
        try:
            ZoneInfo(venue.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(f"venue {code}: unknown timezone {venue.timezone!r}")
        seg_codes: set[str] = set()
        for segment in venue.segments:
            if segment.code in seg_codes:
                errors.append(f"venue {code}: duplicate segment {segment.code}")
            seg_codes.add(segment.code)
            for cls in segment.instrument_classes:
                try:
                    _resolve_class(cls)
                except TaxonomyError:
                    errors.append(f"venue {code} segment {segment.code}: unknown class {cls}")
    return sorted(errors)
