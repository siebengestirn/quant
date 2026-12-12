"""Independent cumulative checks for signed risk-authorization vectors."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((ROOT / "tests/fixtures/signed-artifacts/vectors-v1.json").read_text())["vectors"]
BY_NAME = {vector["name"]: vector for vector in VECTORS}


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def digest(domain: bytes, value: dict) -> str:
    return hashlib.sha256(domain + b"\0" + canonical(value)).hexdigest()


def test_cumulative_snapshots_and_exposure_decisions() -> None:
    cases = (
        ("valid_risk_authorization", 1),
        ("valid_risk_authorization_second", 2),
        ("replayed_nonce_risk_authorization", 3),
    )
    for name, sequence in cases:
        artifact = BY_NAME[name]["artifact"]
        payload = artifact["payload"]
        snapshot = payload["account_snapshot"]
        policy = payload["exposure_policy"]
        assert len(snapshot["working_orders"]) == sequence - 1
        assert snapshot["snapshot_version"] == f"account-snapshot-test-v{sequence}"
        assert snapshot["captured_at_utc_ns"] == 1_750_000_000_000_000_000 + sequence - 1
        working = sum(order["max_notional_paise"] for order in snapshot["working_orders"] if order["side"] == "BUY")
        assert working == (sequence - 1) * 10_000
        free_before = snapshot["available_cash_paise"] - working
        decision = {
            "account_snapshot_sha256": digest(b"NIRNAY-ACCOUNT-EXPOSURE-SNAPSHOT-V1", snapshot),
            "policy_sha256": digest(b"NIRNAY-CUMULATIVE-EXPOSURE-POLICY-V1", policy),
            "free_cash_after_paise": free_before - payload["reservation_cash_paise"],
            "free_cash_before_paise": free_before,
            "policy_version": policy["policy_version"],
            "post_gross_notional_paise": working + payload["reservation_cash_paise"],
            "post_instrument_notional_paise": working + payload["reservation_cash_paise"],
            "post_strategy_notional_paise": working + payload["reservation_cash_paise"],
            "proposal_sha256": payload["proposal_sha256"],
            "reservation_cash_paise": payload["reservation_cash_paise"],
            "reservation_sell_quantity": payload["reservation_sell_quantity"],
            "route_permission_sha256": payload["route_permission_sha256"],
            "working_buy_notional_paise": working,
        }
        assert digest(b"NIRNAY-EXPOSURE-DECISION-V1", decision) == payload["exposure_decision_sha256"]


def test_nonce_namespace_and_account_negative_variants() -> None:
    first = BY_NAME["valid_risk_authorization"]["artifact"]
    second = BY_NAME["valid_risk_authorization_second"]["artifact"]
    replay = BY_NAME["replayed_nonce_risk_authorization"]["artifact"]
    def scope(artifact: dict) -> str:
        return "|".join(("RISK_AUTHORIZATION", artifact["issuer"], artifact["audience"], artifact["nonce_hex"]))
    assert scope(first) == scope(replay)
    assert scope(first) != scope(second)
    assert first["key_id"] not in scope(first)
    stale = BY_NAME["stale_snapshot_risk_authorization"]["artifact"]["payload"]
    missing = BY_NAME["missing_census_risk_authorization"]["artifact"]["payload"]
    assert stale["account_snapshot"]["snapshot_version"] == "account-snapshot-test-v1"
    assert missing["account_snapshot"]["snapshot_version"] == "account-snapshot-test-v3"
    assert len(missing["account_snapshot"]["working_orders"]) == 1
    assert stale["exposure_decision_sha256"] != missing["exposure_decision_sha256"]


def test_risk_payload_binds_cash_reservation_and_policy() -> None:
    for name in ("valid_risk_authorization", "valid_risk_authorization_second", "replayed_nonce_risk_authorization"):
        payload = BY_NAME[name]["artifact"]["payload"]
        assert payload["reservation_cash_paise"] == 10_000
        assert payload["reservation_sell_quantity"] == 0
        assert payload["risk_policy_version"] == payload["exposure_policy"]["policy_version"]
        assert payload["authorization_expires_at_utc_ns"] == BY_NAME[name]["artifact"]["expires_at_ns"]
