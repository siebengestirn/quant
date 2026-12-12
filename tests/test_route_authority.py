"""Independent structural and digest checks for signed route authority vectors."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((ROOT / "tests/fixtures/signed-artifacts/vectors-v1.json").read_text())["vectors"]
BY_NAME = {vector["name"]: vector for vector in VECTORS}
EXPECTED_FIELDS = {
    "legal_entity", "account_id", "broker", "venue", "segment", "product",
    "algorithm_id", "data_rights_id", "approval_id", "approval_bundle_sha256",
    "trusted_root_revision", "status", "approvers", "instrument_scope",
    "order_types", "time_in_force", "max_notional_paise", "valid_from_utc_ns",
    "expires_at_utc_ns", "fencing_epoch",
}


def digest(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    # V1's persisted C++ prefix has no trailing NUL; do not silently re-key it.
    return hashlib.sha256(b"NIRNAY-ROUTE-PERMISSION-V1" + encoded).hexdigest()


def test_route_digest_and_exact_payload_contract() -> None:
    vector = BY_NAME["valid_route_permission"]
    payload = vector["artifact"]["payload"]
    assert set(payload) == EXPECTED_FIELDS
    assert digest(payload) == vector["route_permission_sha256"]
    assert payload["trusted_root_revision"] == str(vector["context"]["current_revocation_epoch"])
    assert len(payload["approvers"]) == len(set(payload["approvers"])) == 2
    assert payload["algorithm_id"] == "a" * 64
    assert payload["approval_bundle_sha256"] == "b" * 64


def test_signed_route_semantic_negative_vectors_remain_distinct() -> None:
    duplicate = BY_NAME["signed_route_with_duplicate_approvers"]
    single = BY_NAME["signed_route_with_single_approver"]
    historical = BY_NAME["signed_route_with_historical_only_broker"]
    wrong_root = BY_NAME["signed_route_with_wrong_trust_root"]
    unknown = BY_NAME["signed_route_with_unknown_payload_field"]
    excessive = BY_NAME["signed_route_with_excessive_lifetime"]
    for vector in (duplicate, single, historical, wrong_root, unknown, excessive):
        assert vector["expected"] is True  # COSE validity is not route authority.
    assert len(set(duplicate["artifact"]["payload"]["approvers"])) == 1
    assert len(single["artifact"]["payload"]["approvers"]) == 1
    assert historical["artifact"]["payload"]["broker"] == "fyers"
    assert wrong_root["artifact"]["payload"]["trusted_root_revision"] != str(wrong_root["context"]["current_revocation_epoch"])
    assert set(unknown["artifact"]["payload"]) == EXPECTED_FIELDS | {"unrecognised"}
    assert excessive["artifact"]["payload"]["expires_at_utc_ns"] > excessive["artifact"]["expires_at_ns"]


def test_restricted_route_is_explicit() -> None:
    vector = BY_NAME["valid_limit_day_route_permission"]
    payload = vector["artifact"]["payload"]
    assert payload["order_types"] == ["LIMIT"]
    assert payload["time_in_force"] == ["DAY"]
    assert digest(payload) == vector["route_permission_sha256"]
