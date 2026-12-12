#!/usr/bin/env python3
"""Generate an independent integer-only cumulative-exposure golden vector."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "contracts/fixtures/cumulative-exposure-v1.json"
NOW = 1_750_000_000_000_000_000
A = "a" * 64
B = "b" * 64

snapshot = {
    "account_id": "test-account",
    "available_cash_paise": 50_000,
    "broker": "upstox",
    "captured_at_utc_ns": NOW,
    "complete_order_census": True,
    "complete_position_census": True,
    "currency": "INR",
    "expires_at_utc_ns": NOW + 10_000_000_000,
    "legal_entity": "test-legal-entity",
    "positions": [
        {"canonical_instrument_id": "NSE-CASH-A", "mark_observed_at_utc_ns": NOW - 100, "mark_price_paise": 1000, "quantity": 10, "strategy_artifact_sha256": A},
        {"canonical_instrument_id": "NSE-CASH-B", "mark_observed_at_utc_ns": NOW - 100, "mark_price_paise": 2000, "quantity": 5, "strategy_artifact_sha256": B},
    ],
    "reconciled_at_utc_ns": NOW - 1,
    "snapshot_version": "account-snapshot-test-v1",
    "source_evidence_sha256": "e" * 64,
    "working_orders": [
        {"canonical_instrument_id": "NSE-CASH-A", "max_notional_paise": 5000, "order_id": "working-1", "remaining_quantity": 1, "side": "BUY", "status": "WORKING", "strategy_artifact_sha256": A},
        {"canonical_instrument_id": "NSE-CASH-B", "max_notional_paise": 3000, "order_id": "working-2", "remaining_quantity": 1, "side": "BUY", "status": "UNKNOWN", "strategy_artifact_sha256": A},
        {"canonical_instrument_id": "NSE-CASH-A", "max_notional_paise": 2000, "order_id": "working-3", "remaining_quantity": 2, "side": "SELL", "status": "UNKNOWN", "strategy_artifact_sha256": A},
    ],
}
policy = {
    "max_gross_notional_paise": 40_000,
    "max_instrument_notional_paise": 25_000,
    "max_mark_age_ns": 1000,
    "max_order_notional_paise": 10_000,
    "max_strategy_notional_paise": 30_000,
    "min_free_cash_paise": 1000,
    "policy_version": "exposure-policy-test-v1",
}
proposal = {
    "canonical_instrument_id": "NSE-CASH-A",
    "client_order_id": "exposure-test-1",
    "contract_revision": "v1",
    "created_at_utc_ns": NOW - 1,
    "currency": "INR",
    "expires_at_utc_ns": NOW + 1_000_000_000,
    "instrument_registry_revision": "c" * 64,
    "instrument_resolution_proof_sha256": "d" * 64,
    "instrument_resolution_proof": {
        "canonical_instrument_id": "NSE-CASH-A",
        "exchange": "NSE",
        "identity_contract_digest": "1" * 64,
        "identity_definition_digest": "2" * 64,
        "identity_resolution_digest": "d" * 64,
        "instrument_class": "CASH_EQUITY",
        "known_at_utc_ns": NOW - 1,
        "listing_id": "NSE-CASH-A-LISTING",
        "listing_observation_digest": "3" * 64,
        "market_date": "2026-06-01",
        "provider": "upstox",
        "provider_instrument_id": "TEST_KEY",
        "provider_mapping_observation_digest": "4" * 64,
        "registry_revision_digest": "c" * 64,
        "resolution_status": "RESOLVED",
        "segment": "NSE_EQ",
    },
    "provider_instrument_id": "TEST_KEY",
    "market_date": "2026-06-01",
    "limit_price_paise": 1500,
    "listing_id": "NSE-CASH-A-LISTING",
    "max_notional_paise": 4000,
    "order_type": "LIMIT",
    "product": "D",
    "proposal_id": "exposure-test-proposal",
    "quantity": 2,
    "side": "BUY",
    "strategy_artifact_sha256": A,
    "time_in_force": "DAY",
}
permission = {
    "legal_entity": "test-legal-entity",
    "account_id": "test-account",
    "broker": "upstox",
    "venue": "NSE",
    "segment": "NSE_EQ",
    "product": "D",
    "algorithm_id": A,
    "data_rights_id": "test-data-rights",
    "approval_id": "test-approval",
    "approval_bundle_sha256": B,
    "trusted_root_revision": "5",
    "status": "LIVE_AUTHORISED",
    "approvers": ["test-approver-1", "test-approver-2"],
    "instrument_scope": ["NSE-CASH-A", "NSE-CASH-B"],
    "order_types": ["LIMIT"],
    "time_in_force": ["DAY"],
    "max_notional_paise": 10_000,
    "valid_from_utc_ns": NOW - 1000,
    "expires_at_utc_ns": NOW + 10_000_000_000,
    "fencing_epoch": 7,
}


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def digest(domain: bytes, value: dict, *, nul: bool = True) -> str:
    return hashlib.sha256(domain + (b"\0" if nul else b"") + canonical(value)).hexdigest()


snapshot_digest = digest(b"NIRNAY-ACCOUNT-EXPOSURE-SNAPSHOT-V1", snapshot)
policy_digest = digest(b"NIRNAY-CUMULATIVE-EXPOSURE-POLICY-V1", policy)
# Command V2 includes the full proof and has an explicit NUL separator. Route V1
# retains its historical no-NUL prefix for persisted route-hash compatibility.
proposal_digest = digest(b"NIRNAY-ORDER-PROPOSAL-V2", proposal)
route_digest = digest(b"NIRNAY-ROUTE-PERMISSION-V1", permission, nul=False)
current_gross = sum(row["quantity"] * row["mark_price_paise"] for row in snapshot["positions"])
working_buy = sum(row["max_notional_paise"] for row in snapshot["working_orders"] if row["side"] == "BUY")
current_strategy = sum(row["quantity"] * row["mark_price_paise"] for row in snapshot["positions"] if row["strategy_artifact_sha256"] == A)
working_strategy = sum(row["max_notional_paise"] for row in snapshot["working_orders"] if row["side"] == "BUY" and row["strategy_artifact_sha256"] == A)
current_instrument = sum(row["quantity"] * row["mark_price_paise"] for row in snapshot["positions"] if row["canonical_instrument_id"] == "NSE-CASH-A")
working_instrument = sum(row["max_notional_paise"] for row in snapshot["working_orders"] if row["side"] == "BUY" and row["canonical_instrument_id"] == "NSE-CASH-A")
free_before = snapshot["available_cash_paise"] - working_buy
expected = {
    "account_snapshot_sha256": snapshot_digest,
    "policy_sha256": policy_digest,
    "current_gross_notional_paise": current_gross,
    "free_cash_after_paise": free_before - proposal["max_notional_paise"],
    "free_cash_before_paise": free_before,
    "post_gross_notional_paise": current_gross + working_buy + proposal["max_notional_paise"],
    "post_instrument_notional_paise": current_instrument + working_instrument + proposal["max_notional_paise"],
    "post_strategy_notional_paise": current_strategy + working_strategy + proposal["max_notional_paise"],
    "reservation_cash_paise": proposal["max_notional_paise"],
    "reservation_sell_quantity": 0,
    "working_buy_notional_paise": working_buy,
}
decision_payload = {
    "account_snapshot_sha256": snapshot_digest,
    "free_cash_after_paise": expected["free_cash_after_paise"],
    "free_cash_before_paise": free_before,
    "policy_version": policy["policy_version"],
    "policy_sha256": policy_digest,
    "post_gross_notional_paise": expected["post_gross_notional_paise"],
    "post_instrument_notional_paise": expected["post_instrument_notional_paise"],
    "post_strategy_notional_paise": expected["post_strategy_notional_paise"],
    "proposal_sha256": proposal_digest,
    "reservation_cash_paise": expected["reservation_cash_paise"],
    "reservation_sell_quantity": 0,
    "route_permission_sha256": route_digest,
    "working_buy_notional_paise": working_buy,
}
expected["decision_sha256"] = digest(b"NIRNAY-EXPOSURE-DECISION-V1", decision_payload)
document = {
    "schema": "cumulative-exposure-test-vector-v1",
    "status": "TEST_ONLY",
    "snapshot": snapshot,
    "policy": policy,
    "proposal": proposal,
    "permission": permission,
    "expected": expected,
}
OUT.write_text(json.dumps(document, indent=2) + "\n")
print(f"wrote {OUT}")
