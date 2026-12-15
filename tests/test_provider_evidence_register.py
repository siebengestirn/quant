"""Provider evidence register tests for NP-02 qualification evidence."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from nirnay.contracts.provider_evidence import (
    ProviderEvidenceEntry,
    validate_entry,
)
from nirnay.data.provider_evidence import (
    ProviderEvidenceLedger,
    entry_from_snapshot_pin,
    ledger_from_dict,
    register_from_snapshot_pins,
)

ROOT = Path(__file__).resolve().parents[1]
SHA_A = "a" * 64
SHA_B = "b" * 64


def valid_entry(**changes) -> ProviderEvidenceEntry:
    """Build one valid synthetic evidence entry."""
    values = {
        "provider_or_exchange": "SYNTHETIC-EXCHANGE",
        "source_url": "https://example.invalid/feed.json",
        "source_reference": "synthetic-feed-2026-12-10",
        "data_classification": "OFFICIAL_PUBLIC_REFERENCE_SNAPSHOT",
        "capture_timestamp_utc": "2026-12-10T09:00:00Z",
        "market_date": "2026-12-10",
        "entitlement_ref": "",
        "licensing_and_retention_status": "UNKNOWN",
        "raw_sha256": SHA_A,
        "decoded_sha256": SHA_B,
        "schema_version": "synthetic-v1",
        "fetcher_commit": "UNKNOWN",
        "original_bytes": 10,
        "decoded_bytes": 10,
        "validation_status": "UNVERIFIED",
        "reconciliation_status": "NOT_RUN",
        "reconciliation_report_digest": "UNKNOWN",
        "parent_artifact_digests": (),
        "revision": 1,
        "supersedes": None,
    }
    values.update(changes)
    return ProviderEvidenceEntry(**values)


def test_entry_digest_is_content_bound_and_deterministic():
    """Entry identity binds every field and is stable across rebuilds."""
    first = valid_entry()
    second = valid_entry()
    assert first.entry_id == second.entry_id
    changed = valid_entry(market_date="2026-12-11")
    assert changed.entry_id != first.entry_id
    document = first.to_dict()
    tampered = dict(document)
    tampered["market_date"] = "2026-12-12"
    assert any(
        "content digest" in error for error in validate_entry(tampered)
    )


def test_scoped_evidence_binding_is_content_bound_and_validated():
    scope = {
        "provider": "upstox",
        "product": "daily-candles",
        "venue": "NSE",
        "segment": "NSE_EQ",
    }
    entry = valid_entry(dataset_scope=scope, evidence_role="REGISTRY")
    assert entry.entry_id != valid_entry().entry_id
    document = entry.to_dict()
    assert validate_entry(document) == []
    restored = ledger_from_dict(
        {"schema_version": 1, "entries": [document]}
    ).entries[0]
    assert restored.dataset_scope == scope
    assert restored.evidence_role == "REGISTRY"
    for field, value in (
        ("evidence_role", "OTHER"),
        ("evidence_role", []),
        ("dataset_scope", {"provider": "upstox"}),
        ("dataset_scope", None),
    ):
        broken = copy.deepcopy(document)
        broken[field] = value
        assert validate_entry(broken), (field, value)


def test_unverified_snapshot_entry_never_qualifies():
    """Reference snapshots register honestly but cannot qualify."""
    entry = valid_entry()
    assert validate_entry(entry.to_dict()) == []
    assert entry.qualified() is False
    ledger = ProviderEvidenceLedger([entry])
    assert ledger.qualified_entries() == ()


def test_fully_qualified_entry_requires_every_gate():
    """Each qualification gate downgrades independently."""
    qualified = valid_entry(
        data_classification="EXCHANGE_OFFICIAL_CAPTURE",
        entitlement_ref="ENTITLEMENT-1",
        licensing_and_retention_status="RETAIN_OK",
        validation_status="VERIFIED",
        reconciliation_status="PASS",
        reconciliation_report_digest=SHA_B,
        fetcher_commit="f" * 64,
    )
    assert qualified.qualified() is True
    base = {
        "data_classification": "EXCHANGE_OFFICIAL_CAPTURE",
        "entitlement_ref": "ENTITLEMENT-1",
        "licensing_and_retention_status": "RETAIN_OK",
        "validation_status": "VERIFIED",
        "reconciliation_status": "PASS",
        "reconciliation_report_digest": SHA_B,
        "fetcher_commit": "f" * 64,
    }
    for changes in (
        {"data_classification": "OFFICIAL_PUBLIC_REFERENCE_SNAPSHOT"},
        {"entitlement_ref": ""},
        {"licensing_and_retention_status": "UNKNOWN"},
        {"validation_status": "UNVERIFIED"},
        {"reconciliation_status": "NOT_RUN"},
        {"raw_sha256": "UNKNOWN"},
        {"decoded_sha256": "UNKNOWN"},
        {"reconciliation_report_digest": "UNKNOWN"},
        {"fetcher_commit": "UNKNOWN"},
        {"entitlement_ref": "UNKNOWN"},
        {"licensing_and_retention_status": "DENIED"},
    ):
        downgraded = valid_entry(**{**base, **changes})
        assert downgraded.qualified() is False, changes


def test_ledger_rejects_duplicates_and_bad_supersession():
    """Append-only integrity: duplicates and broken chains are refused."""
    first = valid_entry()
    ledger = ProviderEvidenceLedger([first])
    with pytest.raises(ValueError, match="duplicate"):
        ledger.append(first)
    orphan = valid_entry(revision=2, supersedes=SHA_A)
    with pytest.raises(ValueError, match="supersedes unknown"):
        ledger.append(orphan)
    successor = valid_entry(
        capture_timestamp_utc="2026-12-11T09:00:00Z",
        market_date="2026-12-11",
        revision=2,
        supersedes=first.entry_id,
    )
    extended = ledger.append(successor)
    assert extended.digest != ledger.digest
    with pytest.raises(ValueError, match="revision must follow"):
        ledger.append(
            valid_entry(revision=3, supersedes=first.entry_id)
        )


def test_as_known_selects_latest_revision_per_lineage():
    """Point-in-time selection never sees future captures."""
    first = valid_entry()
    successor = valid_entry(
        capture_timestamp_utc="2026-12-11T09:00:00Z",
        revision=2,
        supersedes=first.entry_id,
    )
    ledger = ProviderEvidenceLedger([first, successor])
    assert ledger.as_known("2026-12-10T12:00:00Z") == (first,)
    assert ledger.as_known("2026-12-12T00:00:00Z") == (successor,)


def test_validate_entry_rejects_malformed_fields():
    """Malformed digests, timestamps, and statuses fail validation."""
    document = valid_entry().to_dict()
    for name, bad in (
        ("raw_sha256", "not-a-digest"),
        ("capture_timestamp_utc", "2026-12-10 09:00:00"),
        ("market_date", "2026-13-40"),
        ("validation_status", "LOOKS_FINE"),
        ("revision", 0),
    ):
        broken = copy.deepcopy(document)
        broken[name] = bad
        assert validate_entry(broken), name


def test_governed_register_matches_snapshot_pins():
    """The committed register rebuilds from pins with a matching digest."""
    pins = json.loads(
        (ROOT / "governance" / "instrument-master-snapshots.json").read_text(
            encoding="utf-8"
        )
    )["snapshots"]
    rebuilt = register_from_snapshot_pins(pins)
    document = json.loads(
        (ROOT / "governance" / "provider-evidence-register.json").read_text(
            encoding="utf-8"
        )
    )
    ledger = ledger_from_dict(document)
    assert ledger.digest == rebuilt.digest == document["register_digest"]
    assert len(ledger.entries) == len(pins)
    assert ledger.qualified_entries() == ()
    for entry in ledger.entries:
        assert entry.validation_status == "UNVERIFIED"
        assert entry.reconciliation_status == "NOT_RUN"
    pin_entry = entry_from_snapshot_pin(pins[0])
    assert pin_entry.raw_sha256 == pins[0]["original_sha256"]
    assert pin_entry.decoded_sha256 == pins[0]["decoded_sha256"]


def test_missing_source_url_is_validation_error_not_keyerror():
    document = valid_entry().to_dict()
    del document["source_url"]
    assert "source_url must be a string" in validate_entry(document)
    blank = valid_entry().to_dict()
    blank["source_reference"] = "  "
    assert any("source_reference" in error for error in validate_entry(blank))


def test_ledger_rejects_forks_and_forward_references():
    first = valid_entry()
    successor_a = valid_entry(
        capture_timestamp_utc="2026-12-11T09:00:00Z",
        market_date="2026-12-11",
        revision=2,
        supersedes=first.entry_id,
    )
    successor_b = valid_entry(
        capture_timestamp_utc="2026-12-11T10:00:00Z",
        market_date="2026-12-11",
        revision=2,
        supersedes=first.entry_id,
        source_reference="synthetic-feed-fork",
    )
    with pytest.raises(ValueError, match="superseded by multiple"):
        ProviderEvidenceLedger([first, successor_a, successor_b])
    with pytest.raises(ValueError, match="supersedes unknown"):
        ProviderEvidenceLedger([successor_a, first])


def test_as_known_follows_supersession_across_source_reference_change():
    first = valid_entry()
    successor = valid_entry(
        capture_timestamp_utc="2026-12-11T09:00:00Z",
        market_date="2026-12-11",
        revision=2,
        supersedes=first.entry_id,
        source_reference="synthetic-feed-renamed",
    )
    ledger = ProviderEvidenceLedger([first, successor])
    assert ledger.as_known("2026-12-12T00:00:00Z") == (successor,)
