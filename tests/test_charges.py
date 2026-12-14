from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from nirnay.finance.charges import (
    MAX_INT64,
    ChargeContext,
    ChargeContractError,
    assess_broker_charges,
    load_charge_schedule,
    schedule_digest,
)

ROOT = Path(__file__).resolve().parents[1]
SCHEDULE_PATH = (
    ROOT
    / "contracts"
    / "fixtures"
    / "charge-schedule-upstox-nse-delivery-synthetic-v1.json"
)
GOLDEN_PATH = ROOT / "contracts" / "fixtures" / "charge-golden-v1.json"
SCHEMA_PATH = ROOT / "contracts" / "broker-charge-schedule-v1.schema.json"
EXPECTED_DIGEST = (
    "95d76bee7282a2818caf0edf93346c58f3a6834567137258dac7ba1af22909ad"
)


def _document() -> dict:
    return json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))


def _schedule():
    return load_charge_schedule(
        SCHEDULE_PATH, expected_schedule_digest=EXPECTED_DIGEST
    )


def _context(**changes) -> ChargeContext:
    values = {
        "broker": "UPSTOX",
        "exchange": "NSE",
        "segment": "CASH_EQUITY",
        "product": "DELIVERY",
        "side": "BUY",
        "trade_date": date(2026, 6, 1),
        "turnover_paise": 1_000_000,
        "instrument_id": "NSE-CASH-TEST",
        "settlement_date": date(2026, 6, 1),
    }
    values.update(changes)
    return ChargeContext(**values)


def _estimate(schedule, context):
    return schedule.estimate(
        context,
        expected_schedule_version=schedule.schedule_version,
        expected_schedule_digest=schedule.digest,
    )


def _reload(document: dict):
    candidate = copy.deepcopy(document)
    candidate["scheduleDigest"] = schedule_digest(candidate)
    return load_charge_schedule(candidate)


def _golden_context(row: dict) -> ChargeContext:
    return ChargeContext(
        broker=row["broker"],
        exchange=row["exchange"],
        segment=row["segment"],
        product=row["product"],
        side=row["side"],
        trade_date=date.fromisoformat(row["tradeDate"]),
        turnover_paise=row["turnoverPaise"],
        instrument_id=row["instrumentId"],
        settlement_date=date.fromisoformat(row["settlementDate"]),
        dp_already_charged=row["dpAlreadyCharged"],
    )


def test_cross_language_golden_vectors_and_schema() -> None:
    schedule = _schedule()
    assert schedule.synthetic is True
    assert schedule.digest == EXPECTED_DIGEST
    Draft202012Validator(
        SCHEMA_PATH and json.loads(SCHEMA_PATH.read_text())
    ).validate(_document())
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    assert golden["scheduleDigest"] == EXPECTED_DIGEST
    for case in golden["cases"]:
        result = _estimate(schedule, _golden_context(case["context"]))
        assert result.as_dict() == case["expected"], case["caseId"]
        replay = _estimate(schedule, _golden_context(case["context"]))
        assert replay.as_dict() == result.as_dict()


def test_stt_nearest_rupee_half_up_boundaries() -> None:
    schedule = _schedule()
    assert (
        _estimate(schedule, _context(turnover_paise=49_999)).amount("STT") == 0
    )
    assert (
        _estimate(schedule, _context(turnover_paise=50_000)).amount("STT")
        == 100
    )
    assert (
        _estimate(schedule, _context(turnover_paise=149_000)).amount("STT")
        == 100
    )
    assert (
        _estimate(schedule, _context(turnover_paise=150_000)).amount("STT")
        == 200
    )


def test_zero_turnover_never_creates_fixed_dp_charge() -> None:
    result = _estimate(_schedule(), _context(side="SELL", turnover_paise=0))
    assert result.total_paise == 0
    assert result.amount("DP") == 0
    assert result.settlement_key is None
    assert result.status == "ESTIMATED"


def test_dp_settlement_aggregation_is_deterministic() -> None:
    schedule = _schedule()
    context = _context(side="SELL")
    first = _estimate(schedule, context)
    second = _estimate(schedule, replace(context, dp_already_charged=True))
    later = _estimate(
        schedule,
        replace(
            context,
            trade_date=date(2026, 6, 2),
            settlement_date=date(2026, 6, 2),
            dp_already_charged=True,
        ),
    )
    assert first.amount("DP") == 1534
    assert first.settlement_key == "2026-06-01|NSE-CASH-TEST"
    assert second.amount("DP") == 0
    assert second.settlement_key is None
    assert later.amount("DP") == 0


