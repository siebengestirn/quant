"""Independent structural checks for trust-root fixtures (not production roots)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def digest(document: dict) -> str:
    body = {key: value for key, value in document.items() if key != "snapshot_digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_snapshot_digest_and_rotation() -> None:
    v5 = json.loads((ROOT / "tests/fixtures/trust-root/snapshot-v5.json").read_text())
    v6 = json.loads((ROOT / "tests/fixtures/trust-root/snapshot-v6.json").read_text())
    assert digest(v5) == v5["snapshot_digest"]
    assert digest(v6) == v6["snapshot_digest"]
    assert v6["epoch"] > v5["epoch"]


def test_revoked_key_and_duplicate_selector() -> None:
    revoked = json.loads((ROOT / "tests/fixtures/trust-root/snapshot-v7-revoked.json").read_text())
    assert revoked["keys"][0]["revoked_at_epoch"] == 6
    duplicate = json.loads((ROOT / "tests/fixtures/trust-root/snapshot-duplicate-key.json").read_text())
    selectors = [f'{entry["issuer"]}|{entry["key_id"]}' for entry in duplicate["keys"]]
    assert len(selectors) != len(set(selectors))


def test_unknown_field_and_digest_substitution_rejected() -> None:
    unknown = json.loads((ROOT / "tests/fixtures/trust-root/snapshot-unknown-field.json").read_text())
    assert "unexpected" in unknown
    valid = json.loads((ROOT / "tests/fixtures/trust-root/snapshot-v5.json").read_text())
    valid["snapshot_digest"] = "0" * 64
    assert digest(valid) != valid["snapshot_digest"]
