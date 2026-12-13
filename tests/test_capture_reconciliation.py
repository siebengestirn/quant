"""Capture reconciliation and qualification gate tests."""

from __future__ import annotations

import hashlib

import pytest

from nirnay.contracts.provider_evidence import ProviderEvidenceEntry
from nirnay.data.capture_reconciliation import (
    ProviderQualificationError,
    reconcile_capture,
    record_reconciliation,
    require_qualified_evidence,
    superseding_entry,
)
from nirnay.data.provider_evidence import ProviderEvidenceLedger

RAW = b"raw-capture-bytes"
DECODED = b'{"rows": []}'


def _entry(**changes) -> ProviderEvidenceEntry:
    values = {
        "provider_or_exchange": "SYNTHETIC-EXCHANGE",
        "source_url": "https://example.invalid/feed.json",
        "source_reference": "synthetic-feed-2026-12-10",
        "data_classification": "EXCHANGE_OFFICIAL_CAPTURE",
        "capture_timestamp_utc": "2026-12-10T09:00:00Z",
        "market_date": "2026-12-10",
        "entitlement_ref": "ENTITLEMENT-1",
        "licensing_and_retention_status": "RETAIN_OK",
        "raw_sha256": hashlib.sha256(RAW).hexdigest(),
        "decoded_sha256": hashlib.sha256(DECODED).hexdigest(),
        "schema_version": "synthetic-v1",
        "fetcher_commit": "f" * 64,
        "original_bytes": len(RAW),
        "decoded_bytes": len(DECODED),
        "validation_status": "UNVERIFIED",
        "reconciliation_status": "NOT_RUN",
        "reconciliation_report_digest": "UNKNOWN",
        "parent_artifact_digests": (),
        "revision": 1,
        "supersedes": None,
    }
    values.update(changes)
    return ProviderEvidenceEntry(**values)


def test_reconciliation_passes_only_on_exact_digests_and_counts():
    report = reconcile_capture(_entry(), raw_bytes=RAW, decoded_bytes=DECODED)
    assert report.status == "PASS"
    assert all(report.checks.values())
    assert len(report.report_digest) == 64
    tampered_raw = reconcile_capture(_entry(), raw_bytes=RAW + b"x", decoded_bytes=DECODED)
    assert tampered_raw.status == "FAIL"
    assert tampered_raw.checks["raw_digest"] is False
    assert tampered_raw.checks["raw_bytes"] is False
    tampered_decoded = reconcile_capture(_entry(), raw_bytes=RAW, decoded_bytes=b"{}")
    assert tampered_decoded.status == "FAIL"
    assert tampered_decoded.checks["decoded_digest"] is False
    unknown = reconcile_capture(
        _entry(raw_sha256="UNKNOWN", original_bytes=0),
        raw_bytes=RAW,
        decoded_bytes=DECODED,
    )
    assert unknown.status == "FAIL"
    assert unknown.checks["raw_digest"] is False
    assert unknown.checks["raw_bytes"] is False


def test_reconciliation_alone_does_not_qualify_entry():
    entry = _entry()
    report = reconcile_capture(entry, raw_bytes=RAW, decoded_bytes=DECODED)
    reconciled_only = superseding_entry(
        entry, report, capture_timestamp_utc="2026-12-11T09:00:00Z"
    )
    assert reconciled_only.revision == 2
    assert reconciled_only.supersedes == entry.entry_id
    assert reconciled_only.reconciliation_status == "PASS"
    assert reconciled_only.reconciliation_report_digest == report.report_digest
    assert report.report_digest in reconciled_only.parent_artifact_digests
    assert reconciled_only.qualified() is False
    verified = superseding_entry(
        reconciled_only,
        reconcile_capture(reconciled_only, raw_bytes=RAW, decoded_bytes=DECODED),
        capture_timestamp_utc="2026-12-12T09:00:00Z",
        validation_status="VERIFIED",
    )
    assert verified.qualified() is True


def test_report_for_other_entry_cannot_supersede():
    first = _entry()
    second = _entry(source_reference="synthetic-feed-other")
    report = reconcile_capture(first, raw_bytes=RAW, decoded_bytes=DECODED)
    with pytest.raises(ValueError, match="different evidence entry"):
        superseding_entry(
            second, report, capture_timestamp_utc="2026-12-11T09:00:00Z"
        )


def test_qualification_gate_is_point_in_time_and_fail_closed():
    entry = _entry()
    ledger = ProviderEvidenceLedger([entry])
    with pytest.raises(ProviderQualificationError, match="no qualified"):
        require_qualified_evidence(
            ledger,
            provider_or_exchange="SYNTHETIC-EXCHANGE",
            market_date="2026-12-10",
            as_of_capture_utc="2026-12-12T00:00:00Z",
        )
    report = reconcile_capture(entry, raw_bytes=RAW, decoded_bytes=DECODED)
    ledger = record_reconciliation(
        ledger,
        entry.entry_id,
        report,
        capture_timestamp_utc="2026-12-11T09:00:00Z",
        validation_status="VERIFIED",
    )
    qualified = require_qualified_evidence(
        ledger,
        provider_or_exchange="SYNTHETIC-EXCHANGE",
        market_date="2026-12-10",
        as_of_capture_utc="2026-12-12T00:00:00Z",
    )
    assert len(qualified) == 1
    assert qualified[0].revision == 2
    assert qualified[0].qualified() is True
    with pytest.raises(ProviderQualificationError, match="no qualified"):
        require_qualified_evidence(
            ledger,
            provider_or_exchange="SYNTHETIC-EXCHANGE",
            market_date="2026-12-10",
            as_of_capture_utc="2026-12-10T12:00:00Z",
        )
    with pytest.raises(ProviderQualificationError, match="no qualified"):
        require_qualified_evidence(
            ledger,
            provider_or_exchange="OTHER-EXCHANGE",
            market_date="2026-12-10",
            as_of_capture_utc="2026-12-12T00:00:00Z",
        )
