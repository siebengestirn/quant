"""Fail-closed NP-02 data-authority and authoritative raw-capture intake.

This module records the legal and operational authority under which a market
reference or market-data capture may be acquired, validates that a capture
plan matches an authoritative source policy, and archives exact raw and
decoded bytes by content address with a manifest binding the authority,
capture metadata, and evidence entry. Registration never qualifies a capture:
new entries are explicitly ``UNVERIFIED`` with reconciliation ``NOT_RUN``.
Qualification still requires explicit reconciliation and external evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nirnay.contracts.canonical_json import canonical_json_bytes
from nirnay.contracts.data_provenance import UNKNOWN, DataClassification
from nirnay.contracts.provider_evidence import (
    DATASET_SCOPE_FIELDS,
    ProviderEvidenceEntry,
    ReconciliationStatus,
    ValidationStatus,
    validate_entry,
)
from nirnay.data.provider_evidence import ProviderEvidenceLedger

SCHEMA_VERSION = "authoritative-capture-v1"
ROLE_CALENDAR = "CALENDAR"
ROLE_CORPORATE_ACTION = "CORPORATE_ACTION"
ROLE_INSTRUMENT_HISTORY = "INSTRUMENT_HISTORY"
ROLE_MARKET_OBSERVATION = "MARKET_OBSERVATION"
CAPTURE_ROLES: tuple[str, ...] = (
    ROLE_CALENDAR,
    ROLE_CORPORATE_ACTION,
    ROLE_INSTRUMENT_HISTORY,
    ROLE_MARKET_OBSERVATION,
)
ROLE_EVIDENCE_ROLES: dict[str, str] = {
    ROLE_CALENDAR: "CALENDAR",
    ROLE_CORPORATE_ACTION: "CORPORATE_ACTION",
    ROLE_INSTRUMENT_HISTORY: "REGISTRY",
    ROLE_MARKET_OBSERVATION: "MARKET_OBSERVATION",
}
AUTHORITY_OPERATIONS: frozenset[str] = frozenset(
    {
        "capture",
        "store",
        "replay",
        "backup",
        "internal_analytics",
        "retention",
    }
)
REQUIRED_CAPTURE_OPERATIONS: frozenset[str] = frozenset(
    {"capture", "store", "retention"}
)
CONFIRMED = "CONFIRMED_ACCOUNT_SPECIFIC"
PENDING = "PENDING_ACCOUNT_CONFIRMATION"
DENIED = "DENIED"
AUTHORITY_STATUSES: frozenset[str] = frozenset({CONFIRMED, PENDING, DENIED})
MAX_RAW_BYTES = 256 * 1024 * 1024
MAX_DECODED_BYTES = 512 * 1024 * 1024

_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "",
        "UNKNOWN",
        "NONE",
        "NA",
        "N/A",
        "TBD",
        "DENIED",
        "PENDING",
        "PLACEHOLDER",
        "UNSPECIFIED",
        "UNVERIFIED",
    }
)
_ID_RE = re.compile(r"^[A-Z0-9][A-Z0-9._:-]*$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INSTANT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

NSE_HOSTS: frozenset[str] = frozenset(
    {
        "nseindia.com",
        "www.nseindia.com",
        "archives.nseindia.com",
        "nsearchives.nseindia.com",
    }
)
UPSTOX_HOSTS: frozenset[str] = frozenset(
    {"api.upstox.com", "assets.upstox.com"}
)


@dataclass(frozen=True)
class SourceProfile:
    """One permitted provider, capture classification and host allowlist."""

    provider: str
    classification: str
    hosts: frozenset[str]


SOURCE_PROFILES: dict[str, tuple[SourceProfile, ...]] = {
    ROLE_CALENDAR: (
        SourceProfile(
            "nse", "EXCHANGE_OFFICIAL_CAPTURE", NSE_HOSTS
        ),
    ),
    ROLE_CORPORATE_ACTION: (
        SourceProfile(
            "nse", "EXCHANGE_OFFICIAL_CAPTURE", NSE_HOSTS
        ),
    ),
    ROLE_INSTRUMENT_HISTORY: (
        SourceProfile(
            "nse", "EXCHANGE_OFFICIAL_CAPTURE", NSE_HOSTS
        ),
        SourceProfile("upstox", "PROVIDER_API_CAPTURE", UPSTOX_HOSTS),
    ),
    ROLE_MARKET_OBSERVATION: (
        SourceProfile(
            "nse", "EXCHANGE_OFFICIAL_CAPTURE", NSE_HOSTS
        ),
        SourceProfile("upstox", "PROVIDER_API_CAPTURE", UPSTOX_HOSTS),
        SourceProfile(
            "upstox", "PROVIDER_STREAM_CAPTURE", UPSTOX_HOSTS
        ),
    ),
}

_AUTHORITY_FIELDS = (
    "authority_id",
    "provider",
    "product",
    "venue",
    "segment",
    "legal_provider_identity",
    "account_or_subscription",
    "allowed_operations",
    "storage_retention_rights",
    "historical_access_conditions",
    "live_feed_rights",
    "redistribution_restrictions",
    "redistribution_permitted",
    "confirmation_status",
    "evidence_reference",
    "confirmation_artifact_digest",
    "confirmed_at_utc",
    "valid_from_utc",
    "valid_until_utc",
    "retention_basis",
)


class CapturePolicyError(ValueError):
    """The capture plan or source authority failed a policy gate."""


def _text(value: object) -> str:
    """Return a stripped string, otherwise the empty string."""
    return value.strip() if isinstance(value, str) else ""


def _known(value: object) -> bool:
    """Return True for a non-placeholder string."""
    text = _text(value)
    return bool(text) and text.upper() not in _PLACEHOLDER_TOKENS


def _sha256(value: object) -> bool:
    """Return True for a lowercase 64-hex digest."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    )


