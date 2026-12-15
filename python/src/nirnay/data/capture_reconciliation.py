"""Capture reconciliation and qualification gate for provider evidence.

Reconciliation recomputes SHA-256 digests and byte counts over exact raw
and decoded capture bytes and compares them with a registered evidence
entry. It never contacts a provider and never upgrades validation status
by itself: a superseding entry becomes qualified only when every gate in
``ProviderEvidenceEntry.qualified`` is satisfied.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from nirnay.contracts.canonical_json import canonical_json_bytes
from nirnay.contracts.data_provenance import UNKNOWN
from nirnay.contracts.provider_evidence import (
    ProviderEvidenceEntry,
    ReconciliationStatus,
    validate_entry,
)
from nirnay.data.provider_evidence import ProviderEvidenceLedger


class ProviderQualificationError(ValueError):
    """Raised when no qualified provider evidence satisfies a gate."""


@dataclass(frozen=True)
class CaptureReconciliationReport:
    """Digest-bound outcome of comparing capture bytes with an entry."""

    entry_id: str
    status: str
    raw_sha256: str
    decoded_sha256: str
    raw_bytes: int
    decoded_bytes: int
    expected_raw_sha256: str
    expected_decoded_sha256: str
    expected_raw_bytes: int
    expected_decoded_bytes: int
    checks: dict[str, bool]
    report_digest: str

    def to_dict(self) -> dict:
        """Return the canonical report mapping without its digest field."""
        return {
            "entry_id": self.entry_id,
            "status": self.status,
            "raw_sha256": self.raw_sha256,
            "decoded_sha256": self.decoded_sha256,
            "raw_bytes": self.raw_bytes,
            "decoded_bytes": self.decoded_bytes,
            "expected_raw_sha256": self.expected_raw_sha256,
            "expected_decoded_sha256": self.expected_decoded_sha256,
            "expected_raw_bytes": self.expected_raw_bytes,
            "expected_decoded_bytes": self.expected_decoded_bytes,
            "checks": dict(self.checks),
        }


def _bytes(value: object, field: str) -> bytes:
    if not isinstance(value, (bytes, bytearray)):
        raise ValueError(f"{field} must be bytes")
    return bytes(value)


def reconcile_capture(
    entry: ProviderEvidenceEntry,
    *,
    raw_bytes: bytes,
    decoded_bytes: bytes,
) -> CaptureReconciliationReport:
    """Compare exact capture bytes with one registered evidence entry."""
    if not isinstance(entry, ProviderEvidenceEntry):
        raise ValueError("entry must be a ProviderEvidenceEntry")
    raw = _bytes(raw_bytes, "raw_bytes")
    decoded = _bytes(decoded_bytes, "decoded_bytes")
    raw_sha256 = hashlib.sha256(raw).hexdigest()
    decoded_sha256 = hashlib.sha256(decoded).hexdigest()
    checks = {
        "raw_digest": entry.raw_sha256 != UNKNOWN and raw_sha256 == entry.raw_sha256,
        "decoded_digest": (
            entry.decoded_sha256 != UNKNOWN and decoded_sha256 == entry.decoded_sha256
        ),
        "raw_bytes": entry.original_bytes > 0 and len(raw) == entry.original_bytes,
        "decoded_bytes": entry.decoded_bytes > 0 and len(decoded) == entry.decoded_bytes,
    }
    status = (
        ReconciliationStatus.PASS.value
        if all(checks.values())
        else ReconciliationStatus.FAIL.value
    )
    payload = {
        "entry_id": entry.entry_id,
        "status": status,
        "raw_sha256": raw_sha256,
        "decoded_sha256": decoded_sha256,
        "raw_bytes": len(raw),
        "decoded_bytes": len(decoded),
        "expected_raw_sha256": entry.raw_sha256,
        "expected_decoded_sha256": entry.decoded_sha256,
        "expected_raw_bytes": entry.original_bytes,
        "expected_decoded_bytes": entry.decoded_bytes,
        "checks": checks,
    }
    return CaptureReconciliationReport(
        entry_id=entry.entry_id,
        status=status,
        raw_sha256=raw_sha256,
        decoded_sha256=decoded_sha256,
        raw_bytes=len(raw),
        decoded_bytes=len(decoded),
        expected_raw_sha256=entry.raw_sha256,
        expected_decoded_sha256=entry.decoded_sha256,
        expected_raw_bytes=entry.original_bytes,
        expected_decoded_bytes=entry.decoded_bytes,
        checks=dict(checks),
        report_digest=hashlib.sha256(canonical_json_bytes(payload)).hexdigest(),
    )


def superseding_entry(
    entry: ProviderEvidenceEntry,
    report: CaptureReconciliationReport,
    *,
    capture_timestamp_utc: str,
    validation_status: str | None = None,
) -> ProviderEvidenceEntry:
    """Build the next lineage entry carrying one reconciliation outcome."""
    if not all(
        isinstance(getattr(report, field, None), str)
        for field in ("entry_id", "status", "report_digest")
    ):
        raise ValueError("report must carry entry_id, status and report_digest")
    if report.entry_id != entry.entry_id:
        raise ValueError("reconciliation report belongs to a different evidence entry")
    if report.status not in {item.value for item in ReconciliationStatus} - {
        ReconciliationStatus.NOT_RUN.value
    }:
        raise ValueError("reconciliation report status must be PASS or FAIL")
    parents = list(entry.parent_artifact_digests)
    if report.report_digest not in parents:
        parents.append(report.report_digest)
    successor = ProviderEvidenceEntry(
        provider_or_exchange=entry.provider_or_exchange,
        source_url=entry.source_url,
        source_reference=entry.source_reference,
        data_classification=entry.data_classification,
        capture_timestamp_utc=capture_timestamp_utc,
        market_date=entry.market_date,
        entitlement_ref=entry.entitlement_ref,
        licensing_and_retention_status=entry.licensing_and_retention_status,
        raw_sha256=entry.raw_sha256,
        decoded_sha256=entry.decoded_sha256,
        schema_version=entry.schema_version,
        fetcher_commit=entry.fetcher_commit,
        original_bytes=entry.original_bytes,
        decoded_bytes=entry.decoded_bytes,
        validation_status=(
            validation_status if validation_status is not None else entry.validation_status
        ),
        reconciliation_status=report.status,
        reconciliation_report_digest=report.report_digest,
        parent_artifact_digests=tuple(parents),
        revision=entry.revision + 1,
        supersedes=entry.entry_id,
        dataset_scope=entry.dataset_scope,
        evidence_role=entry.evidence_role,
    )
    errors = validate_entry(successor.to_dict())
    if errors:
        raise ValueError("; ".join(errors))
    return successor


def record_reconciliation(
    ledger: ProviderEvidenceLedger,
    entry_id: str,
    report: CaptureReconciliationReport,
    *,
    capture_timestamp_utc: str,
    validation_status: str | None = None,
) -> ProviderEvidenceLedger:
    """Append the superseding entry produced by one reconciliation report."""
    target = next((item for item in ledger.entries if item.entry_id == entry_id), None)
    if target is None:
        raise ProviderQualificationError(f"unknown evidence entry: {entry_id}")
    successor = superseding_entry(
        target,
        report,
        capture_timestamp_utc=capture_timestamp_utc,
        validation_status=validation_status,
    )
    return ledger.append(successor)


def qualified_evidence_for(
    ledger: ProviderEvidenceLedger,
    *,
    provider_or_exchange: str,
    market_date: str,
    as_of_capture_utc: str,
) -> tuple[ProviderEvidenceEntry, ...]:
    """Return qualified latest-known entries for one provider and market date."""
    if not isinstance(as_of_capture_utc, str) or not as_of_capture_utc.endswith("Z") or "T" not in as_of_capture_utc:
        raise ProviderQualificationError("as_of_capture_utc must be an RFC 3339 UTC timestamp")
    return tuple(
        entry
        for entry in ledger.as_known(as_of_capture_utc)
        if entry.qualified()
        and entry.provider_or_exchange == provider_or_exchange
        and entry.market_date == market_date
    )


def require_qualified_evidence(
    ledger: ProviderEvidenceLedger,
    *,
    provider_or_exchange: str,
    market_date: str,
    as_of_capture_utc: str,
) -> tuple[ProviderEvidenceEntry, ...]:
    """Fail closed unless qualified evidence exists at the requested instant."""
    qualified = qualified_evidence_for(
        ledger,
        provider_or_exchange=provider_or_exchange,
        market_date=market_date,
        as_of_capture_utc=as_of_capture_utc,
    )
    if not qualified:
        raise ProviderQualificationError(
            "no qualified provider evidence for "
            f"{provider_or_exchange} on {market_date} as of {as_of_capture_utc}"
        )
    return qualified
