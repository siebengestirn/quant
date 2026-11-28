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
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _canonical_bytes(value: object) -> bytes:
    """Serialize one test record as canonical UTF-8 JSON bytes."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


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
    assert not hasattr(artifact, "verification_token")
    assert artifact.trust_root == str(capture["trust_root"])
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
            "credential-like key",
        ),
        (
            "https://api.upstox.com/v2#fragment",
            "must not contain a fragment",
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


@pytest.mark.parametrize(
    "url",
    [
        "https://api-t1.fyers.in/v2/history",
        "https://api-t1.fyers.in/v2/history?limit=100&symbol=AAA",
        "https://api.upstox.com/v2/historical?interval=day&fields=close",
    ],
)
def test_verifier_accepts_documented_host_and_clean_query(capture, url):
    """Clean query parameters and the documented FYERS host are accepted."""
    manifest = dict(capture["manifest"])
    manifest["source_url"] = url
    _write_manifest(capture["manifest_path"], manifest)
    assert _verify(capture).source_url == url


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "access_token",
        "app_id",
        "key",
        "secret",
        "password",
        "auth",
        "TOKEN",
        "%61ccess_token",
    ],
)
def test_verifier_rejects_credential_query_keys(capture, key):
    """Credential-like keys are refused even when percent-encoded."""
    manifest = dict(capture["manifest"])
    manifest["source_url"] = f"https://api.upstox.com/v2?{key}=value"
    _write_manifest(capture["manifest_path"], manifest)
    with pytest.raises(ValueError, match="credential-like key"):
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


def _bind_verified(
    inputs,
    *,
    lineage=None,
    overrides=None,
    normalise=None,
    raw_bytes=None,
):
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
        normalise=normalise,
        raw_bytes=raw_bytes,
        **artifacts,
    )


def test_bind_without_normalise_leaves_transformation_unverified(
    verified_inputs,
):
    """No supplied normalisation means no raw-to-canonical claim."""
    evidence = _bind_verified(verified_inputs)
    assert evidence.transformation_verified is False


def test_bind_marks_matching_transformation_chain_verified(verified_inputs):
    """Matching raw bytes and dataset digest record a verified chain."""
    evidence = _bind_verified(
        verified_inputs,
        normalise=lambda value: value,
        raw_bytes=_canonical_bytes(verified_inputs["history"]),
    )
    assert evidence.transformation_verified is True
    assert evidence.dataset_digest == _digest(verified_inputs["history"])


def test_bind_marks_unrelated_raw_payload_unverified(verified_inputs):
    """An unrelated raw payload cannot verify the analysed dataset."""
    evidence = _bind_verified(
        verified_inputs,
        lineage=_lineage(),
        normalise=lambda value: value,
        raw_bytes=b'{"unrelated":true}',
    )
    assert evidence.transformation_verified is False
    assert evidence.dataset_digest == _digest(verified_inputs["history"])
    assert evidence.effective_classification == "PROVIDER_API_CAPTURE"


def test_bind_requires_raw_bytes_when_normalise_is_supplied(verified_inputs):
    """A chain check without raw bytes fails closed."""
    with pytest.raises(ValueError, match="raw_bytes is required"):
        _bind_verified(verified_inputs, normalise=lambda value: value)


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


def _admit(
    evidence, record, authorization=None, *, attestation=None, signature=None
):
    """Run the offline draft helper with no in-process verifier."""
    return research_provenance.offline_admission_draft_errors(
        record=record,
        evidence=evidence,
        authorization=authorization or _authorization(),
        attestation=attestation,
        signature=signature,
    )


def _attestation_payload(record, evidence, authorization=None):
    """Shape one external decision payload bound to the supplied data."""
    authorization = authorization or _authorization()
    return {
        "decision": "ADMIT_REAL_DATA_RESEARCH",
        "approval_reference": authorization.approval_reference,
        "record_digest": _digest(record),
        "dataset_digest": (
            evidence.dataset_digest if evidence is not None else "UNKNOWN"
        ),
        "source_artifact_digest": (
            evidence.source_artifact_digest
            if evidence is not None
            else "UNKNOWN"
        ),
    }


def test_admission_alias_is_offline_only(verified_inputs):
    """The legacy name delegates to the draft helper and grants nothing."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    record = _record(evidence)
    authorization = _authorization()
    assert "empty result is NOT admission" in (
        research_provenance.admission_errors.__doc__
    )
    assert research_provenance.admission_errors(
        record=record, evidence=evidence, authorization=authorization
    ) == research_provenance.offline_admission_draft_errors(
        record=record, evidence=evidence, authorization=authorization
    )