def _is_date(value: object) -> bool:
    """Return True for a real zero-padded ISO calendar date."""
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _parse_instant(value: object) -> datetime | None:
    """Parse one strict UTC timestamp or return None."""
    if not isinstance(value, str) or not _INSTANT_RE.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC
        )
    except ValueError:
        return None


def _canonical_scope(scope: Mapping[str, str]) -> dict[str, str]:
    """Return a comparable scope with case-normalized identity dimensions."""
    return {
        "provider": scope["provider"].strip().lower(),
        "product": scope["product"].strip(),
        "venue": scope["venue"].strip().upper(),
        "segment": scope["segment"].strip().upper(),
    }


def _scope_errors(scope: object, label: str) -> list[str]:
    """Validate a four-field dataset scope mapping."""
    if not isinstance(scope, Mapping) or set(scope) != set(
        DATASET_SCOPE_FIELDS
    ):
        return [f"{label} must contain exactly four scope fields"]
    if any(not _known(scope.get(name)) for name in DATASET_SCOPE_FIELDS):
        return [f"{label} values must be non-empty known strings"]
    normalized = _canonical_scope(scope)
    errors = []
    if normalized["venue"] != "NSE":
        errors.append(f"{label} venue must be NSE")
    if normalized["segment"] != "NSE_EQ":
        errors.append(f"{label} segment must be NSE_EQ")
    return errors