def test_component_minimum_maximum_and_independent_rounding() -> None:
    document = _document()
    exchange = next(
        rule for rule in document["rules"] if rule["chargeType"] == "EXCHANGE"
    )
    exchange["minimumPaise"] = 40
    exchange["maximumPaise"] = 40
    result = _estimate(_reload(document), _context())
    assert result.amount("EXCHANGE") == 40
    assert result.amount("GST") == 7
    assert result.amount("STT") == 1000
    assert result.amount("STAMP") == 150


def test_scope_side_date_version_and_rule_gaps_fail_closed() -> None:
    schedule = _schedule()
    with pytest.raises(ChargeContractError, match="context product"):
        _estimate(schedule, _context(product="INTRADAY"))
    with pytest.raises(ChargeContractError, match="outside schedule"):
        _estimate(schedule, _context(trade_date=date(2025, 12, 31)))
    with pytest.raises(ChargeContractError, match="version mismatch"):
        schedule.estimate(
            _context(),
            expected_schedule_version=2,
            expected_schedule_digest=schedule.digest,
        )
    with pytest.raises(ChargeContractError, match="digest mismatch"):
        schedule.estimate(
            _context(),
            expected_schedule_version=1,
            expected_schedule_digest="0" * 64,
        )
    with pytest.raises(ChargeContractError, match="BUY or SELL"):
        _context(side="HOLD")
    gapped = _document()
    gst = next(rule for rule in gapped["rules"] if rule["chargeType"] == "GST")
    gst["effectiveFrom"] = "2026-06-02"
    with pytest.raises(ChargeContractError, match="GST has no effective rule"):
        _estimate(_reload(gapped), _context())


def test_malformed_rounding_digest_and_integer_domains_fail_closed() -> None:
    unknown = _document()
    unknown["rules"][0]["rounding"] = "NEAREST"
    with pytest.raises(ChargeContractError, match="unsupported rounding"):
        _reload(unknown)
    bad_digest = _document()
    bad_digest["scheduleDigest"] = "0" * 64
    with pytest.raises(ChargeContractError, match="embedded.*mismatch"):
        load_charge_schedule(bad_digest)
    with pytest.raises(ChargeContractError, match="lowercase SHA-256"):
        load_charge_schedule(SCHEDULE_PATH, expected_schedule_digest="BAD")
    with pytest.raises(ChargeContractError, match="multiplication overflow"):
        _estimate(_schedule(), _context(turnover_paise=MAX_INT64))
    with pytest.raises(ChargeContractError, match="exact integer"):
        _context(turnover_paise=1.5)
    with pytest.raises(ChargeContractError, match="exact integer"):
        _context(turnover_paise=True)


def test_strict_json_and_immutable_loaded_document(tmp_path: Path) -> None:
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"a":1,"a":2}', encoding="utf-8")
    with pytest.raises(ChargeContractError, match="strict JSON"):
        load_charge_schedule(duplicate)
    document = _document()
    schedule = load_charge_schedule(document)
    document["rules"][0]["rateNumerator"] = 999
    assert _estimate(schedule, _context()).total_paise == 2186
    with pytest.raises(TypeError):
        schedule.document["scheduleVersion"] = 2


def test_unqualified_assessed_evidence_is_rejected_before_verification() -> (
    None
):
    class Verifier:
        called = False

        def verify(self, schedule, context, evidence) -> bool:
            self.called = True
            return True

    schedule = _schedule()
    evidence = {
        "scheduleId": schedule.schedule_id,
        "scheduleVersion": schedule.schedule_version,
        "scheduleDigest": schedule.digest,
        "rawEvidenceSha256": "b" * 64,
        "lines": [],
    }
    verifier = Verifier()
    with pytest.raises(ChargeContractError, match="synthetic schedules"):
        assess_broker_charges(
            schedule,
            _context(side="SELL"),
            evidence,
            expected_schedule_version=1,
            expected_schedule_digest=schedule.digest,
            verifier=verifier,
        )
    assert verifier.called is False
