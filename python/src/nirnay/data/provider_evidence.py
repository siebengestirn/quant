"""Append-only provider evidence ledger for market-data qualification."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from nirnay.contracts.canonical_json import canonical_json_bytes
from nirnay.contracts.data_provenance import UNKNOWN, DataClassification
from nirnay.contracts.provider_evidence import (
    ProviderEvidenceEntry,
    ReconciliationStatus,
    ValidationStatus,
    entry_from_dict,
    validate_entry,
)


def _validate_entries(entries: Sequence[ProviderEvidenceEntry]) -> list[str]:
    """Return validation errors for an entry sequence as a ledger."""
    errors: list[str] = []
    seen: dict[str, ProviderEvidenceEntry] = {}
    for entry in entries:
        errors.extend(validate_entry(entry.to_dict()))
        if entry.entry_id in seen:
            errors.append(f"duplicate evidence entry: {entry.entry_id}")
        seen[entry.entry_id] = entry
    for entry in entries:
        if entry.supersedes is None:
            if entry.revision != 1:
                errors.append(
                    f"root evidence entry {entry.entry_id} revision must be 1"
                )
            continue
        target = seen.get(entry.supersedes)
        if target is None:
            errors.append(
                f"evidence entry {entry.entry_id} supersedes unknown entry"
            )
        elif entry.revision != target.revision + 1:
            errors.append(
                f"evidence entry {entry.entry_id} revision must follow "
                "its superseded entry"
            )
    return errors


class ProviderEvidenceLedger:
    """Immutable append-only register; append returns a new ledger."""

    def __init__(self, entries: Sequence[ProviderEvidenceEntry] = ()) -> None:
        errors = _validate_entries(entries)
        if errors:
            raise ValueError("; ".join(errors))
        self._entries = tuple(entries)

    @property
    def entries(self) -> tuple[ProviderEvidenceEntry, ...]:
        """Return the immutable entry tuple."""
        return self._entries

    @property
    def digest(self) -> str:
        """Return the digest binding the exact entry sequence."""
        payload = [entry.to_dict() for entry in self._entries]
        return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()

    def append(self, entry: ProviderEvidenceEntry) -> ProviderEvidenceLedger:
        """Return a new ledger with one validated entry appended."""
        return ProviderEvidenceLedger(self._entries + (entry,))

    def qualified_entries(self) -> tuple[ProviderEvidenceEntry, ...]:
        """Return entries satisfying every qualification requirement."""
        return tuple(entry for entry in self._entries if entry.qualified())

    def as_known(
        self, captured_before: str
    ) -> tuple[ProviderEvidenceEntry, ...]:
        """Select the latest known revision per lineage as of a cutoff."""
        latest: dict[tuple[str, str, str], ProviderEvidenceEntry] = {}
        for entry in self._entries:
            if entry.capture_timestamp_utc > captured_before:
                continue
            key = (
                entry.provider_or_exchange,
                entry.source_reference,
            )
            current = latest.get(key)
            if current is None or entry.revision > current.revision:
                latest[key] = entry
        return tuple(latest[key] for key in sorted(latest))


def entry_from_snapshot_pin(pin: dict) -> ProviderEvidenceEntry:
    """Build an honestly UNVERIFIED evidence entry from a snapshot pin."""
    return ProviderEvidenceEntry(
        provider_or_exchange=str(pin.get("provider", UNKNOWN)),
        source_url=str(pin.get("url", UNKNOWN)),
        source_reference=str(pin.get("original_filename", UNKNOWN)),
        data_classification=(
            DataClassification.OFFICIAL_PUBLIC_REFERENCE_SNAPSHOT.value
        ),
        capture_timestamp_utc=str(pin.get("captured_at_utc", UNKNOWN)),
        market_date=str(pin.get("market_date", UNKNOWN)),
        entitlement_ref="",
        licensing_and_retention_status=UNKNOWN,
        raw_sha256=str(pin.get("original_sha256", UNKNOWN)),
        decoded_sha256=str(pin.get("decoded_sha256", UNKNOWN)),
        schema_version=str(pin.get("schema_version", UNKNOWN)),
        fetcher_commit=UNKNOWN,
        original_bytes=int(pin.get("original_bytes", 0)),
        decoded_bytes=int(pin.get("decoded_bytes", 0)),
        validation_status=ValidationStatus.UNVERIFIED.value,
        reconciliation_status=ReconciliationStatus.NOT_RUN.value,
        reconciliation_report_digest=UNKNOWN,
        parent_artifact_digests=(),
        revision=1,
        supersedes=None,
    )


def register_from_snapshot_pins(pins: Sequence[dict]) -> ProviderEvidenceLedger:
    """Build a ledger from pinned instrument-master snapshot records."""
    return ProviderEvidenceLedger(
        [entry_from_snapshot_pin(pin) for pin in pins]
    )


def ledger_from_dict(document: object) -> ProviderEvidenceLedger:
    """Rebuild and verify a ledger from its governed JSON document."""
    if not isinstance(document, dict):
        raise ValueError("provider evidence register must be an object")
    if document.get("schema_version") != 1:
        raise ValueError("provider evidence register schema_version must be 1")
    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list):
        raise ValueError("provider evidence register entries must be a list")
    errors: list[str] = []
    for item in raw_entries:
        errors.extend(validate_entry(item))
    if errors:
        raise ValueError("; ".join(errors))
    ledger = ProviderEvidenceLedger(
        [entry_from_dict(item) for item in raw_entries]
    )
    declared = document.get("register_digest")
    if declared is not None and declared != ledger.digest:
        raise ValueError("provider evidence register digest mismatch")
    return ledger
