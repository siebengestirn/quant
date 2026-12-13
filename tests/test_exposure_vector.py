"""Independent arithmetic and digest verification of the exposure golden vector."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VECTOR = json.loads((ROOT / "contracts/fixtures/cumulative-exposure-v1.json").read_text())


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def digest(domain: bytes, value: dict, *, nul: bool = True) -> str:
    return hashlib.sha256(domain + (b"\0" if nul else b"") + canonical(value)).hexdigest()


def test_independent_integer_exposure_arithmetic() -> None:
    snapshot = VECTOR["snapshot"]
    proposal = VECTOR["proposal"]
    expected = VECTOR["expected"]
    positions = snapshot["positions"]
    orders = snapshot["working_orders"]
    current = sum(row["quantity"] * row["mark_price_paise"] for row in positions)
    working = sum(row["max_notional_paise"] for row in orders if row["side"] == "BUY")
    strategy = sum(row["quantity"] * row["mark_price_paise"] for row in positions if row["strategy_artifact_sha256"] == proposal["strategy_artifact_sha256"])
    strategy += sum(row["max_notional_paise"] for row in orders if row["side"] == "BUY" and row["strategy_artifact_sha256"] == proposal["strategy_artifact_sha256"])
    instrument = sum(row["quantity"] * row["mark_price_paise"] for row in positions if row["canonical_instrument_id"] == proposal["canonical_instrument_id"])
    instrument += sum(row["max_notional_paise"] for row in orders if row["side"] == "BUY" and row["canonical_instrument_id"] == proposal["canonical_instrument_id"])
    free = snapshot["available_cash_paise"] - working
    assert expected["current_gross_notional_paise"] == current == 20_000
    assert expected["working_buy_notional_paise"] == working == 8_000
    assert expected["post_gross_notional_paise"] == current + working + proposal["max_notional_paise"] == 32_000
    assert expected["post_strategy_notional_paise"] == strategy + proposal["max_notional_paise"] == 22_000
    assert expected["post_instrument_notional_paise"] == instrument + proposal["max_notional_paise"] == 19_000
    assert expected["free_cash_before_paise"] == free == 42_000
    assert expected["free_cash_after_paise"] == free - proposal["max_notional_paise"] == 38_000


def test_independent_snapshot_and_decision_digest_bytes() -> None:
    expected = VECTOR["expected"]
    snapshot_digest = digest(b"NIRNAY-ACCOUNT-EXPOSURE-SNAPSHOT-V1", VECTOR["snapshot"])
    assert snapshot_digest == expected["account_snapshot_sha256"]
    policy_digest = digest(b"NIRNAY-CUMULATIVE-EXPOSURE-POLICY-V1", VECTOR["policy"])
    assert policy_digest == expected["policy_sha256"]
    proposal_digest = digest(b"NIRNAY-ORDER-PROPOSAL-V2", VECTOR["proposal"])
    route_digest = digest(b"NIRNAY-ROUTE-PERMISSION-V1", VECTOR["permission"], nul=False)
    decision = {
        "account_snapshot_sha256": snapshot_digest,
        "free_cash_after_paise": expected["free_cash_after_paise"],
        "free_cash_before_paise": expected["free_cash_before_paise"],
        "policy_version": VECTOR["policy"]["policy_version"],
        "policy_sha256": policy_digest,
        "post_gross_notional_paise": expected["post_gross_notional_paise"],
        "post_instrument_notional_paise": expected["post_instrument_notional_paise"],
        "post_strategy_notional_paise": expected["post_strategy_notional_paise"],
        "proposal_sha256": proposal_digest,
        "reservation_cash_paise": expected["reservation_cash_paise"],
        "reservation_sell_quantity": expected["reservation_sell_quantity"],
        "route_permission_sha256": route_digest,
        "working_buy_notional_paise": expected["working_buy_notional_paise"],
    }
    assert digest(b"NIRNAY-EXPOSURE-DECISION-V1", decision) == expected["decision_sha256"]


def test_fixture_is_test_only_integer_arithmetic() -> None:
    assert VECTOR["status"] == "TEST_ONLY"
    def inspect(value) -> None:
        if isinstance(value, dict):
            for item in value.values():
                inspect(item)
        elif isinstance(value, list):
            for item in value:
                inspect(item)
        else:
            assert not isinstance(value, float)
    inspect(VECTOR)
