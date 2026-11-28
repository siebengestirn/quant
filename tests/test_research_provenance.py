"""Fail-closed research provenance tests using only temporary artifacts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_loader_support import load_test_module

ROOT = Path(__file__).resolve().parent.parent
provenance = load_test_module(
    "quant_data_provenance_for_research_test",
    ROOT / "python" / "data_provenance.py",
)
research_provenance = load_test_module(
    "quant_research_provenance_test",
    ROOT / "python" / "research_provenance.py",
)


def _digest(value: object) -> str:
    """Return a canonical SHA-256 digest for test records."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _write_manifest(path: Path, manifest: dict) -> None:
    """Write one canonical manifest to an explicit path."""
    path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )


def _verify(capture: dict):
    """Verify the fixture's manifest against its temporary artifact root."""
    return research_provenance.verify_capture_artifact(
        capture["manifest_path"],
        capture["artifact_root"],
        capture["trust_root"],
    )


@pytest.fixture
def capture(tmp_path):
    """Build a temporary trust root with one byte-matched capture manifest."""
    trust_root = tmp_path / "trust"
    artifact_root = trust_root / "payloads"
    artifact_root.mkdir(parents=True)
    raw = b'{"close": 10.0}'
    decoded = b'{"close":10.0}'
    (artifact_root / "raw.bin").write_bytes(raw)
    (artifact_root / "decoded.bin").write_bytes(decoded)
    manifest = provenance.canonical_provenance(
        artifact_id="capture-1",
        data_classification="PROVIDER_API_CAPTURE",
        provider_or_exchange="UPSTOX",
        source_url="https://api.upstox.com/v2/historical",
        capture_timestamp_utc="2026-11-26T00:00:00Z",
        provider_updated_timestamp="2026-11-25T00:00:00Z",
        market_date="2026-11-26",
        request_parameters="UNKNOWN",
        http_status=200,
        content_type="application/json",
        content_length=len(raw),
        etag="UNKNOWN",
        last_modified="UNKNOWN",
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        decoded_sha256=hashlib.sha256(decoded).hexdigest(),
        schema_version="capture-attestation-v1",
        fetcher_commit="f" * 40,
        transformation_version="v1",
        parent_artifact_digests=[],
        licensing_and_retention_status="RESEARCH_RETAINED",
    )
    manifest["raw_path"] = "raw.bin"
    manifest["decoded_path"] = "decoded.bin"
    manifest["parent_classifications"] = []
    manifest_path = trust_root / "capture.json"
    _write_manifest(manifest_path, manifest)
    return {
        "trust_root": trust_root,
        "artifact_root": artifact_root,
        "manifest": manifest,
        "manifest_path": manifest_path,
        "raw": raw,
        "decoded": decoded,
    }


def test_verifier_accepts_a_byte_matched_manifest(capture):
    """Only recomputed bytes, not declarations, produce a verified artifact."""
    artifact = _verify(capture)
    assert artifact.classification == "PROVIDER_API_CAPTURE"
    assert artifact.verification_status == "VERIFIED"
    assert artifact.raw_sha256 == hashlib.sha256(capture["raw"]).hexdigest()
    assert (
        artifact.decoded_sha256
        == hashlib.sha256(capture["decoded"]).hexdigest()
    )
    assert (
        artifact.manifest_digest
        == hashlib.sha256(capture["manifest_path"].read_bytes()).hexdigest()
    )
    assert artifact.parent_artifact_digests == ()
    assert artifact.parent_classifications == ()


def test_verifier_rejects_one_flipped_byte_in_either_payload(capture):
    """A single changed byte invalidates the corresponding declared digest."""
    raw_path = capture["artifact_root"] / "raw.bin"
    raw = raw_path.read_bytes()
    raw_path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(ValueError, match="raw_path sha256 mismatch"):
        _verify(capture)
    raw_path.write_bytes(raw)

    decoded_path = capture["artifact_root"] / "decoded.bin"
    decoded = decoded_path.read_bytes()
    decoded_path.write_bytes(decoded[:-1] + bytes([decoded[-1] ^ 1]))
    with pytest.raises(ValueError, match="decoded_path sha256 mismatch"):
        _verify(capture)


def test_verifier_rejects_wrong_content_length(capture):
    """A declared byte length must equal the bytes actually read."""
    manifest = dict(capture["manifest"])
    manifest["content_length"] += 1
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match="content_length mismatch"):
        _verify(capture)


