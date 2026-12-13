#!/usr/bin/env python3
"""Generate independent COSE/Ed25519 signed-artefact test vectors (TEST ONLY)."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "signed-artifacts" / "vectors-v1.json"


def arg(major: int, value: int) -> bytes:
    if value < 24:
        return bytes([major << 5 | value])
    if value <= 0xFF:
        return bytes([major << 5 | 24, value])
    if value <= 0xFFFF:
        return bytes([major << 5 | 25]) + value.to_bytes(2, "big")
    if value <= 0xFFFFFFFF:
        return bytes([major << 5 | 26]) + value.to_bytes(4, "big")
    return bytes([major << 5 | 27]) + value.to_bytes(8, "big")


def bstr(value: bytes) -> bytes:
    return arg(2, len(value)) + value


def text(value: str) -> bytes:
    raw = value.encode("utf-8")
    return arg(3, len(raw)) + raw


def encode(value):
    if value is None:
        return b"\xf6"
    if value is True:
        return b"\xf5"
    if value is False:
        return b"\xf4"
    if isinstance(value, int):
        return arg(0, value) if value >= 0 else arg(1, -1 - value)
    if isinstance(value, str):
        return text(value)
    if isinstance(value, bytes):
        return bstr(value)
    if isinstance(value, (list, tuple)):
        return arg(4, len(value)) + b"".join(encode(item) for item in value)
    if isinstance(value, dict):
        def key_bytes(key):
            return encode(key) if isinstance(key, int) else text(key)
        fields = sorted(value.items(), key=lambda item: (len(key_bytes(item[0])), key_bytes(item[0])))
        return arg(5, len(fields)) + b"".join(key_bytes(key) + encode(item) for key, item in fields)
    raise TypeError(f"unsupported deterministic CBOR value: {type(value)!r}")


PRIVATE = Ed25519PrivateKey.from_private_bytes(bytes.fromhex("01" * 32))
PUBLIC = PRIVATE.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
NOW = 1_750_000_000_000_000_000
BASE = {
    "artifact_type": "ROUTE_PERMISSION",
    "schema_version": 1,
    "issuer": "nirnay-test-operations-authority",
    "key_id": "route-test-key-1",
    "audience": "nirnay-execution-test",
    "issued_at_ns": 1_600_000_000_000_000_000,
    "not_before_ns": 1_600_000_000_000_000_000,
    "expires_at_ns": 1_800_000_000_000_000_000,
    "nonce": bytes.fromhex("30313233343536373839616263646566"),
    "policy_revision": "route-policy-test-v1",
    "revocation_epoch": 5,
    "payload": {
        "legal_entity": "test-legal-entity",
        "account_id": "test-account",
        "broker": "upstox",
        "venue": "NSE",
        "segment": "NSE_EQ",
        "algorithm_id": "a" * 64,
        "data_rights_id": "test-data-rights",
        "approval_id": "test-approval",
        "approval_bundle_sha256": "b" * 64,
        "trusted_root_revision": "5",
        "status": "LIVE_AUTHORISED",
        "approvers": ["test-approver-1", "test-approver-2"],
        "instrument_scope": ["NSE-CASH-14cfc95d85251914eae612536c350312"],
        "order_types": ["LIMIT", "MARKET"],
        "time_in_force": ["DAY", "IOC"],
        "product": "D",
        "max_notional_paise": 1_000_000,
        "valid_from_utc_ns": 1_600_000_000_000_000_000,
        "expires_at_utc_ns": 1_800_000_000_000_000_000,
        "fencing_epoch": 7,
    },
}
TRUSTED = {
    "route-test-key-1": {
        "public_key_hex": PUBLIC,
        "issuer": "nirnay-test-operations-authority",
        "purpose": "ROUTE_PERMISSION",
        "audiences": ["nirnay-execution-test"],
        "revoked_at_epoch": 0,
    },
    "registry-test-key-1": {
        "public_key_hex": PUBLIC,
        "issuer": "nirnay-test-operations-authority",
        "purpose": "INSTRUMENT_REGISTRY_RELEASE",
        "audiences": ["nirnay-execution-test"],
        "revoked_at_epoch": 0,
    },
    "risk-test-key-1": {
        "public_key_hex": PUBLIC,
        "issuer": "nirnay-test-operations-authority",
        "purpose": "RISK_AUTHORIZATION",
        "audiences": ["nirnay-execution-test"],
        "revoked_at_epoch": 0,
    },
}
CONTEXT = {
    "trusted_keys": TRUSTED,
    "expected_type": "ROUTE_PERMISSION",
    "expected_issuer": "nirnay-test-operations-authority",
    "expected_audience": "nirnay-execution-test",
    "expected_policy_revision": "route-policy-test-v1",
    "max_validity_ns": 300_000_000_000_000_000,
    "current_revocation_epoch": 5,
    "now_utc_ns": NOW,
    "consumed_nonces": [],
}


def signing_bytes(artifact: dict) -> bytes:
    return encode(["Signature1", encode({1: -8}), b"", encode(artifact)])


def sign(artifact: dict) -> dict:
    result = copy.deepcopy(artifact)
    result["public_key_hex"] = PUBLIC
    result["signature_hex"] = PRIVATE.sign(signing_bytes(artifact)).hex()
    return result


def vector(name: str, artifact: dict, expected: bool, *, context=None, reason="", payload_for_digest=None) -> dict:
    signed = sign(artifact)
    signed["nonce_hex"] = signed.pop("nonce").hex()
    actual_context = copy.deepcopy(context or CONTEXT)
    actual_context["expected_payload_sha256"] = hashlib.sha256(encode(payload_for_digest or BASE)).hexdigest()
    return {
        "name": name,
        "expected": expected,
        "reason": reason,
        "artifact": signed,
        "artifact_type": artifact["artifact_type"],
        "payload_cbor_hex": encode(artifact).hex(),
        "signing_payload_hex": signing_bytes(artifact).hex(),
        "tagged_cose_sign1_hex": (b"\xd2" + arg(4, 4) + bstr(encode({1: -8})) + b"\xa0" + bstr(encode(artifact)) + bstr(bytes.fromhex(signed["signature_hex"]))).hex(),
        "context": actual_context,
    }


def canonical_json(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def json_digest(domain: bytes, value: dict, *, nul: bool = True) -> str:
    return hashlib.sha256(domain + (b"\0" if nul else b"") + canonical_json(value)).hexdigest()


def route_permission_digest(artifact: dict) -> str:
    # V1 compatibility: the historical C++ prefix is a C string and therefore
    # contains no trailing NUL. Preserve the persisted digest contract exactly.
    return json_digest(b"NIRNAY-ROUTE-PERMISSION-V1", artifact["payload"], nul=False)


def risk_artifact(proof: dict, suffix: str, nonce: bytes, sequence_override=None, working_sequence=None) -> dict:
    proposal = {
        "canonical_instrument_id": proof["canonical_instrument_id"],
        "client_order_id": "signed-" + suffix,
        "contract_revision": "v1",
        "created_at_utc_ns": proof["known_at_utc_ns"],
        "currency": "INR",
        "expires_at_utc_ns": BASE["expires_at_ns"],
        "instrument_registry_revision": proof["registry_revision_digest"],
        "instrument_resolution_proof_sha256": proof["identity_resolution_digest"],
        "instrument_resolution_proof": proof,
        "provider_instrument_id": proof["provider_instrument_id"],
        "market_date": proof["market_date"],
        "limit_price_paise": 10_000,
        "listing_id": proof["listing_id"],
        "max_notional_paise": 10_000,
        "order_type": "LIMIT",
        "product": "D",
        "proposal_id": "signed-admission-" + suffix,
        "quantity": 1,
        "side": "BUY",
        "strategy_artifact_sha256": "a" * 64,
        "time_in_force": "DAY",
    }
    sequence = sequence_override or {"stored-1": 1, "stored-2": 2, "stored-3": 3}[suffix]
    working_sequence = working_sequence or sequence
    working_orders = []
    for previous in range(1, working_sequence):
        previous_suffix = f"stored-{previous}"
        working_orders.append({
            "canonical_instrument_id": proof["canonical_instrument_id"],
            "max_notional_paise": 10_000,
            "order_id": "signed-admission-" + previous_suffix,
            "remaining_quantity": 1,
            "side": "BUY",
            "status": "WORKING",
            "strategy_artifact_sha256": "a" * 64,
        })
    snapshot = {
        "account_id": "test-account",
        "available_cash_paise": 1_000_000,
        "broker": "upstox",
        "captured_at_utc_ns": NOW + sequence - 1,
        "complete_order_census": True,
        "complete_position_census": True,
        "currency": "INR",
        "expires_at_utc_ns": BASE["expires_at_ns"],
        "legal_entity": "test-legal-entity",
        "positions": [],
        "reconciled_at_utc_ns": NOW + sequence - 2,
        "snapshot_version": f"account-snapshot-test-v{sequence}",
        "source_evidence_sha256": "e" * 63 + str(sequence),
        "working_orders": working_orders,
    }
    policy = {
        "max_gross_notional_paise": 1_000_000,
        "max_instrument_notional_paise": 1_000_000,
        "max_mark_age_ns": 1,
        "max_order_notional_paise": 1_000_000,
        "max_strategy_notional_paise": 1_000_000,
        "min_free_cash_paise": 0,
        "policy_version": "risk-policy-test-v1",
    }
    snapshot_digest = json_digest(b"NIRNAY-ACCOUNT-EXPOSURE-SNAPSHOT-V1", snapshot)
    policy_digest = json_digest(b"NIRNAY-CUMULATIVE-EXPOSURE-POLICY-V1", policy)
    proposal_digest = json_digest(b"NIRNAY-ORDER-PROPOSAL-V2", proposal)
    route_digest = route_permission_digest(BASE)
    working_buy = (working_sequence - 1) * 10_000
    free_before = 1_000_000 - working_buy
    decision = {
        "account_snapshot_sha256": snapshot_digest,
        "policy_sha256": policy_digest,
        "free_cash_after_paise": free_before - 10_000,
        "free_cash_before_paise": free_before,
        "policy_version": policy["policy_version"],
        "post_gross_notional_paise": working_buy + 10_000,
        "post_instrument_notional_paise": working_buy + 10_000,
        "post_strategy_notional_paise": working_buy + 10_000,
        "proposal_sha256": proposal_digest,
        "reservation_cash_paise": 10_000,
        "reservation_sell_quantity": 0,
        "route_permission_sha256": route_digest,
        "working_buy_notional_paise": working_buy,
    }
    payload = {
        "authorization_id": "signed-risk-" + suffix,
        "proposal_sha256": proposal_digest,
        "route_permission_sha256": route_digest,
        "risk_policy_version": policy["policy_version"],
        "account_snapshot": snapshot,
        "exposure_policy": policy,
        "market_data_watermark": "market-watermark-test-v1",
        "authorization_expires_at_utc_ns": BASE["expires_at_ns"],
        "exposure_decision_sha256": json_digest(b"NIRNAY-EXPOSURE-DECISION-V1", decision),
        "reservation_cash_paise": 10_000,
        "reservation_sell_quantity": 0,
    }
    return {**BASE, "artifact_type": "RISK_AUTHORIZATION", "key_id": "risk-test-key-1",
            "nonce": nonce, "policy_revision": "risk-policy-test-v1", "payload": payload}


def main() -> None:
    vectors = [
        vector("valid_route_permission", BASE, True),
        vector("changed_account_rejected", {**BASE, "payload": {**BASE["payload"], "account_id": "other-account"}}, False),
        vector("changed_audience_rejected", {**BASE, "audience": "other-service"}, False),
        vector("wrong_issuer_rejected", {**BASE, "issuer": "untrusted-issuer"}, False),
        vector("wrong_key_purpose_rejected", {**BASE, "artifact_type": "RISK_AUTHORIZATION"}, False),
        vector("unknown_key_rejected", {**BASE, "key_id": "unknown-key"}, False),
        vector("expired_rejected", {**BASE, "expires_at_ns": NOW - 1}, False),
        vector("not_yet_valid_rejected", {**BASE, "not_before_ns": NOW + 1}, False),
        vector("revoked_key_rejected", BASE, False, context={**CONTEXT, "trusted_keys": {**TRUSTED, "route-test-key-1": {**TRUSTED["route-test-key-1"], "revoked_at_epoch": 4}}}),
        vector("stale_revocation_snapshot_rejected", {**BASE, "revocation_epoch": 6}, False),
        vector("changed_algorithm_rejected", BASE, False),
        vector("noncanonical_payload_rejected", {**BASE, "payload": {**BASE["payload"], "legal_entity": "tampered"}}, False),
        vector("duplicate_nonce_rejected", {**BASE, "artifact_type": "RISK_AUTHORIZATION", "key_id": "risk-test-key-1", "policy_revision": "risk-policy-test-v1"}, False, context={**CONTEXT, "expected_type": "RISK_AUTHORIZATION", "expected_policy_revision": "risk-policy-test-v1", "consumed_nonces": ["RISK_AUTHORIZATION|nirnay-test-operations-authority|nirnay-execution-test|" + BASE["nonce"].hex()]}),
        vector("reused_authorization_for_other_proposal_rejected", {**BASE, "payload": {**BASE["payload"], "order_digest": "different-proposal"}}, False),
        vector("registry_revision_substitution_rejected", {**BASE, "payload": {**BASE["payload"], "registry_revision": "other-revision"}}, False),
        vector("instrument_listing_substitution_rejected", {**BASE, "payload": {**BASE["payload"], "instrument_scope": ["OTHER-LISTING"]}}, False),
        vector("risk_policy_substitution_rejected", {**BASE, "policy_revision": "other-policy"}, False),
        vector("account_snapshot_substitution_rejected", {**BASE, "payload": {**BASE["payload"], "account_snapshot": "other-snapshot"}}, False),
    ]
    limit_only = copy.deepcopy(BASE)
    limit_only["payload"]["order_types"] = ["LIMIT"]
    limit_only["payload"]["time_in_force"] = ["DAY"]
    vectors.append(vector("valid_limit_day_route_permission", limit_only, True, payload_for_digest=limit_only))
    duplicate_approvers = copy.deepcopy(BASE)
    duplicate_approvers["payload"]["approvers"] = ["test-approver-1", "test-approver-1"]
    vectors.append(vector("signed_route_with_duplicate_approvers", duplicate_approvers, True, payload_for_digest=duplicate_approvers))
    single_approver = copy.deepcopy(BASE)
    single_approver["payload"]["approvers"] = ["test-approver-1"]
    vectors.append(vector("signed_route_with_single_approver", single_approver, True, payload_for_digest=single_approver))
    historical_broker = copy.deepcopy(BASE)
    historical_broker["payload"]["broker"] = "fyers"
    vectors.append(vector("signed_route_with_historical_only_broker", historical_broker, True, payload_for_digest=historical_broker))
    wrong_root = copy.deepcopy(BASE)
    wrong_root["payload"]["trusted_root_revision"] = "6"
    vectors.append(vector("signed_route_with_wrong_trust_root", wrong_root, True, payload_for_digest=wrong_root))
    unknown_route_field = copy.deepcopy(BASE)
    unknown_route_field["payload"]["unrecognised"] = "fail-closed"
    vectors.append(vector("signed_route_with_unknown_payload_field", unknown_route_field, True, payload_for_digest=unknown_route_field))
    excessive_route_lifetime = copy.deepcopy(BASE)
    excessive_route_lifetime["payload"]["expires_at_utc_ns"] = excessive_route_lifetime["expires_at_ns"] + 1
    vectors.append(vector("signed_route_with_excessive_lifetime", excessive_route_lifetime, True, payload_for_digest=excessive_route_lifetime))
    rotated = {**BASE, "revocation_epoch": 6}
    vectors.insert(1, vector("rotated_route_permission", rotated, True, context={**CONTEXT, "current_revocation_epoch": 6}, payload_for_digest=rotated))
    registry_fixture = json.loads((ROOT / "contracts/fixtures/instrument-registry-revision.json").read_text())
    registry_document = registry_fixture["revision"]
    registry_context = {**CONTEXT, "expected_type": "INSTRUMENT_REGISTRY_RELEASE", "expected_policy_revision": "registry-policy-test-v1"}
    registry = {**BASE, "artifact_type": "INSTRUMENT_REGISTRY_RELEASE", "key_id": "registry-test-key-1", "nonce": bytes.fromhex("30313233343536373839616263646567"), "policy_revision": "registry-policy-test-v1", "payload": {"registry": registry_document}}
    vectors.insert(1, vector("valid_registry_release", registry, True, context=registry_context, payload_for_digest=registry))
    invalid_registry = copy.deepcopy(registry)
    invalid_registry["payload"]["registry"]["registry_revision_digest"] = "0" * 64
    vectors.insert(2, vector("signed_registry_with_invalid_revision", invalid_registry, True, context=registry_context, payload_for_digest=invalid_registry))
    extra_registry_payload = copy.deepcopy(registry)
    extra_registry_payload["payload"]["unrecognised"] = "fail-closed"
    vectors.insert(3, vector("signed_registry_with_unknown_payload_field", extra_registry_payload, True, context=registry_context, payload_for_digest=extra_registry_payload))
    risk = risk_artifact(registry_fixture["expected_proof"], "stored-1", bytes.fromhex("30313233343536373839616263646568"))
    risk_context = {**CONTEXT, "expected_type": "RISK_AUTHORIZATION", "expected_policy_revision": "risk-policy-test-v1"}
    vectors.insert(2, vector("valid_risk_authorization", risk, True, context=risk_context, payload_for_digest=risk))
    risk_second = risk_artifact(registry_fixture["expected_proof"], "stored-2", bytes.fromhex("30313233343536373839616263646569"))
    vectors.insert(3, vector("valid_risk_authorization_second", risk_second, True, context=risk_context, payload_for_digest=risk_second))
    risk_replayed = risk_artifact(registry_fixture["expected_proof"], "stored-3", bytes.fromhex("30313233343536373839616263646568"))
    vectors.insert(4, vector("replayed_nonce_risk_authorization", risk_replayed, True, context=risk_context, payload_for_digest=risk_replayed))
    stale_snapshot = risk_artifact(registry_fixture["expected_proof"], "stored-3", bytes.fromhex("3031323334353637383961626364656a"), sequence_override=1)
    vectors.insert(5, vector("stale_snapshot_risk_authorization", stale_snapshot, True, context=risk_context, payload_for_digest=stale_snapshot))
    missing_census = risk_artifact(registry_fixture["expected_proof"], "stored-3", bytes.fromhex("3031323334353637383961626364656b"), sequence_override=3, working_sequence=2)
    vectors.insert(6, vector("missing_census_risk_authorization", missing_census, True, context=risk_context, payload_for_digest=missing_census))
    for item in vectors:
        if item["name"] in {"valid_route_permission", "valid_limit_day_route_permission"}:
            item["route_permission_sha256"] = route_permission_digest(item["artifact"])
        if item["name"] == "changed_algorithm_rejected":
            item["artifact"]["signature_hex"] = "00" * 64
            item["tagged_cose_sign1_hex"] = item["tagged_cose_sign1_hex"][:-128] + ("00" * 64)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"schema": "signed-artifact-test-vectors-v1", "test_only": True, "vectors": vectors}, indent=2) + "\n")
    print(f"wrote {OUT} with {len(vectors)} independent vectors")


if __name__ == "__main__":
    main()