@dataclass(frozen=True)
class DataAuthorityRecord:
    """Account-specific source authority bound to one product and scope."""

    authority_id: str
    provider: str
    product: str
    venue: str
    segment: str
    legal_provider_identity: str
    account_or_subscription: str
    allowed_operations: tuple[str, ...]
    storage_retention_rights: str
    historical_access_conditions: str
    live_feed_rights: str
    redistribution_restrictions: str
    redistribution_permitted: bool
    confirmation_status: str
    evidence_reference: str
    confirmation_artifact_digest: str | None
    confirmed_at_utc: str | None
    valid_from_utc: str | None
    valid_until_utc: str | None
    retention_basis: str

    def __post_init__(self) -> None:
        """Fail closed on ambiguous, incomplete or pending authority."""
        errors: list[str] = []
        if not isinstance(self.authority_id, str) or not _ID_RE.fullmatch(
            self.authority_id
        ):
            errors.append("invalid authority_id")
        if not _known(self.provider):
            errors.append("provider must be a known string")
        if not _known(self.product):
            errors.append("product must be a known string")
        if not isinstance(self.venue, str) or not _known(self.venue):
            errors.append("venue must be a known string")
        if not isinstance(self.segment, str) or not _known(self.segment):
            errors.append("segment must be a known string")
        for name in (
            "legal_provider_identity",
            "account_or_subscription",
            "storage_retention_rights",
            "historical_access_conditions",
            "live_feed_rights",
            "redistribution_restrictions",
            "evidence_reference",
            "retention_basis",
        ):
            if not _known(getattr(self, name)):
                errors.append(f"{name} must be a known non-empty string")
        operations = self.allowed_operations
        if (
            not isinstance(operations, tuple)
            or not operations
            or len(set(operations)) != len(operations)
            or operations != tuple(sorted(operations))
            or not set(operations) <= AUTHORITY_OPERATIONS
        ):
            errors.append(
                "allowed_operations must be a sorted unique supported tuple"
            )
        if type(self.redistribution_permitted) is not bool:
            errors.append("redistribution_permitted must be a boolean")
        if self.confirmation_status not in AUTHORITY_STATUSES:
            errors.append("unknown confirmation_status")
        date_fields = (
            self.confirmation_artifact_digest,
            self.confirmed_at_utc,
            self.valid_from_utc,
            self.valid_until_utc,
        )
        if self.confirmation_status == CONFIRMED:
            if not _sha256(self.confirmation_artifact_digest):
                errors.append(
                    "confirmed authority requires a confirmation "
                    "artifact digest"
                )
            confirmed = _parse_instant(self.confirmed_at_utc)
            start = _parse_instant(self.valid_from_utc)
            end = _parse_instant(self.valid_until_utc)
            if confirmed is None:
                errors.append("confirmed_at_utc must be a strict UTC instant")
            if start is None or end is None:
                errors.append(
                    "valid_from_utc and valid_until_utc are required when "
                    "confirmed"
                )
            elif start >= end:
                errors.append("valid_from_utc must precede valid_until_utc")
            elif confirmed is not None and confirmed > end:
                errors.append(
                    "confirmed_at_utc must not follow valid_until_utc"
                )
        elif any(item is not None for item in date_fields):
            errors.append(
                "unconfirmed authority must not carry confirmation fields"
            )
        scope_errors = _scope_errors(
            {
                "provider": self.provider,
                "product": self.product,
                "venue": self.venue,
                "segment": self.segment,
            }
            if all(
                isinstance(item, str)
                for item in (
                    self.provider,
                    self.product,
                    self.venue,
                    self.segment,
                )
            )
            else None,
            "authority scope",
        )
        errors.extend(scope_errors)
        if errors:
            raise ValueError("; ".join(sorted(set(errors))))

    def to_dict(self) -> dict[str, Any]:
        """Return the canonical JSON mapping for this authority record."""
        return {
            "authority_id": self.authority_id,
            "provider": self.provider,
            "product": self.product,
            "venue": self.venue,
            "segment": self.segment,
            "legal_provider_identity": self.legal_provider_identity,
            "account_or_subscription": self.account_or_subscription,
            "allowed_operations": list(self.allowed_operations),
            "storage_retention_rights": self.storage_retention_rights,
            "historical_access_conditions": self.historical_access_conditions,
            "live_feed_rights": self.live_feed_rights,
            "redistribution_restrictions": self.redistribution_restrictions,
            "redistribution_permitted": self.redistribution_permitted,
            "confirmation_status": self.confirmation_status,
            "evidence_reference": self.evidence_reference,
            "confirmation_artifact_digest": self.confirmation_artifact_digest,
            "confirmed_at_utc": self.confirmed_at_utc,
            "valid_from_utc": self.valid_from_utc,
            "valid_until_utc": self.valid_until_utc,
            "retention_basis": self.retention_basis,
        }

    @property
    def digest(self) -> str:
        """Return the digest binding the exact authority record."""
        return hashlib.sha256(canonical_json_bytes(self.to_dict())).hexdigest()

    @property
    def scope(self) -> dict[str, str]:
        """Return the authority's normalized dataset scope."""
        return _canonical_scope(
            {
                "provider": self.provider,
                "product": self.product,
                "venue": self.venue,
                "segment": self.segment,
            }
        )