def test_verifier_rejects_manifest_outside_the_trust_root(capture, tmp_path):
    """A syntactically valid manifest outside the trust root is not evidence."""
    outside = tmp_path / "outside.json"
    _write_manifest(outside, capture["manifest"])
    with pytest.raises(ValueError, match="strictly contained"):
        research_provenance.verify_capture_artifact(
            outside, capture["artifact_root"], capture["trust_root"]
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("raw_path", "/etc/passwd"),
        ("decoded_path", "/etc/passwd"),
        ("raw_path", "../raw.bin"),
        ("decoded_path", "../decoded.bin"),
        ("raw_path", "nested/../../raw.bin"),
    ],
)
def test_verifier_rejects_absolute_and_traversal_paths(capture, field, value):
    """Manifest path fields must be relative and cannot escape the root."""
    manifest = dict(capture["manifest"])
    manifest[field] = value
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match="relative path"):
        _verify(capture)


def test_verifier_rejects_symlink_escape_from_artifact_root(capture, tmp_path):
    """Resolving symlinks may not move referenced bytes outside the root."""
    outside = tmp_path / "outside.bin"
    outside.write_bytes(capture["raw"])
    link = capture["artifact_root"] / "link.bin"
    link.symlink_to(outside)
    manifest = dict(capture["manifest"])
    manifest["raw_path"] = "link.bin"
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match="strictly contained"):
        _verify(capture)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("http://api.upstox.com/v2/historical", "must use HTTPS"),
        (
            "https://user:pass@api.upstox.com/v2/historical",
            "must not contain credentials",
        ),
        (
            "https://api.upstox.com/v2?token=secret",
            "must not contain a query or fragment",
        ),
        (
            "https://api.upstox.com/v2#fragment",
            "must not contain a query or fragment",
        ),
        ("https://evil.example/v2", "host is not allowlisted"),
    ],
)
def test_verifier_rejects_untrusted_source_urls(capture, url, expected):
    """Only HTTPS, allowlisted hosts and clean URLs can be capture sources."""
    manifest = dict(capture["manifest"])
    manifest["source_url"] = url
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match=expected):
        _verify(capture)


def test_verifier_rejects_unknown_classification(capture):
    """An undeclared classification cannot be promoted to a real source."""
    manifest = dict(capture["manifest"])
    manifest["data_classification"] = "REAL_DATA_RESEARCH"
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match="unknown data_classification"):
        _verify(capture)


def test_verifier_rejects_missing_mandatory_field(capture):
    """Each mandatory provenance field must be explicitly present."""
    manifest = dict(capture["manifest"])
    del manifest["etag"]
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match="missing mandatory field: etag"):
        _verify(capture)


def test_verifier_rejects_unobserved_null_field(capture):
    """An unobserved field must say UNKNOWN instead of inventing a value."""
    manifest = dict(capture["manifest"])
    manifest["last_modified"] = None
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match="must be UNKNOWN"):
        _verify(capture)


