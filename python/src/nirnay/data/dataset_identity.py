"""Versioned dataset identity sidecars bound to immutable registry proofs."""

from __future__ import annotations

import json
from pathlib import Path

from nirnay.identity.identity import (
    ResolutionProof,
    canonical_json,
    contract_digest,
    sha256_hex,
)

SIDECAR_NAME = "identity.json"
SIDECAR_VERSION = "dataset-identity-v1"


def sidecar_payload(manifest_bytes: bytes, proof: ResolutionProof) -> dict:
    proof_document = proof.as_dict()
    return {
        "dataset_manifest_sha256": sha256_hex(manifest_bytes),
        "identity_contract_digest": contract_digest(),
        "identity_resolution_proof": proof_document,
        "registry_revision_digest": proof.registry_revision_digest,
        "schema_version": SIDECAR_VERSION,
    }


def write_identity_sidecar(
    manifest_path: Path,
    proof: ResolutionProof,
    revision,
    *,
    output_path: Path | None = None,
) -> Path:
    """Validate a proof and write its dataset sidecar atomically enough for review."""
    from nirnay.identity.identity import verify_resolution_proof

    verify_resolution_proof(proof, revision)
    payload = sidecar_payload(manifest_path.read_bytes(), proof)
    payload["identity_sidecar_digest"] = sha256_hex(canonical_json(payload))
    destination = output_path or manifest_path.with_name(SIDECAR_NAME)
    destination.write_bytes(canonical_json(payload) + b"\n")
    return destination


def read_identity_sidecar(
    manifest_path: Path,
    revision,
    *,
    sidecar_path: Path | None = None,
) -> dict:
    """Verify manifest, revision and proof binding before returning the sidecar."""
    from nirnay.identity.identity import verify_resolution_proof

    source = sidecar_path or manifest_path.with_name(SIDECAR_NAME)
    payload = json.loads(source.read_text(encoding="utf-8"))
    expected = sidecar_payload(manifest_path.read_bytes(), _proof(payload))
    unsigned = {
        key: value
        for key, value in payload.items()
        if key != "identity_sidecar_digest"
    }
    if unsigned != expected:
        raise ValueError("dataset identity sidecar content mismatch")
    if payload["identity_sidecar_digest"] != sha256_hex(
        canonical_json({key: value for key, value in payload.items() if key != "identity_sidecar_digest"})
    ):
        raise ValueError("identity sidecar digest mismatch")
    proof = _proof(payload)
    verify_resolution_proof(proof, revision)
    return payload


def _proof(payload: dict) -> ResolutionProof:
    document = payload["identity_resolution_proof"]
    return ResolutionProof(
        canonical_instrument_id=document["canonical_instrument_id"],
        exchange=document["exchange"],
        segment=document["segment"],
        instrument_class=document["instrument_class"],
        identity_contract_digest=document["identity_contract_digest"],
        identity_definition_digest=document["identity_definition_digest"],
        listing_id=document["listing_id"],
        listing_observation_digest=document["listing_observation_digest"],
        provider=document["provider"],
        provider_instrument_id=document["provider_instrument_id"],
        provider_mapping_observation_digest=document[
            "provider_mapping_observation_digest"
        ],
        registry_revision_digest=document["registry_revision_digest"],
        identity_resolution_digest=document["identity_resolution_digest"],
        market_date=document["market_date"],
        known_at_utc_ns=document["known_at_utc_ns"],
        resolution_status=document["resolution_status"],
    )