def test_fabricated_production_evidence_is_refused(verified_inputs):
    """No evidence field can declare production trust in-process."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    assert not hasattr(evidence, "trust_root_is_production")
    assert not hasattr(evidence, "verification_status")
    assert not hasattr(evidence, "verification_tokens")
    forged = replace(
        evidence,
        source_artifact_id="forged",
        source_artifact_digest="f" * 64,
        manifest_digests=("f" * 64,) * 3,
    )
    record = _record(forged)
    record["source_artifact_digest"] = "e" * 64
    errors = _admit(forged, record)
    assert any("source_artifact_digest mismatch" in e for e in errors)
    assert any("external attestation key is unavailable" in e for e in errors)


def test_publicly_constructed_artifact_cannot_admit_real_research():
    """A dataclass-built artifact has no token and grants no trust."""
    history, universe_records, calendar_records = _sample_data()
    source = _artifact(_digest(history), artifact_id="source")
    assert not hasattr(source, "verification_token")
    evidence = _bind(
        history,
        universe_records,
        calendar_records,
        source=source,
        lineage=_lineage(),
    )
    errors = _admit(evidence, _record(evidence))
    assert any("external attestation key is unavailable" in e for e in errors)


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


def test_attestation_key_is_environment_only(monkeypatch):
    """A key is read from the environment and never from the repository."""
    env = research_provenance.ATTESTATION_KEY_ENV
    assert not hasattr(research_provenance, "_VERIFIER_TOKEN")
    monkeypatch.delenv(env, raising=False)
    assert research_provenance.load_attestation_key() is None
    monkeypatch.setenv(env, "not-a-hex-key")
    assert research_provenance.load_attestation_key() is None
    monkeypatch.setenv(env, "ab" * 32)
    assert research_provenance.load_attestation_key() == bytes.fromhex(
        "ab" * 32
    )


def test_hmac_sign_and_verify_round_trip(monkeypatch):
    """Canonical JSON is signed and verified with the same external key."""
    monkeypatch.setenv(research_provenance.ATTESTATION_KEY_ENV, "cd" * 32)
    key = research_provenance.load_attestation_key()
    assert key is not None
    payload = {"decision": "ADMIT_REAL_DATA_RESEARCH", "fold": 3}
    signature = research_provenance.sign_attestation(payload, key)
    assert provenance.is_sha256_hex(signature)
    assert research_provenance.verify_attestation(payload, signature, key)
    other_key = bytes.fromhex("ef" * 32)
    assert (
        research_provenance.verify_attestation(payload, signature, other_key)
        is False
    )


def test_no_attestation_key_fails_closed(monkeypatch, verified_inputs):
    """An absent key blocks admission and verification."""
    monkeypatch.delenv(research_provenance.ATTESTATION_KEY_ENV, raising=False)
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    assert research_provenance.load_attestation_key() is None
    errors = _admit(evidence, _record(evidence))
    assert any("external attestation key is unavailable" in e for e in errors)
    payload = _attestation_payload(_record(evidence), evidence)
    signature = research_provenance.sign_attestation(
        payload, bytes.fromhex("ab" * 32)
    )
    assert (
        research_provenance.verify_attestation(payload, signature, None)
        is False
    )
    with pytest.raises(ValueError, match="attestation key"):
        research_provenance.sign_attestation(payload, None)


def test_tampered_attestation_is_rejected(monkeypatch, verified_inputs):
    """Neither a changed payload nor a changed signature verifies."""
    monkeypatch.setenv(research_provenance.ATTESTATION_KEY_ENV, "12" * 32)
    key = research_provenance.load_attestation_key()
    assert key is not None
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    record = _record(evidence)
    payload = _attestation_payload(record, evidence)
    signature = research_provenance.sign_attestation(payload, key)
    assert research_provenance.verify_attestation(payload, signature, key)
    tampered = dict(payload, decision="ALLOW_WITHOUT_VERIFICATION")
    assert (
        research_provenance.verify_attestation(tampered, signature, key)
        is False
    )
    errors = _admit(evidence, record, attestation=tampered, signature=signature)
    assert any("signature is invalid" in e for e in errors)
    signed_tampered = research_provenance.sign_attestation(tampered, key)
    errors = _admit(
        evidence, record, attestation=tampered, signature=signed_tampered
    )
    assert any("decision mismatch" in e for e in errors)
    assert (
        research_provenance.verify_attestation(payload, "0" * 64, key) is False
    )
    errors = _admit(evidence, record, attestation=payload, signature="0" * 64)
    assert any("signature is invalid" in e for e in errors)


def test_admission_rejects_a_temporary_trust_root(verified_inputs):
    """Trust-root paths are facts for an external verifier, not flags."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    assert all(
        research_provenance.is_production_trust_root(root) is False
        for root in evidence.trust_roots
    )
    errors = _admit(evidence, _record(evidence))
    assert any("external attestation key is unavailable" in e for e in errors)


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
    verified_inputs, monkeypatch
):
    """A test trust root and an environment key cannot qualify bytes here."""
    monkeypatch.setenv(research_provenance.ATTESTATION_KEY_ENV, "34" * 32)
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    record = _record(evidence)
    errors = _admit(evidence, record)
    assert any("external attestation signature is missing" in e for e in errors)
    assert errors
    assert all(
        research_provenance.is_production_trust_root(root) is False
        for root in evidence.trust_roots
    )