def test_verifier_rejects_duplicate_json_keys(capture):
    """Canonical JSON forbids duplicate declarations of the same key."""
    text = capture["manifest_path"].read_text(encoding="utf-8")
    capture["manifest_path"].write_text(
        text.replace('"etag":"UNKNOWN"', '"etag":"UNKNOWN","etag":"x"'),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate manifest key: etag"):
        _verify(capture)


def _artifact(
    digest: str,
    classification: str = "PROVIDER_API_CAPTURE",
    *,
    parents: tuple[str, ...] = (),
    artifact_id: str = "artifact-1",
):
    """Build one verified-artifact value from an explicitly supplied digest."""
    return research_provenance.VerifiedArtifact(
        artifact_id=artifact_id,
        classification=classification,
        provider_or_exchange="UPSTOX",
        source_url="https://api.upstox.com/v2/historical",
        capture_timestamp_utc="2026-11-26T00:00:00Z",
        provider_updated_timestamp="2026-11-25T00:00:00Z",
        market_date="2026-11-26",
        request_parameters="UNKNOWN",
        http_status=200,
        content_type="application/json",
        content_length=len(digest),
        etag="UNKNOWN",
        last_modified="UNKNOWN",
        raw_sha256=digest,
        decoded_sha256=digest,
        schema_version="capture-attestation-v1",
        fetcher_commit="f" * 40,
        transformation_version="v1",
        parent_artifact_digests=(),
        parent_classifications=parents,
        licensing_and_retention_status="RESEARCH_RETAINED",
        manifest_digest="9" * 64,
    )


def _sample_data():
    """Return deterministic history, universe and calendar test records."""
    history = {
        "AAA": [
            {"date": "2026-01-01", "close": 10.0},
            {"date": "2026-01-02", "close": 11.0},
        ]
    }
    universe_records = [{"symbol": "AAA", "status": "ACTIVE"}]
    calendar_records = ["2026-01-01", "2026-01-02"]
    return history, universe_records, calendar_records


def _verified_artifact(name, records, trust_root, artifact_root):
    """Verify one temporary manifest whose decoded bytes equal the records."""
    payload = json.dumps(
        records, sort_keys=True, separators=(",", ":")
    ).encode()
    digest = hashlib.sha256(payload).hexdigest()
    (artifact_root / f"{name}-raw.bin").write_bytes(payload)
    (artifact_root / f"{name}-decoded.bin").write_bytes(payload)
    manifest = provenance.canonical_provenance(
        artifact_id=f"{name}-artifact",
        data_classification="PROVIDER_API_CAPTURE",
        provider_or_exchange="UPSTOX",
        source_url="https://api.upstox.com/v2/historical",
        capture_timestamp_utc="2026-11-26T00:00:00Z",
        provider_updated_timestamp="2026-11-25T00:00:00Z",
        market_date="2026-11-26",
        request_parameters="UNKNOWN",
        http_status=200,
        content_type="application/json",
        content_length=len(payload),
        etag="UNKNOWN",
        last_modified="UNKNOWN",
        raw_sha256=digest,
        decoded_sha256=digest,
        schema_version="capture-attestation-v1",
        fetcher_commit="f" * 40,
        transformation_version="v1",
        parent_artifact_digests=[],
        licensing_and_retention_status="RESEARCH_RETAINED",
    )
    manifest["raw_path"] = f"{name}-raw.bin"
    manifest["decoded_path"] = f"{name}-decoded.bin"
    manifest["parent_classifications"] = []
    manifest_path = trust_root / f"{name}.json"
    _write_manifest(manifest_path, manifest)
    return research_provenance.verify_capture_artifact(
        manifest_path, artifact_root, trust_root
    )


@pytest.fixture
def verified_inputs(tmp_path):
    """Produce three real artifacts from a temporary, non-governed root."""
    trust_root = tmp_path / "trust"
    artifact_root = trust_root / "payloads"
    artifact_root.mkdir(parents=True)
    history, universe_records, calendar_records = _sample_data()
    return {
        "trust_root": trust_root,
        "artifact_root": artifact_root,
        "history": history,
        "universe_records": universe_records,
        "calendar_records": calendar_records,
        "source": _verified_artifact(
            "source", history, trust_root, artifact_root
        ),
        "universe": _verified_artifact(
            "universe", universe_records, trust_root, artifact_root
        ),
        "calendar": _verified_artifact(
            "calendar", calendar_records, trust_root, artifact_root
        ),
    }


def _bind_verified(inputs, *, lineage=None, overrides=None):
    """Bind verifier-produced artifacts with optional tampered replacements."""
    artifacts = dict(
        source_artifact=inputs["source"],
        universe_artifact=inputs["universe"],
        calendar_artifact=inputs["calendar"],
    )
    if overrides:
        artifacts.update(overrides)
    return research_provenance.bind_dataset_evidence(
        inputs["history"],
        universe_records=inputs["universe_records"],
        calendar_records=inputs["calendar_records"],
        canonical_digest=_digest,
        lineage=lineage,
        **artifacts,
    )


def _bind(
    history,
    universe_records,
    calendar_records,
    *,
    source=None,
    universe=None,
    calendar=None,
    lineage=None,
):
    """Bind test records to explicitly supplied, unverified artifacts."""
    source = source or _artifact(_digest(history), artifact_id="source")
    universe = universe or _artifact(
        _digest(universe_records), artifact_id="universe"
    )
    calendar = calendar or _artifact(
        _digest(calendar_records), artifact_id="calendar"
    )
    return research_provenance.bind_dataset_evidence(
        history,
        source_artifact=source,
        universe_artifact=universe,
        calendar_artifact=calendar,
        universe_records=universe_records,
        calendar_records=calendar_records,
        canonical_digest=_digest,
        lineage=lineage,
    )


def test_bind_recomputes_dataset_digest_from_actual_history():
    """The analysed history, not a caller's label, fixes the dataset digest."""
    history, universe_records, calendar_records = _sample_data()
    evidence = _bind(history, universe_records, calendar_records)
    assert evidence.dataset_digest == _digest(history)
    assert evidence.effective_classification == "PROVIDER_API_CAPTURE"
    mutated = {
        symbol: rows + [{"date": "2026-01-03", "close": 12.0}]
        for symbol, rows in history.items()
    }
    changed = _bind(mutated, universe_records, calendar_records)
    assert changed.dataset_digest != evidence.dataset_digest


def test_bind_rejects_mismatched_universe_and_calendar_digests():
    """Universe and calendar digests must match the actual supplied records."""
    history, universe_records, calendar_records = _sample_data()
    universe = _artifact(_digest(universe_records), artifact_id="universe")
    calendar = _artifact(_digest(calendar_records), artifact_id="calendar")
    with pytest.raises(
        ValueError, match="universe digest does not match verified artifact"
    ):
        _bind(
            history,
            [{"symbol": "BBB"}],
            calendar_records,
            universe=universe,
            calendar=calendar,
        )
    with pytest.raises(
        ValueError, match="calendar digest does not match verified artifact"
    ):
        _bind(
            history,
            universe_records,
            ["2026-01-03"],
            universe=universe,
            calendar=calendar,
        )


@pytest.mark.parametrize(
    "parent",
    [
        "SIMULATED_MARKET_DATA",
        "OFFICIAL_PUBLIC_REFERENCE_SNAPSHOT",
        "UNVERIFIED",
        "UNKNOWN",
    ],
)
def test_weakest_parent_demotes_a_real_source(parent):
    """A simulated, reference-only or unknown parent cannot yield a real."""
    history, universe_records, calendar_records = _sample_data()
    source = _artifact(
        _digest(history), parents=(parent,), artifact_id="source"
    )
    evidence = _bind(
        history,
        universe_records,
        calendar_records,
        source=source,
    )
    assert evidence.effective_classification == parent
    assert (
        evidence.effective_classification not in provenance.REAL_SOURCE_CLASSES
    )


def test_weakest_universe_or_calendar_parent_also_demotes():
    """Every contributing artifact, not just the source, sets the floor."""
    history, universe_records, calendar_records = _sample_data()
    universe = _artifact(
        _digest(universe_records),
        parents=("SIMULATED_TEST_FIXTURE",),
        artifact_id="universe",
    )
    calendar = _artifact(
        _digest(calendar_records),
        parents=("OFFICIAL_PUBLIC_REFERENCE_SNAPSHOT",),
        artifact_id="calendar",
    )
    evidence = _bind(
        history,
        universe_records,
        calendar_records,
        universe=universe,
        calendar=calendar,
    )
    assert evidence.effective_classification == "SIMULATED_TEST_FIXTURE"


def _authorization(classification="PROVIDER_API_CAPTURE"):
    """Build an in-test authorization carrying an explicit reference."""
    return provenance.ExperimentAuthorization(
        classification=classification,
        approved_by="test",
        reason="offline temporary artifact fixture",
        approval_reference="approval-1",
    )


def _approve(reference):
    """Approve only the explicit test reference; everything else fails."""
    return reference == "approval-1"


def _record(evidence, classification="REAL_DATA_RESEARCH"):
    """Build a real-looking record from recomputed evidence values."""
    return {
        "experiment_classification": classification,
        "data_classification": "PROVIDER_API_CAPTURE",
        "dataset_digest": evidence.dataset_digest,
        "universe_digest": evidence.universe_digest,
        "calendar_digest": evidence.calendar_digest,
        "source_artifact_digest": evidence.source_artifact_digest,
        "corporate_action_digest": "1" * 64,
        "feature_version_digest": "2" * 64,
        "instrument_registry_digest": "3" * 64,
    }


def _lineage():
    """Return lineage digests matching the test record."""
    return {
        "corporate_action_digest": "1" * 64,
        "feature_version_digest": "2" * 64,
        "instrument_registry_digest": "3" * 64,
    }


def _admit(evidence, record, authorization=None, verifier=None):
    """Run admission with explicit dependency injection."""
    return research_provenance.admission_errors(
        record=record,
        evidence=evidence,
        authorization=authorization or _authorization(),
        approval_verifier=_approve if verifier is None else verifier,
    )


def test_fabricated_production_evidence_is_refused(verified_inputs):
    """Rewriting evidence flags cannot supply the verifier's capability."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    assert evidence.trust_root_is_production is False
    forged = replace(
        evidence,
        trust_root_is_production=True,
        verification_status="VERIFIED",
        verification_tokens=("fabricated",) * 3,
    )
    errors = _admit(forged, _record(forged))
    assert any(
        "verification tokens are not from the trusted verifier" in error
        for error in errors
    )
    assert errors


def test_publicly_constructed_artifact_cannot_admit_real_research():
    """A dataclass-built artifact has no token and grants no trust."""
    history, universe_records, calendar_records = _sample_data()
    evidence = _bind(
        history,
        universe_records,
        calendar_records,
        lineage=_lineage(),
    )
    assert evidence.verification_status == "UNVERIFIED"
    assert evidence.verification_tokens == ("", "", "")
    errors = _admit(evidence, _record(evidence))
    assert any(
        "verification status is 'UNVERIFIED'" in error for error in errors
    )
    assert any(
        "verification tokens are not from the trusted verifier" in error
        for error in errors
    )


@pytest.mark.parametrize("name", ["source", "universe", "calendar"])
def test_changed_verification_token_invalidates_admission(
    verified_inputs, name
):
    """Changing any one artifact's token destroys the evidence capability."""
    artifact = replace(verified_inputs[name], verification_token="tampered")
    evidence = _bind_verified(
        verified_inputs,
        lineage=_lineage(),
        overrides={f"{name}_artifact": artifact},
    )
    assert evidence.verification_status == "UNVERIFIED"
    assert "tampered" in evidence.verification_tokens
    errors = _admit(evidence, _record(evidence))
    assert any(
        "verification tokens are not from the trusted verifier" in error
        for error in errors
    )


def test_mutated_artifact_bytes_fail_reverification(verified_inputs):
    """Re-verifying changed bytes must fail instead of inheriting trust."""
    manifest_path = verified_inputs["trust_root"] / "source.json"
    payload_path = verified_inputs["artifact_root"] / "source-decoded.bin"
    original = payload_path.read_bytes()
    payload_path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with pytest.raises(ValueError, match="decoded_path sha256 mismatch"):
        research_provenance.verify_capture_artifact(
            manifest_path,
            verified_inputs["artifact_root"],
            verified_inputs["trust_root"],
        )


def test_admission_fails_closed_without_external_approval(verified_inputs):
    """The shipped approval verifier refuses even a byte-backed record."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    errors = _admit(
        evidence, _record(evidence), verifier=provenance.fail_closed_approval
    )
    assert any("approval verifier rejected" in error for error in errors)


def test_admission_rejects_a_temporary_trust_root(verified_inputs):
    """Governed production origin is a requirement, not a label."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    assert evidence.trust_root_is_production is False
    errors = _admit(evidence, _record(evidence))
    assert any("production trust root" in error for error in errors)


def test_admission_rejects_a_mismatched_recomputed_digest(verified_inputs):
    """A declared digest that differs from the actual history is refused."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    record = _record(evidence)
    record["dataset_digest"] = "f" * 64
    errors = _admit(evidence, record)
    assert any("dataset_digest mismatch" in error for error in errors)


def test_admission_rejects_mismatched_lineage(verified_inputs):
    """Lineage digests must equal the values bound to the verified inputs."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    record = _record(evidence)
    record["corporate_action_digest"] = "f" * 64
    errors = _admit(evidence, record)
    assert any("lineage digests mismatch" in error for error in errors)


def test_synthetic_and_unverified_records_cannot_be_promoted(verified_inputs):
    """Weak parents, synthetic records and weak authorization stay inadmissible."""
    history, universe_records, calendar_records = _sample_data()
    weak_source = _artifact(
        _digest(history),
        parents=("SIMULATED_MARKET_DATA",),
        artifact_id="source",
    )
    weak_evidence = _bind(
        history,
        universe_records,
        calendar_records,
        source=weak_source,
        lineage=_lineage(),
    )
    errors = _admit(weak_evidence, _record(weak_evidence))
    assert any(
        "evidence classification is not a real source" in error
        for error in errors
    )

    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    synthetic = _admit(
        evidence,
        _record(evidence, classification="SYNTHETIC_OR_UNVERIFIED"),
    )
    assert any(
        "experiment_classification must be" in error for error in synthetic
    )
    weak_auth = _admit(
        evidence,
        _record(evidence),
        authorization=_authorization("SIMULATED_MARKET_DATA"),
    )
    assert any("authorization classification" in error for error in weak_auth)
    unverified = _admit(None, _record(evidence))
    assert any(
        "requires bound dataset evidence" in error for error in unverified
    )


def test_temporary_trust_root_can_never_grant_production_real_admission(
    verified_inputs,
):
    """A test trust root is not a governed root under any verifier."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    assert evidence.verification_status == "VERIFIED"
    assert evidence.trust_root_is_production is False
    for verifier in (_approve, provenance.fail_closed_approval):
        errors = _admit(evidence, _record(evidence), verifier=verifier)
        assert any("production trust root" in error for error in errors)
        assert errors


def test_permissive_verifier_alone_never_admits_temporary_evidence(
    verified_inputs,
):
    """Approval injection cannot replace governed provenance capability."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    errors = _admit(
        evidence, _record(evidence), verifier=lambda _reference: True
    )
    assert any("production trust root" in error for error in errors)
    assert errors