def authority_from_dict(document: object) -> DataAuthorityRecord:
    """Build a typed authority record from one strict JSON mapping."""
    if not isinstance(document, dict):
        raise ValueError("data authority record must be an object")
    if set(document) != set(_AUTHORITY_FIELDS):
        raise ValueError("data authority record has missing or unknown fields")
    operations = document["allowed_operations"]
    if not isinstance(operations, list) or not all(
        isinstance(item, str) for item in operations
    ):
        raise ValueError("allowed_operations must be a list of strings")
    return DataAuthorityRecord(
        **{
            **document,
            "allowed_operations": tuple(operations),
        }
    )


@dataclass(frozen=True)
class CapturePlan:
    """Provenance metadata for one authoritative source response capture."""

    role: str
    provider_or_exchange: str
    source_url: str
    source_reference: str
    market_date: str
    data_classification: str
    capture_timestamp_utc: str
    entitlement_ref: str
    licensing_and_retention_status: str
    fetcher_commit: str
    fetcher_version: str
    schema_version: str
    instrument_master_version: str
    source_request_id: str | None
    source_response_id: str | None
    dataset_scope: Mapping[str, str]
    authority_digest: str

    def to_dict(self) -> dict[str, Any]:
        """Return the canonical JSON mapping for this capture plan."""
        return {
            "role": self.role,
            "provider_or_exchange": self.provider_or_exchange,
            "source_url": self.source_url,
            "source_reference": self.source_reference,
            "market_date": self.market_date,
            "data_classification": self.data_classification,
            "capture_timestamp_utc": self.capture_timestamp_utc,
            "entitlement_ref": self.entitlement_ref,
            "licensing_and_retention_status": (
                self.licensing_and_retention_status
            ),
            "fetcher_commit": self.fetcher_commit,
            "fetcher_version": self.fetcher_version,
            "schema_version": self.schema_version,
            "instrument_master_version": self.instrument_master_version,
            "source_request_id": self.source_request_id,
            "source_response_id": self.source_response_id,
            "dataset_scope": dict(self.dataset_scope),
            "authority_digest": self.authority_digest,
        }


def _source_url_errors(url: object) -> tuple[list[str], str | None]:
    """Validate an HTTPS source URL and return its host when valid."""
    if not isinstance(url, str) or not url.strip():
        return ["source_url must be a non-empty HTTPS URL"], None
    if any(character.isspace() for character in url):
        return ["source_url must not contain whitespace"], None
    split = urlsplit(url)
    errors: list[str] = []
    if split.scheme != "https":
        errors.append("source_url must use https")
    if split.username is not None or split.password is not None:
        errors.append("source_url must not embed credentials")
    try:
        port = split.port
    except ValueError:
        errors.append("source_url has an invalid port")
        port = None
    if port not in (None, 443):
        errors.append("source_url must use the default HTTPS port")
    if split.fragment:
        errors.append("source_url must not carry a fragment")
    host = split.hostname.lower() if split.hostname else None
    if not host:
        errors.append("source_url must include a host")
    return errors, host


def capture_plan_errors(plan: CapturePlan) -> tuple[str, ...]:
    """Return every contract error for one capture plan."""
    errors: list[str] = []
    if not isinstance(plan, CapturePlan):
        return ("capture plan must be a CapturePlan",)
    if plan.role not in CAPTURE_ROLES:
        errors.append("unknown capture role")
    for name in (
        "provider_or_exchange",
        "source_reference",
        "entitlement_ref",
        "licensing_and_retention_status",
        "fetcher_version",
        "schema_version",
        "instrument_master_version",
    ):
        if not _known(getattr(plan, name)):
            errors.append(f"{name} must be a known non-empty string")
    url_errors, host = _source_url_errors(plan.source_url)
    errors.extend(url_errors)
    if not _is_date(plan.market_date):
        errors.append("market_date must be a YYYY-MM-DD calendar date")
    classifications = {item.value for item in DataClassification}
    if plan.data_classification not in classifications:
        errors.append("unknown data_classification")
    if _parse_instant(plan.capture_timestamp_utc) is None:
        errors.append("capture_timestamp_utc must be a strict UTC instant")
    if not isinstance(plan.fetcher_commit, str) or not _COMMIT_RE.fullmatch(
        plan.fetcher_commit
    ):
        errors.append("fetcher_commit must be a 40-character lowercase SHA-1")
    for name in ("source_request_id", "source_response_id"):
        value = getattr(plan, name)
        if value is not None and not _known(value):
            errors.append(f"{name} must be a known string or null")
    errors.extend(_scope_errors(plan.dataset_scope, "dataset_scope"))
    if not _sha256(plan.authority_digest):
        errors.append("authority_digest must be a SHA-256 digest")
    if not errors and host is not None:
        profiles = SOURCE_PROFILES.get(plan.role, ())
        provider = _text(plan.provider_or_exchange).lower()
        matched = any(
            profile.provider == provider
            and profile.classification == plan.data_classification
            and host in profile.hosts
            for profile in profiles
        )
        if not matched:
            errors.append(
                "capture source is not permitted for role by source policy"
            )
    return tuple(sorted(set(errors)))


