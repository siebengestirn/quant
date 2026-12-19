"""External evidence manifests, source digests and non-promotion tests."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "contracts" / "evidence-manifest-v1.schema.json"
MANIFESTS = (
    ROOT
    / "governance"
    / "broker-qualification"
    / "upstox-architecture-qualification.json",
    ROOT
    / "governance"
    / "data-qualification"
    / "upstox-private-research-entitlement.json",
)


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_qualification_manifests_validate_without_claiming_acceptance() -> None:
    """Pending evidence is schema-valid and explicitly unattested."""
    schema = _load(SCHEMA_PATH)
    for path in MANIFESTS:
        document = _load(path)
        jsonschema.Draft202012Validator(schema).validate(document)
        assert document["result"].startswith("PENDING")
        assert document["reviewer"] == "UNASSIGNED"
        assert document["review_timestamp"] is None
        assert document["signature_or_attestation"] == "NOT_ATTESTED"
        assert document["limitations"]


def test_manifest_schema_rejects_missing_required_evidence() -> None:
    """An incomplete artifact cannot become a valid evidence manifest."""
    schema = _load(SCHEMA_PATH)
    document = _load(MANIFESTS[0])
    invalid = copy.deepcopy(document)
    del invalid["source_commit"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(invalid)
    invalid = copy.deepcopy(document)
    invalid["source_commit"] = "z" * 40
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(invalid)


def test_external_reference_files_match_pinned_digests() -> None:
    """Primary source captures are complete and byte-identical to the manifest."""
    manifest = _load(ROOT / "governance" / "external-references" / "manifest.json")
    assert len(manifest["documents"]) == 5
    for document in manifest["documents"]:
        path = ROOT / document["path"]
        assert path.is_file()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == document["sha256"]
        assert document["evidence_class"] == "EXTERNAL_PUBLIC_REFERENCE"
        assert document["limitations"]
    assert (ROOT / "governance" / "external-references" / "INSP77559.pdf").read_bytes().startswith(b"%PDF")


def test_upstox_policy_preserves_private_use_and_redistribution_boundary() -> None:
    """Policy evidence supports private research but never public redistribution."""
    policy = (
        ROOT / "governance" / "external-references" / "upstox-api-usage-policy.html"
    ).read_text(encoding="utf-8")
    assert "Keep raw and normalised data long term" in policy
    assert "For your own private use only" in policy
    assert "Redistribute raw market data to third parties" in policy
    rates = (
        ROOT / "governance" / "external-references" / "upstox-rate-limiting.html"
    ).read_text(encoding="utf-8")
    assert "Orders, regular algos" in rates
    assert "Orders, SEBI-registered algos" in rates


def test_evidence_categories_cannot_promote_each_other() -> None:
    """Local tests and external documents never self-promote to acceptance."""
    taxonomy = _load(ROOT / "governance" / "evidence-taxonomy.json")
    assert {entry["id"] for entry in taxonomy["categories"]} == {
        "local_implementation",
        "local_qualification",
        "external_qualification",
        "independent_acceptance",
    }
    assert all(entry["promotes_to"] == [] for entry in taxonomy["categories"])
    assert taxonomy["route_disposition"] == "NO_ROUTE"


def test_provider_register_improves_provenance_without_faking_qualification() -> None:
    """Unresolved provider fields remain explicitly unverified and not run."""
    register = _load(ROOT / "governance" / "provider-evidence-register.json")
    upstox = next(
        entry
        for entry in register["entries"]
        if entry["provider_or_exchange"] == "upstox"
    )
    assert upstox["entitlement_ref"] == (
        "governance/data-qualification/upstox-private-research-entitlement.json"
    )
    assert (ROOT / upstox["entitlement_ref"]).is_file()
    assert upstox["licensing_and_retention_status"].endswith(
        "SUBJECT_TO_ACCOUNT_CONFIRMATION"
    )
    assert upstox["fetcher_commit"] == "UNKNOWN"
    assert upstox["validation_status"] == "UNVERIFIED"
    assert upstox["reconciliation_status"] == "NOT_RUN"
