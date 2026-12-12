"""Independent Python verification of the COSE/Ed25519 golden vectors."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import importlib.util

ROOT = Path(__file__).resolve().parents[1]

_generator_spec = importlib.util.spec_from_file_location(
    "signed_artifact_vector_generator",
    ROOT / "scripts" / "generate_signed_artifact_vectors.py",
)
_generator = importlib.util.module_from_spec(_generator_spec)
_generator_spec.loader.exec_module(_generator)
encode = _generator.encode

VECTORS = json.loads((ROOT / "tests" / "fixtures" / "signed-artifacts" / "vectors-v1.json").read_text())["vectors"]


def signing_bytes(artifact: dict) -> bytes:
    return encode(["Signature1", encode({1: -8}), b"", encode(artifact)])


def payload_artifact(vector: dict) -> dict:
    artifact = {key: value for key, value in vector["artifact"].items() if key not in {"public_key_hex", "signature_hex"}}
    artifact["nonce"] = bytes.fromhex(artifact.pop("nonce_hex"))
    return artifact


def semantic_verify(vector: dict) -> None:
    artifact = payload_artifact(vector)
    context = vector["context"]
    assert artifact["schema_version"] == 1
    assert artifact["artifact_type"] == context["expected_type"]
    assert artifact["issuer"] == context["expected_issuer"]
    assert artifact["audience"] == context["expected_audience"]
    assert artifact["policy_revision"] == context["expected_policy_revision"]
    assert len(artifact["nonce"]) == 16
    assert artifact["issued_at_ns"] <= artifact["not_before_ns"] < artifact["expires_at_ns"]
    assert context["now_utc_ns"] >= artifact["not_before_ns"]
    assert context["now_utc_ns"] < artifact["expires_at_ns"]
    assert context["now_utc_ns"] >= artifact["issued_at_ns"]
    assert artifact["expires_at_ns"] - artifact["not_before_ns"] <= context["max_validity_ns"]
    assert artifact["revocation_epoch"] == context["current_revocation_epoch"]
    assert hashlib.sha256(encode(artifact)).hexdigest() == context["expected_payload_sha256"]
    key = context["trusted_keys"][artifact["key_id"]]
    assert key["issuer"] == artifact["issuer"]
    assert key["purpose"] == artifact["artifact_type"]
    assert artifact["audience"] in key["audiences"]
    assert not key["revoked_at_epoch"] or key["revoked_at_epoch"] > context["current_revocation_epoch"]
    if artifact["artifact_type"] == "RISK_AUTHORIZATION":
        scope = "|".join((artifact["artifact_type"], artifact["issuer"], artifact["audience"], artifact["nonce"].hex()))
        assert scope not in context["consumed_nonces"]
    public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(key["public_key_hex"]))
    public_key.verify(bytes.fromhex(vector["artifact"]["signature_hex"]), signing_bytes(artifact))


@pytest.mark.parametrize("vector", VECTORS, ids=lambda vector: vector["name"])
def test_vector_matches_independent_python_verifier(vector: dict) -> None:
    assert encode(payload_artifact(vector)).hex() == vector["payload_cbor_hex"]
    assert signing_bytes(payload_artifact(vector)).hex() == vector["signing_payload_hex"]
    if vector["expected"]:
        semantic_verify(vector)
    else:
        with pytest.raises((AssertionError, InvalidSignature, KeyError, ValueError)):
            semantic_verify(vector)
