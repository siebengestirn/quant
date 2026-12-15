"""Provider evidence entry schema for market-data qualification.

Unscoped entries remain readable for legacy registers. Qualified MARKET release
admission requires the content-bound dataset scope and artifact role fields.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from nirnay.contracts.canonical_json import canonical_json_bytes
from nirnay.contracts.data_provenance import (
    REAL_SOURCE_CLASSES,
    UNKNOWN,
    DataClassification,
    is_sha256_hex,
)


class ValidationStatus(StrEnum):
    """Validation disposition recorded for one evidence entry."""

    UNVERIFIED = "UNVERIFIED"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"


_PLACEHOLDER_TOKENS = frozenset(
    {"", "UNKNOWN", "NONE", "NA", "N/A", "TBD", "DENIED", "PENDING", "PLACEHOLDER", "UNSPECIFIED"}
)
DATASET_SCOPE_FIELDS = frozenset({"provider", "product", "venue", "segment"})
DATASET_EVIDENCE_ROLES = frozenset(
    {
        "MARKET_OBSERVATION",
        "REGISTRY",
        "CALENDAR",
        "CORPORATE_ACTION",
        "UNIVERSE",
        "RIGHTS",
        "COVERAGE",
    }
)


def _known_token(value: str) -> bool:
    return value.strip().upper() not in _PLACEHOLDER_TOKENS


class ReconciliationStatus(StrEnum):
    """Reconciliation disposition recorded for one evidence entry."""

    NOT_RUN = "NOT_RUN"
    PASS = "PASS"
    FAIL = "FAIL"


def _is_timestamp(value: object) -> bool:
    """Report whether a value is an RFC 3339 UTC timestamp string."""
    if not isinstance(value, str) or not value.endswith("Z"):
        return False
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return False
    return parsed.tzinfo is not None and "T" in value


@dataclass(frozen=True)
class ProviderEvidenceEntry:
    """One immutable provider-evidence record."""

    provider_or_exchange: str
    source_url: str
    source_reference: str
    data_classification: str
    capture_timestamp_utc: str
    market_date: str
    entitlement_ref: str
    licensing_and_retention_status: str
    raw_sha256: str
    decoded_sha256: str
    schema_version: str
    fetcher_commit: str
    original_bytes: int
    decoded_bytes: int
    validation_status: str
    reconciliation_status: str
    reconciliation_report_digest: str
    parent_artifact_digests: tuple[str, ...]
    revision: int
    supersedes: str | None
    dataset_scope: Mapping[str, str] | None = None
    evidence_role: str | None = None

    def _payload(self) -> dict:
        """Return the entry mapping without its derived identifier."""
        payload = {
            "provider_or_exchange": self.provider_or_exchange,
            "source_url": self.source_url,
            "source_reference": self.source_reference,
            "data_classification": self.data_classification,
            "capture_timestamp_utc": self.capture_timestamp_utc,
            "market_date": self.market_date,
            "entitlement_ref": self.entitlement_ref,
            "licensing_and_retention_status": (
                self.licensing_and_retention_status
            ),
            "raw_sha256": self.raw_sha256,
            "decoded_sha256": self.decoded_sha256,
            "schema_version": self.schema_version,
            "fetcher_commit": self.fetcher_commit,
            "original_bytes": self.original_bytes,
            "decoded_bytes": self.decoded_bytes,
            "validation_status": self.validation_status,
            "reconciliation_status": self.reconciliation_status,
            "reconciliation_report_digest": self.reconciliation_report_digest,
            "parent_artifact_digests": list(self.parent_artifact_digests),
            "revision": self.revision,
            "supersedes": self.supersedes,
        }
        if self.dataset_scope is not None:
            payload["dataset_scope"] = dict(self.dataset_scope)
        if self.evidence_role is not None:
            payload["evidence_role"] = self.evidence_role
        return payload

    def to_dict(self) -> dict:
        """Return the canonical JSON-shaped mapping for this entry."""
        return {**self._payload(), "entry_id": self.entry_id}

    @property
    def entry_id(self) -> str:
        """Return the content digest identifying this exact entry."""
        return hashlib.sha256(canonical_json_bytes(self._payload())).hexdigest()

    def qualified(self) -> bool:
        """Report whether this entry may support a qualified dataset."""
        return (
            self.data_classification in REAL_SOURCE_CLASSES
            and self.validation_status == ValidationStatus.VERIFIED.value
            and self.reconciliation_status == ReconciliationStatus.PASS.value
            and _known_token(self.entitlement_ref)
            and _known_token(self.licensing_and_retention_status)
            and _known_token(self.fetcher_commit)
            and _known_token(self.schema_version)
            and is_sha256_hex(self.raw_sha256)
            and is_sha256_hex(self.decoded_sha256)
            and is_sha256_hex(self.reconciliation_report_digest)
        )


def validate_entry(document: object) -> list[str]:
    """Return precise validation errors for one evidence entry mapping."""
    if not isinstance(document, dict):
        return ["provider evidence entry must be an object"]
    errors: list[str] = []
    required_text = (
        "provider_or_exchange",
        "source_url",
        "source_reference",
        "data_classification",
        "capture_timestamp_utc",
        "market_date",
        "entitlement_ref",
        "licensing_and_retention_status",
        "raw_sha256",
        "decoded_sha256",
        "schema_version",
        "fetcher_commit",
        "validation_status",
        "reconciliation_status",
        "reconciliation_report_digest",
    )
    for name in required_text:
        if not isinstance(document.get(name), str):
            errors.append(f"{name} must be a string")
    if errors:
        return sorted(errors)
    for name in ("provider_or_exchange", "source_url", "source_reference"):
        if not document[name].strip():
            errors.append(f"{name} must be non-empty")
    classification = document["data_classification"]
    if classification not in {item.value for item in DataClassification}:
        errors.append(f"unknown data_classification: {classification!r}")
    if not _is_timestamp(document["capture_timestamp_utc"]):
        errors.append("capture_timestamp_utc must be an RFC 3339 UTC time")
    try:
        date.fromisoformat(document["market_date"])
    except (TypeError, ValueError):
        errors.append("market_date must be a YYYY-MM-DD calendar date")
    for name in (
        "raw_sha256",
        "decoded_sha256",
        "reconciliation_report_digest",
    ):
        value = document[name]
        if value != UNKNOWN and not is_sha256_hex(value):
            errors.append(f"{name} must be a SHA-256 digest or UNKNOWN")
    if document["validation_status"] not in {
        item.value for item in ValidationStatus
    }:
        errors.append("validation_status is not a known disposition")
    if document["reconciliation_status"] not in {
        item.value for item in ReconciliationStatus
    }:
        errors.append("reconciliation_status is not a known disposition")
    for name in ("original_bytes", "decoded_bytes"):
        value = document.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            errors.append(f"{name} must be a nonnegative integer")
    parents = document.get("parent_artifact_digests")
    if not isinstance(parents, list) or not all(
        is_sha256_hex(item) for item in parents
    ):
        errors.append("parent_artifact_digests must be SHA-256 digests")
    revision = document.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        errors.append("revision must be a positive integer")
    supersedes = document.get("supersedes")
    if supersedes is not None and not is_sha256_hex(supersedes):
        errors.append("supersedes must be a SHA-256 digest or null")
    scope = document.get("dataset_scope")
    role = document.get("evidence_role")
    if (scope is None) != (role is None):
        errors.append("dataset_scope and evidence_role must be supplied together")
    if scope is not None:
        if not isinstance(scope, Mapping) or set(scope) != DATASET_SCOPE_FIELDS:
            errors.append("dataset_scope must contain exactly four scope fields")
        elif any(
            not isinstance(scope.get(name), str)
            or not _known_token(scope[name])
            for name in DATASET_SCOPE_FIELDS
        ):
            errors.append("dataset_scope values must be known non-empty strings")
    if role is not None and (
        not isinstance(role, str) or role not in DATASET_EVIDENCE_ROLES
    ):
        errors.append("evidence_role is not supported")
    if errors:
        return sorted(errors)
    entry = entry_from_dict(document)
    declared = document.get("entry_id")
    if declared is not None and declared != entry.entry_id:
        errors.append("entry_id does not match entry content digest")
    return sorted(errors)


def entry_from_dict(document: dict) -> ProviderEvidenceEntry:
    """Build a typed entry from a validated mapping."""
    return ProviderEvidenceEntry(
        provider_or_exchange=document["provider_or_exchange"],
        source_url=document["source_url"],
        source_reference=document["source_reference"],
        data_classification=document["data_classification"],
        capture_timestamp_utc=document["capture_timestamp_utc"],
        market_date=document["market_date"],
        entitlement_ref=document["entitlement_ref"],
        licensing_and_retention_status=document[
            "licensing_and_retention_status"
        ],
        raw_sha256=document["raw_sha256"],
        decoded_sha256=document["decoded_sha256"],
        schema_version=document["schema_version"],
        fetcher_commit=document["fetcher_commit"],
        original_bytes=document["original_bytes"],
        decoded_bytes=document["decoded_bytes"],
        validation_status=document["validation_status"],
        reconciliation_status=document["reconciliation_status"],
        reconciliation_report_digest=document["reconciliation_report_digest"],
        parent_artifact_digests=tuple(document["parent_artifact_digests"]),
        revision=document["revision"],
        supersedes=document["supersedes"],
        dataset_scope=document.get("dataset_scope"),
        evidence_role=document.get("evidence_role"),
    )