def authorization_errors(
    plan: CapturePlan, authority: DataAuthorityRecord
) -> tuple[str, ...]:
    """Return every policy violation binding a capture plan to authority."""
    if not isinstance(plan, CapturePlan):
        return ("capture plan must be a CapturePlan",)
    errors = list(capture_plan_errors(plan))
    if not isinstance(authority, DataAuthorityRecord):
        errors.append("authority must be a DataAuthorityRecord")
        return tuple(sorted(set(errors)))
    if plan.authority_digest != authority.digest:
        errors.append("plan authority_digest does not match the authority")
    if authority.confirmation_status != CONFIRMED:
        errors.append(
            "authority is not account-specific confirmed: "
            f"{authority.confirmation_status}"
        )
    if authority.redistribution_permitted is not False:
        errors.append("redistribution must not be permitted for private use")
    missing_operations = sorted(
        REQUIRED_CAPTURE_OPERATIONS - set(authority.allowed_operations)
    )
    if missing_operations:
        errors.append(
            "authority lacks required operations: "
            + ", ".join(missing_operations)
        )
    if (
        _known(plan.provider_or_exchange)
        and _known(plan.entitlement_ref)
        and plan.entitlement_ref != authority.evidence_reference
    ):
        errors.append("entitlement_ref must match authority evidence_reference")
    if not errors:
        plan_scope = _canonical_scope(plan.dataset_scope)
        if plan_scope != authority.scope:
            errors.append("capture dataset_scope differs from authority scope")
        if (
            _text(plan.provider_or_exchange).lower()
            != authority.provider.strip().lower()
        ):
            errors.append("capture provider differs from authority provider")
        captured = _parse_instant(plan.capture_timestamp_utc)
        confirmed = _parse_instant(authority.confirmed_at_utc)
        start = _parse_instant(authority.valid_from_utc)
        end = _parse_instant(authority.valid_until_utc)
        if None in (captured, confirmed, start, end):
            errors.append("authority validation window is incomplete")
        else:
            assert captured is not None
            assert confirmed is not None
            assert start is not None
            assert end is not None
            if captured < confirmed:
                errors.append(
                    "capture_timestamp_utc precedes authority confirmation"
                )
            if not start <= captured <= end:
                errors.append(
                    "capture_timestamp_utc is outside authority validity"
                )
    return tuple(sorted(set(errors)))


def require_authorized_capture(
    plan: CapturePlan, authority: DataAuthorityRecord
) -> None:
    """Raise when a capture plan is not authorized by its authority."""
    errors = authorization_errors(plan, authority)
    if errors:
        raise CapturePolicyError("; ".join(errors))


@dataclass(frozen=True)
class RegisteredCapture:
    """Archive paths and the honest unverified evidence entry of a capture."""

    entry: ProviderEvidenceEntry
    authority: DataAuthorityRecord
    manifest: Mapping[str, Any]
    manifest_digest: str
    archive_root: Path
    raw_path: Path
    decoded_path: Path
    manifest_path: Path


def _bytes(value: object, field: str, maximum: int) -> bytes:
    """Validate one non-empty bounded byte payload."""
    if not isinstance(value, (bytes, bytearray)):
        raise ValueError(f"{field} must be bytes")
    payload = bytes(value)
    if not payload:
        raise ValueError(f"{field} must not be empty")
    if len(payload) > maximum:
        raise ValueError(f"{field} exceeds the capture size limit")
    return payload


