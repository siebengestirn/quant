"""Versioned dataset identity sidecars bound to immutable registry proofs."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from nirnay.contracts.canonical_json import strict_json_loads
from nirnay.errors import ValidationError
from nirnay.identity.identity import (
    RegistryRecord,
    RegistryRevision,
    ResolutionProof,
    canonical_json,
    contract_digest,
    sha256_hex,
    validate_revision,
    verify_resolution_proof,
)

SIDECAR_NAME = "identity.json"
SIDECAR_VERSION = "dataset-identity-v1"
SIDECAR_VERSION_V2 = "dataset-identity-v2"
V2_FIELDS = frozenset(
    {
        "schema_version",
        "dataset_manifest_bytes_sha256",
        "identity_contract_digest",
        "registry_revision_digest",
        "registry_source_sha256",
        "identity_resolution_proofs",
        "calendar",
        "corporate_actions",
        "identity_sidecar_digest",
    }
)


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
    document = payload.get("identity_resolution_proof", payload)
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


@dataclass(frozen=True, slots=True)
class DatasetIdentityEvidence:
    """Inputs required to publish one atomically bound v2 dataset sidecar."""

    revision: RegistryRevision
    proofs: tuple[ResolutionProof, ...]
    registry_source_path: Path
    calendar_source_path: Path
    corporate_action_source_path: Path


def registry_revision_from_dict(document: object) -> RegistryRevision:
    """Decode and validate one registry revision or its revision envelope."""
    if not isinstance(document, Mapping):
        raise ValueError("instrument registry revision must be an object")
    body = document.get("revision", document)
    if not isinstance(body, Mapping):
        raise ValueError("instrument registry revision envelope is invalid")
    records = body.get("records")
    if not isinstance(records, list):
        raise ValueError("instrument registry records must be a list")
    try:
        revision = RegistryRevision(
            records=tuple(RegistryRecord(**row) for row in records),
            identity_contract_digest=body["identity_contract_digest"],
            registry_revision_digest=body["registry_revision_digest"],
            resolver_algorithm_version=body["resolver_algorithm_version"],
            registry_version=body["registry_version"],
        )
    except (KeyError, TypeError) as exc:
        raise ValueError("instrument registry revision is malformed") from exc
    validate_revision(revision)
    return revision


def load_registry_revision(path: str | Path) -> RegistryRevision:
    """Load a registry revision through the strict duplicate-rejecting decoder."""
    source = Path(path)
    if source.is_symlink() or not source.is_file():
        raise ValueError("instrument registry source is missing or redirected")
    try:
        document = strict_json_loads(source.read_bytes())
    except ValidationError as exc:
        raise ValueError("instrument registry source has invalid JSON") from exc
    except (OSError, ValueError) as exc:
        raise ValueError("instrument registry source is unreadable") from exc
    return registry_revision_from_dict(document)


def proof_key(proof: ResolutionProof) -> tuple[str, str, str, int, str, str]:
    """Return the unique row-level identity boundary for one resolution proof."""
    return (
        proof.provider,
        proof.provider_instrument_id,
        proof.market_date,
        proof.known_at_utc_ns,
        proof.canonical_instrument_id,
        proof.listing_id,
    )


def _ordered_proofs(
    proofs: Iterable[ResolutionProof], revision: RegistryRevision
) -> tuple[ResolutionProof, ...]:
    ordered = tuple(sorted(proofs, key=proof_key))
    if not ordered:
        raise ValueError("dataset identity v2 requires resolution proofs")
    keys = [proof_key(proof) for proof in ordered]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate dataset identity resolution proof")
    for proof in ordered:
        if proof.registry_revision_digest != revision.registry_revision_digest:
            raise ValueError("identity proof uses the wrong registry revision")
        verify_resolution_proof(proof, revision)
    return ordered


def sidecar_payload_v2(
    manifest_bytes: bytes,
    proofs: Iterable[ResolutionProof],
    revision: RegistryRevision,
    *,
    registry_source_path: Path,
    calendar_source_path: Path,
    corporate_action_source_path: Path,
    corporate_action_binding: Mapping[str, object] | None = None,
) -> dict:
    """Build the complete unsigned v2 identity and revision binding."""
    from nirnay.data.corporate_actions import load_ledger
    from nirnay.data.exchange_calendar import parse_calendar

    for path in (
        registry_source_path,
        calendar_source_path,
        corporate_action_source_path,
    ):
        if path.is_symlink() or not path.is_file():
            raise ValueError("dataset identity evidence is missing or redirected")
    source_revision = load_registry_revision(registry_source_path)
    if source_revision.as_dict() != revision.as_dict():
        raise ValueError("registry source differs from the resolved revision")
    ordered = _ordered_proofs(proofs, revision)
    calendar_bytes = calendar_source_path.read_bytes()
    calendar = parse_calendar(calendar_bytes)
    action_source_sha256 = sha256_hex(corporate_action_source_path.read_bytes())
    if corporate_action_binding is None:
        ledger = load_ledger(corporate_action_source_path)
        action_binding = {
            "event_count": len(ledger.events),
            "ledger_digest": ledger.digest,
            "source_sha256": action_source_sha256,
        }
    else:
        if set(corporate_action_binding) != {
            "event_count",
            "ledger_digest",
            "source_sha256",
        }:
            raise ValueError("coordinated corporate-action binding is invalid")
        action_binding = dict(corporate_action_binding)
        if (
            type(action_binding["event_count"]) is not int
            or action_binding["event_count"] < 0
            or action_binding["source_sha256"] != action_source_sha256
            or len(str(action_binding["ledger_digest"])) != 64
        ):
            raise ValueError("coordinated corporate-action binding differs")
    return {
        "schema_version": SIDECAR_VERSION_V2,
        "dataset_manifest_bytes_sha256": sha256_hex(manifest_bytes),
        "identity_contract_digest": contract_digest(),
        "registry_revision_digest": revision.registry_revision_digest,
        "registry_source_sha256": sha256_hex(registry_source_path.read_bytes()),
        "identity_resolution_proofs": [proof.as_dict() for proof in ordered],
        "calendar": {
            "captured_at": calendar.captured_at,
            "document_digest": calendar.digest,
            "source_reference": calendar.source_reference,
            "source_sha256": sha256_hex(calendar_bytes),
        },
        "corporate_actions": action_binding,
    }


def _v2_digest(payload: Mapping) -> str:
    unsigned = {
        key: value
        for key, value in payload.items()
        if key != "identity_sidecar_digest"
    }
    return sha256_hex(canonical_json(unsigned))


def write_identity_sidecar_v2(
    manifest_path: Path,
    proofs: Iterable[ResolutionProof],
    revision: RegistryRevision,
    *,
    registry_source_path: Path,
    calendar_source_path: Path,
    corporate_action_source_path: Path,
    corporate_action_binding: Mapping[str, object] | None = None,
    output_path: Path | None = None,
) -> Path:
    """Write an atomic-publication v2 sidecar beside a staged manifest."""
    payload = sidecar_payload_v2(
        manifest_path.read_bytes(),
        proofs,
        revision,
        registry_source_path=registry_source_path,
        calendar_source_path=calendar_source_path,
        corporate_action_source_path=corporate_action_source_path,
        corporate_action_binding=corporate_action_binding,
    )
    payload["identity_sidecar_digest"] = _v2_digest(payload)
    destination = output_path or manifest_path.with_name(SIDECAR_NAME)
    with destination.open("xb") as stream:
        stream.write(canonical_json(payload) + b"\n")
    return destination


def read_identity_sidecar_v2(
    manifest_path: Path, revision: RegistryRevision, *, sidecar_path: Path | None = None
) -> dict:
    """Verify v2 manifest, registry, proof and sidecar-digest bindings."""
    source = sidecar_path or manifest_path.with_name(SIDECAR_NAME)
    if source.is_symlink() or not source.is_file():
        raise ValueError("dataset identity v2 sidecar is missing or redirected")
    try:
        payload = strict_json_loads(source.read_bytes())
    except ValidationError as exc:
        raise ValueError("dataset identity v2 sidecar has invalid JSON") from exc
    if not isinstance(payload, dict) or set(payload) != V2_FIELDS:
        raise ValueError("dataset identity v2 sidecar has an invalid shape")
    if payload["schema_version"] != SIDECAR_VERSION_V2:
        raise ValueError("unsupported dataset identity sidecar version")
    if payload["dataset_manifest_bytes_sha256"] != sha256_hex(
        manifest_path.read_bytes()
    ):
        raise ValueError("dataset identity v2 manifest byte digest mismatch")
    if payload["identity_contract_digest"] != contract_digest():
        raise ValueError("dataset identity contract digest mismatch")
    if payload["registry_revision_digest"] != revision.registry_revision_digest:
        raise ValueError("dataset identity registry revision mismatch")
    documents = payload["identity_resolution_proofs"]
    if not isinstance(documents, list):
        raise ValueError("dataset identity proofs must be a list")
    try:
        proofs = tuple(_proof(document) for document in documents)
    except (KeyError, TypeError) as exc:
        raise ValueError("dataset identity proof is malformed") from exc
    ordered = _ordered_proofs(proofs, revision)
    if list(documents) != [proof.as_dict() for proof in ordered]:
        raise ValueError("dataset identity proofs are not canonically ordered")
    if payload["identity_sidecar_digest"] != _v2_digest(payload):
        raise ValueError("dataset identity v2 sidecar digest mismatch")
    return payload
