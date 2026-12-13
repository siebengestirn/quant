"""Versioned instrument identity, registry proofs and strict canonicalization.

Only offline derivation and proof validation are implemented here. Resolution
never implies market eligibility, execution permission or provider provenance.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from importlib import resources
from types import MappingProxyType
from typing import Any

from nirnay.identity._rules import CLASS_RULES, CONTRACT_DIGEST, REFERENCE_RULES

CONTRACT_VERSION = "v1"
# v1 cash IDs identify the exchange-listed tradable instrument. A future
# multi-venue schema must version a stable underlying/reference identity and
# separate listing/contract IDs rather than reinterpret this immutable meaning.
CANONICAL_IDENTITY_MODEL = "exchange_listed_tradable_instrument_v1"
REGISTRY_VERSION = "instrument-registry-v2"
RESOLVER_VERSION = "instrument-resolver-v1"
DOMAIN_SEPARATOR = b"NIRNAY-INSTRUMENT-IDENTITY-v1\x00"
SHA256_RE = re.compile(r"[0-9a-f]{64}")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
DECIMAL_RE = re.compile(r"(0|[1-9][0-9]{0,127})(\.[0-9]{1,128})?")
TOKEN_RE = re.compile(r"[!-~]+")
ISIN_RE = re.compile(r"[A-Z]{2}[0-9A-Z]{9}[0-9]")
LEGACY_CASH_ID_RE = re.compile(r"NSE-CASH-[0-9a-f]{32}")
MAX_CANONICAL_INTEGER = (1 << 64) - 1
MAX_REGISTRY_TIMESTAMP = (1 << 63) - 1
DERIVATIVE_CLASSES = frozenset(
    {
        "EQUITY_FUTURE",
        "EQUITY_OPTION",
        "CURRENCY_FUTURE",
        "CURRENCY_OPTION",
        "COMMODITY_FUTURE",
        "COMMODITY_OPTION",
    }
)


class IdentityError(ValueError):
    """An identity, registry record or proof is not admissible."""


def _schema_bytes(name: str) -> bytes:
    return (
        resources.files("nirnay.resources")
        .joinpath("schemas", "instrument", name)
        .read_bytes()
    )


def identity_contract_bytes() -> bytes:
    return _schema_bytes("identity-v1.schema.json")


def registry_contract_bytes() -> bytes:
    return _schema_bytes("registry-v2.schema.json")


def contract_digest() -> str:
    return CONTRACT_DIGEST


def _immutable_rules(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _immutable_rules(child) for key, child in value.items()}
        )
    if isinstance(value, list):
        return tuple(_immutable_rules(child) for child in value)
    return value


_IMMUTABLE_CLASS_RULES = _immutable_rules(CLASS_RULES)
_IMMUTABLE_REFERENCE_RULES = _immutable_rules(REFERENCE_RULES)


def class_rules() -> Mapping[str, Any]:
    """Return the normative rules without exposing mutable generated globals."""
    return _IMMUTABLE_CLASS_RULES


def reference_rules() -> Mapping[str, Any]:
    return _IMMUTABLE_REFERENCE_RULES


def _canonical_string(value: str) -> bytes:
    escaped: list[str] = ['"']
    for character in value:
        codepoint = ord(character)
        if codepoint < 0x20:
            escaped.append(f"\\u00{codepoint:02x}")
        elif character in {'"', "\\"}:
            escaped.append("\\" + character)
        else:
            escaped.append(character)
    escaped.append('"')
    try:
        return "".join(escaped).encode("utf-8", "strict")
    except UnicodeError as exc:
        raise IdentityError("invalid UTF-8 in canonical identity JSON") from exc


def canonical_json(value: Any) -> bytes:
    """Return the normative compact, deterministic UTF-8 JSON representation."""
    if value is None:
        return b"null"
    if isinstance(value, bool):
        return b"true" if value else b"false"
    if isinstance(value, int):
        if value < 0 or value > MAX_CANONICAL_INTEGER:
            raise IdentityError("unsigned 64-bit integers required")
        return str(value).encode("ascii")
    if isinstance(value, float):
        raise IdentityError("binary floating point is forbidden")
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, (list, tuple)):
        return b"[" + b",".join(canonical_json(child) for child in value) + b"]"
    if isinstance(value, Mapping):
        encoded_keys: list[tuple[bytes, bytes, str]] = []
        for key in value:
            if not isinstance(key, str):
                raise IdentityError("JSON object keys must be strings")
            try:
                sort_key = key.encode("utf-8", "strict")
            except UnicodeError as exc:
                raise IdentityError("invalid UTF-8 in canonical identity JSON") from exc
            encoded_keys.append((sort_key, _canonical_string(key), key))
        encoded_keys.sort(key=lambda item: item[0])
        return (
            b"{"
            + b",".join(
                encoded_key + b":" + canonical_json(value[key])
                for _sort_key, encoded_key, key in encoded_keys
            )
            + b"}"
        )
    raise IdentityError(f"unsupported JSON value: {type(value).__name__}")


def sha256_hex(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _token(value: Any, field: str) -> str:
    if not isinstance(value, str) or not TOKEN_RE.fullmatch(value):
        raise IdentityError(f"invalid {field}: expected visible ASCII token")
    return value


def _date(value: Any, field: str) -> str:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise IdentityError(f"invalid {field}: expected YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise IdentityError(f"invalid {field}: not a calendar date") from exc
    return value


def decimal_text(value: Any, field: str) -> str:
    """Validate and normalize an exact positive decimal without arithmetic."""
    if not isinstance(value, str) or not DECIMAL_RE.fullmatch(value):
        raise IdentityError(f"invalid {field}: expected positive decimal string")
    integer, separator, fraction = value.partition(".")
    if len(integer) + len(fraction) > 128:
        raise IdentityError(f"invalid {field}: more than 128 total digits")
    if not any(digit in "123456789" for digit in integer + fraction):
        raise IdentityError(f"invalid {field}: expected positive decimal")
    fraction = fraction.rstrip("0")
    return integer + (separator + fraction if fraction else "")


def _valid_underlier_id(reference_class: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if reference_class == "CASH_EQUITY":
        return LEGACY_CASH_ID_RE.fullmatch(value) is not None
    prefixes = {
        "ETF": ("NIRNAY-ETF-",),
        "INDEX": ("NIRNAY-INDEX-", "REFERENCE-INDEX-"),
        "CURRENCY_PAIR": ("REFERENCE-CURRENCY_PAIR-",),
        "COMMODITY": ("REFERENCE-COMMODITY-",),
    }
    return any(
        value.startswith(prefix)
        and re.fullmatch(r"[0-9a-f]{32}", value[len(prefix) :]) is not None
        for prefix in prefixes[reference_class]
    )


def _normalize_fields(
    class_name: str,
    fields: Mapping[str, Any],
    *,
    reference_asset: bool = False,
) -> dict[str, str]:
    if not isinstance(fields, Mapping):
        raise IdentityError("fields must be an object")
    rules = reference_rules() if reference_asset else class_rules()
    if class_name not in rules:
        raise IdentityError(f"unknown instrument class: {class_name}")
    rule = rules[class_name]
    allowed = set(rule["identity_fields"])
    if not reference_asset:
        allowed.discard("exchange")
        allowed.discard("segment")
        allowed.update(rule["definition_fields"])
        if class_name == "ETF":
            allowed.add("ets")
    result: dict[str, str] = {}
    for key, value in fields.items():
        if not isinstance(key, str):
            raise IdentityError("field names must be strings")
        if key not in allowed:
            raise IdentityError(f"unsupported identity field: {key}")
        result[key] = value
    if "ets" in result:
        if "series" in result and result["series"] != result["ets"]:
            raise IdentityError("series and ets must not conflict")
        result["series"] = result["ets"]
    result.pop("ets", None)
    if "option_type" in result:
        aliases = {"CE": "CE", "CALL": "CE", "PE": "PE", "PUT": "PE"}
        try:
            result["option_type"] = aliases[result["option_type"].upper()]
        except (KeyError, AttributeError) as exc:
            raise IdentityError("option_type must be CE, PE, CALL or PUT") from exc
    for name in ("expiry",):
        if name in result:
            result[name] = _date(result[name], name)
    for name in ("lot_size", "tick_size", "multiplier", "strike"):
        if name in result:
            result[name] = decimal_text(result[name], name)
    for name, value in tuple(result.items()):
        if name in {
            "exchange",
            "segment",
            "contract_series_id",
            "underlying_reference_id",
            "underlying_reference_class",
            "contract_id",
            "contract_schema_version",
            "approval_ref",
            "index_id",
            "currency",
            "isin",
            "trading_series",
            "series",
            "quote_convention",
            "delivery_mode",
            "settlement_type",
        }:
            result[name] = _token(value, name)
    if "isin" in result and not ISIN_RE.fullmatch(result["isin"]):
        raise IdentityError("invalid isin")
    if "underlying_reference_class" in result:
        reference_class = result["underlying_reference_class"]
        allowed_classes = set(rule["underlier_classes"])
        if reference_class not in allowed_classes:
            raise IdentityError(
                f"underlying reference class is not permitted for {class_name}"
            )
        if "underlying_reference_id" in result and not _valid_underlier_id(
            reference_class, result["underlying_reference_id"]
        ):
            raise IdentityError("underlying reference ID does not match its class")
    return result


def _definition(
    instrument_class: str,
    exchange: str,
    segment: str,
    fields: Mapping[str, Any],
) -> dict[str, Any]:
    if not isinstance(instrument_class, str) or instrument_class not in class_rules():
        raise IdentityError(f"unknown instrument class: {instrument_class}")
    if instrument_class == "CASH_EQUITY" and (
        exchange != "NSE" or segment != "NSE_EQ"
    ):
        raise IdentityError("legacy cash identity is restricted to NSE/NSE_EQ")
    normalized = _normalize_fields(instrument_class, fields)
    required = class_rules()[instrument_class]["identity_fields"]
    for name in required:
        if name in {"exchange", "segment"}:
            continue
        if name not in normalized:
            raise IdentityError(f"missing required field: {name}")
    if instrument_class == "OTHER_APPROVED" and "approval_ref" not in normalized:
        raise IdentityError("missing required field: approval_ref")
    return {
        "exchange": _token(exchange, "exchange"),
        "fields": normalized,
        "identity_schema_version": CONTRACT_VERSION,
        "instrument_class": instrument_class,
        "segment": _token(segment, "segment"),
    }


def identity_preimage(
    instrument_class: str,
    exchange: str,
    segment: str,
    fields: Mapping[str, Any],
) -> bytes:
    """Return domain-separated canonical immutable identity bytes."""
    definition = _definition(instrument_class, exchange, segment, fields)
    required = class_rules()[instrument_class]["identity_fields"]
    definition["fields"] = {
        name: definition["fields"][name]
        for name in required
        if name not in {"exchange", "segment"}
    }
    return DOMAIN_SEPARATOR + canonical_json(definition)


def derive_instrument_id(
    instrument_class: str,
    exchange: str,
    segment: str,
    fields: Mapping[str, Any],
) -> str:
    """Derive a class-specific CID, preserving the exact legacy cash rule."""
    definition = _definition(instrument_class, exchange, segment, fields)
    if instrument_class == "CASH_EQUITY":
        components = (
            CONTRACT_VERSION,
            definition["exchange"],
            definition["segment"],
            definition["fields"]["isin"],
            definition["fields"]["trading_series"],
        )
        return "NSE-CASH-" + sha256_hex("\x1f".join(components).encode("utf-8"))[:32]
    digest = sha256_hex(identity_preimage(instrument_class, exchange, segment, fields))
    return f"NIRNAY-{instrument_class}-{digest[:32]}"


def identity_definition_digest(
    instrument_class: str,
    exchange: str,
    segment: str,
    fields: Mapping[str, Any],
) -> str:
    """Digest a complete definition, including effective-dated fields."""
    return sha256_hex(
        canonical_json(_definition(instrument_class, exchange, segment, fields))
    )


def verify_definition(
    instrument_class: str,
    exchange: str,
    segment: str,
    canonical_instrument_id: str,
    identity_definition_digest_value: str,
    fields: Mapping[str, Any],
) -> None:
    expected_id = derive_instrument_id(instrument_class, exchange, segment, fields)
    if canonical_instrument_id != expected_id:
        raise IdentityError("canonical instrument ID does not match definition")
    expected_digest = identity_definition_digest(
        instrument_class, exchange, segment, fields
    )
    if identity_definition_digest_value != expected_digest:
        raise IdentityError("identity definition digest mismatch")


def verify_definition_document(document: Mapping[str, Any]) -> None:
    """Validate the actual versioned definition document, including its envelope."""
    required = {
        "canonical_instrument_id",
        "exchange",
        "fields",
        "identity_definition_digest",
        "identity_schema_version",
        "instrument_class",
        "segment",
    }
    if not isinstance(document, Mapping) or set(document) != required:
        raise IdentityError(
            "instrument definition envelope is incomplete or has extras"
        )
    for name in required - {"fields"}:
        if not isinstance(document[name], str):
            raise IdentityError(f"instrument definition {name} must be a string")
    if document["identity_schema_version"] != CONTRACT_VERSION:
        raise IdentityError("unsupported identity schema version")
    if not isinstance(document["fields"], Mapping):
        raise IdentityError("instrument definition fields must be an object")
    if "ets" in document["fields"]:
        raise IdentityError("canonical definition documents require series, not ets")
    option_type = document["fields"].get("option_type")
    if option_type is not None and (
        not isinstance(option_type, str) or option_type not in {"CE", "PE"}
    ):
        raise IdentityError("canonical definition documents require CE or PE")
    verify_definition(
        document["instrument_class"],
        document["exchange"],
        document["segment"],
        document["canonical_instrument_id"],
        document["identity_definition_digest"],
        document["fields"],
    )


def derive_reference_asset_id(
    reference_class: str,
    fields: Mapping[str, Any],
) -> str:
    """Derive a typed non-executable reference-asset identity."""
    if reference_class not in {"INDEX", "CURRENCY_PAIR", "COMMODITY"}:
        raise IdentityError("unsupported reference-asset class")
    normalized = _normalize_fields(reference_class, fields, reference_asset=True)
    required = tuple(reference_rules()[reference_class]["identity_fields"])
    for name in required:
        if name in {"exchange", "segment"}:
            continue
        if name not in normalized:
            raise IdentityError(f"missing required field: {name}")
    payload = {
        "fields": {name: normalized[name] for name in required},
        "reference_class": reference_class,
        "reference_schema_version": CONTRACT_VERSION,
    }
    digest = sha256_hex(canonical_json(payload))[:32]
    return f"REFERENCE-{reference_class}-{digest}"


@dataclass(frozen=True)
class RegistryRecord:
    record_kind: str
    record_id: str
    family_id: str
    payload: Mapping[str, Any]
    payload_digest: str
    valid_from: str | None
    valid_to: str | None
    observed_at_utc_ns: int
    ingested_at_utc_ns: int
    source_digest: str
    supersedes: str | None
    tombstone: bool = False
    registry_version: str = REGISTRY_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id,
            "ingested_at_utc_ns": self.ingested_at_utc_ns,
            "observed_at_utc_ns": self.observed_at_utc_ns,
            "payload": dict(self.payload),
            "payload_digest": self.payload_digest,
            "record_id": self.record_id,
            "record_kind": self.record_kind,
            "registry_version": self.registry_version,
            "source_digest": self.source_digest,
            "supersedes": self.supersedes,
            "tombstone": self.tombstone,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
        }


@dataclass(frozen=True)
class RegistryRevision:
    records: tuple[RegistryRecord, ...]
    identity_contract_digest: str
    registry_revision_digest: str
    resolver_algorithm_version: str = RESOLVER_VERSION
    registry_version: str = REGISTRY_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "identity_contract_digest": self.identity_contract_digest,
            "records": [record.as_dict() for record in self.records],
            "registry_revision_digest": self.registry_revision_digest,
            "registry_version": self.registry_version,
            "resolver_algorithm_version": self.resolver_algorithm_version,
        }


@dataclass(frozen=True)
class ResolutionProof:
    canonical_instrument_id: str
    exchange: str
    segment: str
    instrument_class: str
    identity_contract_digest: str
    identity_definition_digest: str
    listing_id: str
    listing_observation_digest: str
    provider: str
    provider_instrument_id: str
    provider_mapping_observation_digest: str
    registry_revision_digest: str
    identity_resolution_digest: str
    market_date: str
    known_at_utc_ns: int
    resolution_status: str = "RESOLVED"

    def as_dict(self) -> dict[str, Any]:
        return {
            "canonical_instrument_id": self.canonical_instrument_id,
            "exchange": self.exchange,
            "identity_contract_digest": self.identity_contract_digest,
            "identity_definition_digest": self.identity_definition_digest,
            "identity_resolution_digest": self.identity_resolution_digest,
            "instrument_class": self.instrument_class,
            "known_at_utc_ns": self.known_at_utc_ns,
            "listing_id": self.listing_id,
            "listing_observation_digest": self.listing_observation_digest,
            "market_date": self.market_date,
            "provider": self.provider,
            "provider_instrument_id": self.provider_instrument_id,
            "provider_mapping_observation_digest": self.provider_mapping_observation_digest,
            "registry_revision_digest": self.registry_revision_digest,
            "resolution_status": self.resolution_status,
            "segment": self.segment,
        }


def _interval_contains(record: RegistryRecord, market_date: str) -> bool:
    if record.valid_from is not None and market_date < record.valid_from:
        return False
    return record.valid_to is None or market_date < record.valid_to


def _select_visible_family(
    kind: str, family: str, rows: list[RegistryRecord]
) -> RegistryRecord:
    by_id: dict[str, RegistryRecord] = {}
    for row in rows:
        previous = by_id.get(row.record_id)
        if previous is not None and previous.as_dict() != row.as_dict():
            raise IdentityError(f"conflicting duplicate record in {kind}/{family}")
        by_id[row.record_id] = row
    unique_rows = list(by_id.values())
    superseded = {row.supersedes for row in unique_rows if row.supersedes is not None}
    for parent in superseded:
        if parent not in by_id:
            raise IdentityError(f"missing superseded parent in {kind}/{family}")
    heads = [row for row in unique_rows if row.record_id not in superseded]
    if len(heads) != 1:
        raise IdentityError(f"multiple or missing visible heads in {kind}/{family}")
    head = heads[0]
    seen: set[str] = set()
    current = head
    while current.supersedes is not None:
        if current.record_id in seen:
            raise IdentityError(f"supersession cycle in {kind}/{family}")
        seen.add(current.record_id)
        current = by_id[current.supersedes]
    return head


def _visible_records(
    revision: RegistryRevision,
) -> tuple[dict[str, RegistryRecord], dict[str, IdentityError]]:
    grouped: dict[tuple[str, str], list[RegistryRecord]] = {}
    envelopes: dict[str, RegistryRecord] = {}
    errors: dict[str, IdentityError] = {}
    for record in revision.records:
        grouped.setdefault((record.record_kind, record.family_id), []).append(record)
        previous = envelopes.get(record.record_id)
        if previous is not None and previous.as_dict() != record.as_dict():
            message = IdentityError(
                f"conflicting duplicate record ID in registry revision: {record.record_id}"
            )
            for conflict in (previous, record):
                errors[f"{conflict.record_kind}:{conflict.family_id}"] = message
        else:
            envelopes[record.record_id] = record
    selected: dict[str, RegistryRecord] = {}
    for (kind, family), rows in grouped.items():
        key = f"{kind}:{family}"
        if key in errors:
            continue
        try:
            selected[key] = _select_visible_family(kind, family, rows)
        except IdentityError as exc:
            errors[key] = exc
    return selected, errors


def validate_revision(revision: RegistryRevision) -> None:
    for name in (
        "identity_contract_digest",
        "registry_revision_digest",
        "resolver_algorithm_version",
        "registry_version",
    ):
        if not isinstance(getattr(revision, name), str):
            raise IdentityError(f"invalid {name}")
    if revision.registry_version != REGISTRY_VERSION:
        raise IdentityError("unsupported registry version")
    if revision.resolver_algorithm_version != RESOLVER_VERSION:
        raise IdentityError("unsupported resolver algorithm")
    if revision.identity_contract_digest != contract_digest():
        raise IdentityError("identity contract digest mismatch")
    ordered = sorted(
        revision.records,
        key=lambda row: (row.record_kind, row.family_id, row.record_id),
    )
    if ordered != list(revision.records):
        raise IdentityError("registry records are not in canonical order")
    for row in ordered:
        if row.record_kind not in {
            "INSTRUMENT_DEFINITION",
            "LISTING",
            "PROVIDER_MAPPING",
            "REFERENCE_ASSET",
        }:
            raise IdentityError("unsupported registry record kind")
        _token(row.record_id, "record_id")
        _token(row.family_id, "family_id")
        if not isinstance(row.payload, Mapping):
            raise IdentityError("registry payload must be an object")
        if not isinstance(row.tombstone, bool):
            raise IdentityError("registry tombstone must be Boolean")
        if row.supersedes is not None:
            _token(row.supersedes, "supersedes")
        if row.registry_version != REGISTRY_VERSION:
            raise IdentityError("foreign registry record version")
        for field in ("observed_at_utc_ns", "ingested_at_utc_ns"):
            value = getattr(row, field)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 1
                or value > MAX_REGISTRY_TIMESTAMP
            ):
                raise IdentityError(f"invalid {field}")
        if not isinstance(row.payload_digest, str) or not SHA256_RE.fullmatch(
            row.payload_digest
        ):
            raise IdentityError("invalid payload digest format")
        if sha256_hex(canonical_json(row.payload)) != row.payload_digest:
            raise IdentityError("payload digest mismatch")
        if not isinstance(row.source_digest, str) or not SHA256_RE.fullmatch(
            row.source_digest
        ):
            raise IdentityError("invalid source digest")
        if row.ingested_at_utc_ns < row.observed_at_utc_ns:
            raise IdentityError("ingested time precedes observed time")
        if row.valid_from is not None:
            _date(row.valid_from, "valid_from")
        if row.valid_to is not None:
            _date(row.valid_to, "valid_to")
        if (
            row.valid_from is not None
            and row.valid_to is not None
            and row.valid_from >= row.valid_to
        ):
            raise IdentityError("valid_from must precede valid_to")
    manifest = revision.as_dict()
    manifest.pop("registry_revision_digest")
    if sha256_hex(canonical_json(manifest)) != revision.registry_revision_digest:
        raise IdentityError("registry revision digest mismatch")


def _known_active(
    record: RegistryRecord,
    market_date: str,
    known_at_utc_ns: int,
    label: str,
) -> None:
    if record.tombstone:
        raise IdentityError(f"{label} is unresolved")
    if not _interval_contains(record, market_date):
        raise IdentityError(f"{label} is outside its validity interval")
    if (
        record.observed_at_utc_ns > known_at_utc_ns
        or record.ingested_at_utc_ns > known_at_utc_ns
    ):
        raise IdentityError(f"{label} is outside knowledge time")


def _required_visible(
    visible: dict[str, RegistryRecord],
    errors: dict[str, IdentityError],
    key: str,
    label: str,
) -> RegistryRecord:
    if key in errors:
        raise errors[key]
    record = visible.get(key)
    if record is None:
        raise IdentityError(f"{label} is unresolved")
    return record


def _resolve_underlier(
    revision: RegistryRevision,
    visible: dict[str, RegistryRecord],
    errors: dict[str, IdentityError],
    instrument_class: str,
    fields: Mapping[str, Any],
    market_date: str,
    known_at_utc_ns: int,
) -> None:
    if instrument_class not in DERIVATIVE_CLASSES:
        return
    reference_class = fields["underlying_reference_class"]
    reference_id = fields["underlying_reference_id"]
    if reference_id.startswith("REFERENCE-"):
        reference = _required_visible(
            visible, errors, f"REFERENCE_ASSET:{reference_id}", "reference asset"
        )
        _known_active(reference, market_date, known_at_utc_ns, "reference asset")
        required = {
            "fields",
            "reference_asset_id",
            "reference_class",
            "reference_schema_version",
        }
        if set(reference.payload) != required:
            raise IdentityError("reference asset envelope is incomplete or has extras")
        for name in required - {"fields"}:
            if not isinstance(reference.payload[name], str):
                raise IdentityError("reference asset envelope fields must be strings")
        if reference.payload["reference_schema_version"] != CONTRACT_VERSION:
            raise IdentityError("unsupported reference schema version")
        if reference.payload["reference_class"] != reference_class:
            raise IdentityError("reference asset class mismatch")
        if reference.payload["reference_asset_id"] != reference_id:
            raise IdentityError("reference asset identity mismatch")
        if (
            derive_reference_asset_id(reference_class, reference.payload["fields"])
            != reference_id
        ):
            raise IdentityError("reference asset identity mismatch")
        return
    definition = _required_visible(
        visible,
        errors,
        f"INSTRUMENT_DEFINITION:{reference_id}",
        "underlier definition",
    )
    _known_active(definition, market_date, known_at_utc_ns, "underlier definition")
    verify_definition_document(definition.payload)
    if definition.payload["instrument_class"] != reference_class:
        raise IdentityError("underlier definition class mismatch")
    if definition.payload["canonical_instrument_id"] != reference_id:
        raise IdentityError("underlier definition identity mismatch")


def resolve_provider_instrument(
    revision: RegistryRevision,
    provider: str,
    provider_instrument_id: str,
    market_date: str,
    known_at_utc_ns: int,
) -> ResolutionProof:
    """Resolve one provider alias against an immutable registry revision."""
    _token(provider, "provider")
    _token(provider_instrument_id, "provider_instrument_id")
    market_date = _date(market_date, "market_date")
    if (
        isinstance(known_at_utc_ns, bool)
        or not isinstance(known_at_utc_ns, int)
        or known_at_utc_ns < 1
        or known_at_utc_ns > MAX_REGISTRY_TIMESTAMP
    ):
        raise IdentityError("known_at_utc_ns must be a positive signed 64-bit integer")
    validate_revision(revision)
    visible, lifecycle_errors = _visible_records(revision)
    mapping_key = f"PROVIDER_MAPPING:{provider}:{provider_instrument_id}"
    mapping = _required_visible(
        visible, lifecycle_errors, mapping_key, "provider mapping"
    )
    _known_active(mapping, market_date, known_at_utc_ns, "provider mapping")
    if (
        set(mapping.payload)
        != {
            "listing_id",
            "provider",
            "provider_instrument_id",
        }
        or mapping.payload.get("provider") != provider
        or mapping.payload.get("provider_instrument_id") != provider_instrument_id
    ):
        raise IdentityError("provider mapping payload mismatch")
    listing_id = _token(mapping.payload.get("listing_id"), "listing_id")
    listing = _required_visible(
        visible, lifecycle_errors, f"LISTING:{listing_id}", "listing"
    )
    _known_active(listing, market_date, known_at_utc_ns, "listing")
    if (
        set(listing.payload)
        != {
            "canonical_instrument_id",
            "listing_id",
            "trading_symbol",
        }
        or listing.payload.get("listing_id") != listing_id
        or not isinstance(listing.payload.get("trading_symbol"), str)
    ):
        raise IdentityError("listing payload mismatch")
    canonical_id = _token(
        listing.payload.get("canonical_instrument_id"), "canonical_instrument_id"
    )
    definition = _required_visible(
        visible,
        lifecycle_errors,
        f"INSTRUMENT_DEFINITION:{canonical_id}",
        "instrument definition",
    )
    _known_active(definition, market_date, known_at_utc_ns, "instrument definition")
    verify_definition_document(definition.payload)
    if definition.payload["canonical_instrument_id"] != canonical_id:
        raise IdentityError("definition identity mismatch")

    candidate_families = {
        row.family_id
        for row in revision.records
        if row.record_kind == "LISTING"
        and row.payload.get("canonical_instrument_id") == canonical_id
    }
    active_listings: list[RegistryRecord] = []
    for family in candidate_families:
        key = f"LISTING:{family}"
        if key in lifecycle_errors:
            raise lifecycle_errors[key]
        candidate = visible.get(key)
        if (
            candidate is not None
            and not candidate.tombstone
            and _interval_contains(candidate, market_date)
            and candidate.observed_at_utc_ns <= known_at_utc_ns
            and candidate.ingested_at_utc_ns <= known_at_utc_ns
            and candidate.payload.get("canonical_instrument_id") == canonical_id
        ):
            active_listings.append(candidate)
    if len(active_listings) != 1 or active_listings[0].record_id != listing.record_id:
        raise IdentityError("exactly one active listing is required")

    instrument_class = definition.payload["instrument_class"]
    _resolve_underlier(
        revision,
        visible,
        lifecycle_errors,
        instrument_class,
        definition.payload["fields"],
        market_date,
        known_at_utc_ns,
    )
    proof_without_digest = {
        "canonical_instrument_id": canonical_id,
        "exchange": definition.payload["exchange"],
        "segment": definition.payload["segment"],
        "identity_contract_digest": revision.identity_contract_digest,
        "identity_definition_digest": definition.payload["identity_definition_digest"],
        "instrument_class": instrument_class,
        "known_at_utc_ns": known_at_utc_ns,
        "listing_id": listing_id,
        "listing_observation_digest": listing.payload_digest,
        "market_date": market_date,
        "provider": provider,
        "provider_instrument_id": provider_instrument_id,
        "provider_mapping_observation_digest": mapping.payload_digest,
        "registry_revision_digest": revision.registry_revision_digest,
        "resolution_status": "RESOLVED",
    }
    return ResolutionProof(
        **proof_without_digest,
        identity_resolution_digest=sha256_hex(canonical_json(proof_without_digest)),
    )


def verify_resolution_proof(proof: ResolutionProof, revision: RegistryRevision) -> None:
    """Recompute a resolution and compare every proof field."""
    expected = resolve_provider_instrument(
        revision,
        proof.provider,
        proof.provider_instrument_id,
        proof.market_date,
        proof.known_at_utc_ns,
    )
    if expected.as_dict() != proof.as_dict():
        raise IdentityError("identity resolution proof mismatch")