def _ensure_directory(path: Path) -> None:
    """Create and verify one real, non-symlinked archive directory."""
    if path.is_symlink():
        raise ValueError(f"capture archive path must not be a symlink: {path}")
    if path.exists() and not path.is_dir():
        raise ValueError(f"capture archive path is not a directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"capture archive path is not a directory: {path}")


def _write_content_addressed(path: Path, payload: bytes) -> None:
    """Write immutable bytes once and verify any existing identical object."""
    if path.is_symlink():
        raise ValueError(f"capture artifact path must not be a symlink: {path}")
    if path.exists():
        if not path.is_file() or path.read_bytes() != payload:
            raise ValueError(
                "capture archive already contains different bytes at "
                f"content address: {path.name}"
            )
        return
    with path.open("xb") as stream:
        stream.write(payload)
    if path.read_bytes() != payload:
        raise ValueError("capture archive write verification failed")


def register_authoritative_capture(
    plan: CapturePlan,
    authority: DataAuthorityRecord,
    *,
    raw_bytes: bytes,
    decoded_bytes: bytes,
    archive_root: str | Path,
) -> RegisteredCapture:
    """Archive exact capture bytes under a confirmed source authority."""
    require_authorized_capture(plan, authority)
    raw = _bytes(raw_bytes, "raw_bytes", MAX_RAW_BYTES)
    decoded = _bytes(decoded_bytes, "decoded_bytes", MAX_DECODED_BYTES)
    raw_sha256 = hashlib.sha256(raw).hexdigest()
    decoded_sha256 = hashlib.sha256(decoded).hexdigest()
    entry = ProviderEvidenceEntry(
        provider_or_exchange=plan.provider_or_exchange,
        source_url=plan.source_url,
        source_reference=plan.source_reference,
        data_classification=plan.data_classification,
        capture_timestamp_utc=plan.capture_timestamp_utc,
        market_date=plan.market_date,
        entitlement_ref=plan.entitlement_ref,
        licensing_and_retention_status=(
            plan.licensing_and_retention_status
        ),
        raw_sha256=raw_sha256,
        decoded_sha256=decoded_sha256,
        schema_version=plan.schema_version,
        fetcher_commit=plan.fetcher_commit,
        original_bytes=len(raw),
        decoded_bytes=len(decoded),
        validation_status=ValidationStatus.UNVERIFIED.value,
        reconciliation_status=ReconciliationStatus.NOT_RUN.value,
        reconciliation_report_digest=UNKNOWN,
        parent_artifact_digests=(),
        revision=1,
        supersedes=None,
        dataset_scope=dict(plan.dataset_scope),
        evidence_role=ROLE_EVIDENCE_ROLES[plan.role],
    )
    entry_errors = validate_entry(entry.to_dict())
    if entry_errors:
        raise CapturePolicyError("; ".join(entry_errors))
    manifest_path_rel = f"manifests/{entry.entry_id}.json"
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "capture": plan.to_dict(),
        "authority": authority.to_dict(),
        "authority_digest": authority.digest,
        "artifact": {
            "raw_sha256": raw_sha256,
            "decoded_sha256": decoded_sha256,
            "raw_bytes": len(raw),
            "decoded_bytes": len(decoded),
            "raw_path": f"raw/{raw_sha256}.bin",
            "decoded_path": f"decoded/{decoded_sha256}.bin",
            "manifest_path": manifest_path_rel,
        },
        "evidence_entry": entry.to_dict(),
        "qualification_status": "UNVERIFIED_PENDING_RECONCILIATION",
    }
    manifest_bytes = (
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    root = Path(archive_root)
    _ensure_directory(root)
    raw_dir = root / "raw"
    decoded_dir = root / "decoded"
    manifests_dir = root / "manifests"
    for directory in (raw_dir, decoded_dir, manifests_dir):
        _ensure_directory(directory)
    raw_path = raw_dir / f"{raw_sha256}.bin"
    decoded_path = decoded_dir / f"{decoded_sha256}.bin"
    manifest_path = root / manifest_path_rel
    _write_content_addressed(raw_path, raw)
    _write_content_addressed(decoded_path, decoded)
    _write_content_addressed(manifest_path, manifest_bytes)
    return RegisteredCapture(
        entry=entry,
        authority=authority,
        manifest=manifest,
        manifest_digest=manifest_digest,
        archive_root=root,
        raw_path=raw_path,
        decoded_path=decoded_path,
        manifest_path=manifest_path,
    )


@dataclass(frozen=True)
class RoleQualification:
    """Qualification result for one required NP-02 capture role."""

    role: str
    evidence_role: str
    status: str
    matching_entry_ids: tuple[str, ...]
    qualified_entry_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the canonical JSON mapping for this role result."""
        return {
            "role": self.role,
            "evidence_role": self.evidence_role,
            "status": self.status,
            "matching_entry_ids": list(self.matching_entry_ids),
            "qualified_entry_ids": list(self.qualified_entry_ids),
        }


@dataclass(frozen=True)
class AcquisitionQualificationReport:
    """Fail-closed local evaluation of required capture roles for one scope."""

    status: str
    scope: dict[str, str]
    as_of_capture_utc: str
    roles: tuple[RoleQualification, ...]
    blockers: tuple[str, ...]
    report_digest: str

    def to_dict(self) -> dict[str, Any]:
        """Return the canonical report mapping without its digest field."""
        return {
            "status": self.status,
            "scope": dict(self.scope),
            "as_of_capture_utc": self.as_of_capture_utc,
            "roles": [item.to_dict() for item in self.roles],
            "blockers": list(self.blockers),
        }


def evaluate_capture_qualification(
    ledger: ProviderEvidenceLedger,
    *,
    required_roles: Sequence[str],
    scope: Mapping[str, str],
    as_of_capture_utc: str,
) -> AcquisitionQualificationReport:
    """Evaluate qualified evidence for each required role as of a cutoff.

    The report is a local software assessment over the supplied ledger. It
    does not create external qualification or independent acceptance.
    """
    if _parse_instant(as_of_capture_utc) is None:
        raise ValueError("as_of_capture_utc must be a strict UTC instant")
    scope_errors = _scope_errors(scope, "scope")
    if scope_errors:
        raise ValueError("; ".join(scope_errors))
    roles = tuple(required_roles)
    if not roles or len(set(roles)) != len(roles):
        raise ValueError("required_roles must be non-empty and unique")
    if not set(roles) <= set(CAPTURE_ROLES):
        raise ValueError("required_roles contains an unknown role")
    normalized_scope = _canonical_scope(scope)
    known_entries = ledger.as_known(as_of_capture_utc)
    results: list[RoleQualification] = []
    blockers: list[str] = []
    for role in roles:
        evidence_role = ROLE_EVIDENCE_ROLES[role]
        matching = tuple(
            sorted(
                entry.entry_id
                for entry in known_entries
                if entry.evidence_role == evidence_role
                and entry.dataset_scope is not None
                and _canonical_scope(entry.dataset_scope) == normalized_scope
            )
        )
        qualified = tuple(
            sorted(
                entry.entry_id
                for entry in known_entries
                if entry.entry_id in matching and entry.qualified()
            )
        )
        if qualified:
            status = "QUALIFIED"
        elif matching:
            status = "PRESENT_UNQUALIFIED"
            blockers.append(f"{role}: PRESENT_UNQUALIFIED")
        else:
            status = "ABSENT"
            blockers.append(f"{role}: ABSENT")
        results.append(
            RoleQualification(
                role=role,
                evidence_role=evidence_role,
                status=status,
                matching_entry_ids=matching,
                qualified_entry_ids=qualified,
            )
        )
    passed = not blockers
    payload: dict[str, Any] = {
        "status": "QUALIFIED" if passed else "NOT_QUALIFIED",
        "scope": normalized_scope,
        "as_of_capture_utc": as_of_capture_utc,
        "roles": [item.to_dict() for item in results],
        "blockers": blockers,
    }
    return AcquisitionQualificationReport(
        status=payload["status"],
        scope=normalized_scope,
        as_of_capture_utc=as_of_capture_utc,
        roles=tuple(results),
        blockers=tuple(blockers),
        report_digest=hashlib.sha256(canonical_json_bytes(payload)).hexdigest(),
    )
