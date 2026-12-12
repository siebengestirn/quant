"""Independent digest/structure checks for authenticated registry vectors."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "contracts/fixtures/instrument-registry-revision.json").read_text())
VECTORS = json.loads((ROOT / "tests/fixtures/signed-artifacts/vectors-v1.json").read_text())["vectors"]
BY_NAME = {vector["name"]: vector for vector in VECTORS}

spec = importlib.util.spec_from_file_location(
    "signed_artifact_vector_generator",
    ROOT / "scripts/generate_signed_artifact_vectors.py",
)
generator = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(generator)


def canonical(value: dict) -> bytes:
    # The governed registry fixture is deliberately ASCII/integer-only. Pretty
    # JSON and map insertion order therefore cannot change these digest bytes.
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def payload_artifact(vector: dict) -> dict:
    artifact = {key: value for key, value in vector["artifact"].items() if key not in {"public_key_hex", "signature_hex"}}
    artifact["nonce"] = bytes.fromhex(artifact.pop("nonce_hex"))
    return artifact


def test_signed_release_contains_exact_registry_and_payload_digest() -> None:
    vector = BY_NAME["valid_registry_release"]
    artifact = payload_artifact(vector)
    assert artifact["payload"] == {"registry": FIXTURE["revision"]}
    assert hashlib.sha256(generator.encode(artifact)).hexdigest() == vector["context"]["expected_payload_sha256"]


def test_registry_revision_and_resolution_digests_match_independent_bytes() -> None:
    revision = FIXTURE["revision"]
    unsigned = {key: value for key, value in revision.items() if key != "registry_revision_digest"}
    assert hashlib.sha256(canonical(unsigned)).hexdigest() == revision["registry_revision_digest"]
    proof = FIXTURE["expected_proof"]
    unsigned_proof = {key: value for key, value in proof.items() if key != "identity_resolution_digest"}
    assert hashlib.sha256(canonical(unsigned_proof)).hexdigest() == proof["identity_resolution_digest"]


def test_signed_semantic_failures_are_not_cryptographic_failures() -> None:
    invalid = BY_NAME["signed_registry_with_invalid_revision"]
    revision = invalid["artifact"]["payload"]["registry"]
    unsigned = {key: value for key, value in revision.items() if key != "registry_revision_digest"}
    assert invalid["expected"] is True  # Generic COSE vector is valid.
    assert hashlib.sha256(canonical(unsigned)).hexdigest() != revision["registry_revision_digest"]
    unknown = BY_NAME["signed_registry_with_unknown_payload_field"]
    assert unknown["expected"] is True
    assert set(unknown["artifact"]["payload"]) == {"registry", "unrecognised"}