def test_permissive_verifier_alone_never_admits_temporary_evidence(
    verified_inputs,
):
    """No boolean callback or injected verifier can replace an attestation."""
    evidence = _bind_verified(verified_inputs, lineage=_lineage())
    record = _record(evidence)
    assert not hasattr(research_provenance, "admit_with_verifier")
    errors = _admit(evidence, record)
    assert any("external attestation key is unavailable" in e for e in errors)
    assert errors


def _canonical_payload_bytes(value: bytes) -> bytes:
    """Canonicalize one decoded JSON payload for digest tests."""
    return json.dumps(
        json.loads(value), sort_keys=True, separators=(",", ":")
    ).encode()


def _chain_digest(value: bytes) -> str:
    """Digest the canonical JSON representation of one byte payload."""
    return hashlib.sha256(_canonical_payload_bytes(value)).hexdigest()


def _strip_json_spaces(value: bytes) -> bytes:
    """Apply a deterministic normalization that removes JSON whitespace."""
    return value.replace(b" ", b"")


def test_transformation_chain_accepts_declared_normalisation():
    """Matching raw bytes, canonical bytes and digest prove the chain."""
    raw = b'{ "close": 10.0 }'
    canonical = b'{"close":10.0}'
    expected = _chain_digest(canonical)
    result = research_provenance.verify_transformation_chain(
        raw, canonical, _strip_json_spaces, _chain_digest, expected
    )
    assert result == expected


def test_transformation_chain_rejects_unrelated_raw_bytes():
    """Unrelated raw bytes cannot borrow a valid-looking dataset digest."""
    raw = b'{"unrelated":true}'
    canonical = b'{"close":10.0}'
    expected = _chain_digest(canonical)
    with pytest.raises(ValueError, match="transformation chain mismatch"):
        research_provenance.verify_transformation_chain(
            raw, canonical, lambda value: value, _chain_digest, expected
        )
    with pytest.raises(ValueError, match="digest mismatch"):
        research_provenance.verify_transformation_chain(
            raw, raw, lambda value: value, _chain_digest, expected
        )
    with pytest.raises(ValueError, match="digest mismatch"):
        research_provenance.verify_transformation_chain(
            raw, raw, lambda value: value, _chain_digest, "f" * 64
        )
    with pytest.raises(ValueError, match="must be bytes"):
        research_provenance.verify_transformation_chain(
            raw.decode(), raw, lambda value: value, _chain_digest, expected
        )
