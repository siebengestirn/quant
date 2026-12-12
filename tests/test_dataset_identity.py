from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource
from test_instrument_identity import registry_fixture

from nirnay.data.dataset_identity import (
    read_identity_sidecar,
    write_identity_sidecar,
)
from nirnay.identity.identity import resolve_provider_instrument

ROOT = Path(__file__).resolve().parents[1]


def test_identity_sidecar_binds_manifest_revision_and_proof(tmp_path: Path) -> None:
    _expected, revision = registry_fixture()
    proof = resolve_provider_instrument(
        revision, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"dataset":"immutable"}\n', encoding="utf-8")
    sidecar = write_identity_sidecar(manifest, proof, revision)
    payload = read_identity_sidecar(manifest, revision)
    assert payload["identity_resolution_proof"] == proof.as_dict()
    schema = json.loads(
        (ROOT / "contracts" / "dataset-identity-v1.schema.json").read_text()
    )
    registry_schema = json.loads(
        (ROOT / "contracts" / "instrument-registry-v2.schema.json").read_text()
    )
    schemas = Registry().with_resource(
        "urn:nirnay:instrument-registry:2", Resource.from_contents(registry_schema)
    )
    validator = Draft202012Validator(schema, registry=schemas)
    validator.validate(payload)
    with pytest.raises(ValidationError):
        validator.validate(dict(payload, identity_resolution_proof={}))
    manifest.write_text('{"dataset":"changed"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="content mismatch"):
        read_identity_sidecar(manifest, revision)
    manifest.write_text('{"dataset":"immutable"}\n', encoding="utf-8")
    payload["identity_sidecar_digest"] = "0" * 64
    sidecar.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="digest mismatch"):
        read_identity_sidecar(manifest, revision)
