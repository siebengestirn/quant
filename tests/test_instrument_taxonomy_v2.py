"""Universal instrument taxonomy v2 tests (TEST_ONLY fixtures).

Covers: legacy-compatible derivation, new-class/venue derivation pins,
venue registry integrity, bitemporal alias resolution/collisions, capability
default-deny evaluation, contract-field validation, and JSON schemas.
No market data, provider contact, or rights claims are involved.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from capability_test_support import IsolatedCapabilityRegistry
from jsonschema import Draft202012Validator

from nirnay.identity.identity import derive_instrument_id as derive_v1
from nirnay.identity.models import (
    VENUES,
    AliasCollisionError,
    AliasRegistry,
    AmbiguousAliasError,
    CapabilityConflictError,
    CapabilityRecord,
    CapabilityRegistry,
    InstrumentAlias,
    TaxonomyError,
    derive_instrument_id_v2,
    validate_contract_fields,
    validate_identifier,
    validate_identity_record,
    validate_venue_registry,
    venue_registry_document,
)

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads(
    (ROOT / "tests" / "fixtures" / "instruments" / "test-instruments-v2.json").read_text(
        encoding="utf-8"
    )
)
DIGEST = "a" * 64


@pytest.mark.parametrize(
    "case", FIXTURE["instruments"], ids=[c["case"] for c in FIXTURE["instruments"]]
)
def test_pinned_derivation_ids(case: dict) -> None:
    assert FIXTURE["status"] == "TEST_ONLY"
    actual = derive_instrument_id_v2(
        case["instrument_class"], case["venue"], case["segment"], case["fields"]
    )
    assert actual == case["expected_instrument_id"]


def test_legacy_scopes_delegate_exactly_to_v1() -> None:
    for case in FIXTURE["instruments"]:
        if case["case"] in {"legacy-nse-cash", "nse-etf", "nse-index", "nse-equity-future"}:
            assert derive_instrument_id_v2(
                case["instrument_class"], case["venue"], case["segment"], case["fields"]
            ) == derive_v1(
                case["instrument_class"], case["venue"], case["segment"], case["fields"]
            )


def test_derivation_is_deterministic_and_field_order_independent() -> None:
    fields = {"identifier_scheme": "ISIN", "identifier_value": "XX0000000011", "series": "EQ"}
    reordered = {"series": "EQ", "identifier_value": "XX0000000011", "identifier_scheme": "ISIN"}
    first = derive_instrument_id_v2("CASH_EQUITY", "BSE", "BSE_EQ", fields)
    assert first == derive_instrument_id_v2("CASH_EQUITY", "BSE", "BSE_EQ", reordered)
    assert first == derive_instrument_id_v2("CASH_EQUITY", "BSE", "BSE_EQ", dict(fields))


def test_derivative_identity_distinguishes_contract_terms() -> None:
    base = {
        "contract_series_id": "NIFTY26DECFUT",
        "underlying_reference_class": "CASH_EQUITY",
        "underlying_reference_id": "NSE-CASH-14cfc95d85251914eae612536c350312",
        "expiry": "2026-12-31",
    }
    other_expiry = {**base, "expiry": "2027-01-29"}
    assert derive_instrument_id_v2("EQUITY_FUTURE", "NSE", "NSE_FO", base) != derive_instrument_id_v2(
        "EQUITY_FUTURE", "NSE", "NSE_FO", other_expiry
    )


@pytest.mark.parametrize(
    ("venue", "segment", "cls", "fields"),
    [
        ("NOWHERE", "X_EQ", "CASH_EQUITY", {"identifier_scheme": "ISIN", "identifier_value": "XX0000000011", "series": "EQ"}),
        ("BSE", "NOPE", "CASH_EQUITY", {"identifier_scheme": "ISIN", "identifier_value": "XX0000000011", "series": "EQ"}),
        ("MCX", "MCX_COM", "CASH_EQUITY", {"identifier_scheme": "ISIN", "identifier_value": "XX0000000011", "series": "EQ"}),
        ("NASDAQ", "NASDAQ_EQ", "CASH_EQUITY", {"identifier_scheme": "ISIN", "identifier_value": "BAD", "series": "EQ"}),
        ("NASDAQ", "NASDAQ_EQ", "CASH_EQUITY", {"identifier_scheme": "CUSIP", "identifier_value": "short", "series": "EQ"}),
        ("NASDAQ", "NASDAQ_EQ", "CASH_EQUITY", {"identifier_scheme": "FIGI", "identifier_value": "XX1", "series": "EQ"}),
        ("BSE", "BSE_EQ", "REIT", {"isin": "not-an-isin", "series": "EQ"}),
    ],
)
def test_derivation_rejects_invalid_scopes_and_identifiers(venue, segment, cls, fields) -> None:
    with pytest.raises(TaxonomyError):
        derive_instrument_id_v2(cls, venue, segment, fields)


def test_venue_registry_integrity_and_schema() -> None:
    assert validate_venue_registry() == []
    assert VENUES["NSE"].jurisdiction == "IN"
    assert VENUES["NASDAQ"].timezone == "America/New_York"
    schema = json.loads(
        (ROOT / "contracts" / "instrument-venue-registry-v1.schema.json").read_text()
    )
    Draft202012Validator.check_schema(schema)
    errors = list(Draft202012Validator(schema).iter_errors(venue_registry_document()))
    assert errors == []


def test_identity_and_capability_schemas_are_valid() -> None:
    for name in ("instrument-identity-v2.schema.json", "instrument-capability-v2.schema.json"):
        schema = json.loads((ROOT / "contracts" / name).read_text())
        Draft202012Validator.check_schema(schema)


def _alias(**overrides) -> InstrumentAlias:
    base = dict(
        instrument_id="NIRNAY-CASH_EQUITY-" + "b" * 32,
        scheme="EXCHANGE_SYMBOL",
        value="TESTSYM",
        venue="BSE",
        valid_from="2025-01-01",
        valid_to=None,
        known_from_ns=1_000,
        known_to_ns=None,
        source_ref="test-fixture:taxonomy-v2",
        source_digest=DIGEST,
        status="ACTIVE",
    )
    base.update(overrides)
    return InstrumentAlias(**base)


def test_alias_bitemporal_resolution() -> None:
    registry = AliasRegistry()
    registry.register(_alias())
    found = registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2025-06-01", 2_000)
    assert found is not None and found.instrument_id.endswith("b" * 32)
    assert registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2024-06-01", 2_000) is None
    assert registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2025-06-01", 500) is None
    assert registry.resolve("EXCHANGE_SYMBOL", "OTHER", "BSE", "2025-06-01", 2_000) is None


def test_alias_collision_and_supersession() -> None:
    registry = AliasRegistry()
    registry.register(_alias(valid_to="2027-12-31"))
    with pytest.raises(AliasCollisionError):
        registry.register(_alias(instrument_id="NIRNAY-CASH_EQUITY-" + "c" * 32))
    # Non-overlapping validity is admissible (first alias ended 2027-12-31).
    registry.register(
        _alias(
            instrument_id="NIRNAY-CASH_EQUITY-" + "c" * 32,
            valid_from="2028-01-01",
            known_from_ns=5_000,
        )
    )
    # Superseded records never collide and never resolve.
    registry.register(
        _alias(
            instrument_id="NIRNAY-CASH_EQUITY-" + "d" * 32,
            status="SUPERSEDED",
            known_from_ns=9_000,
        )
    )


def test_alias_ambiguous_resolution() -> None:
    registry = AliasRegistry()
    registry.register(_alias(venue="BSE", instrument_id="NIRNAY-CASH_EQUITY-" + "b" * 32))
    registry.register(
        _alias(venue="NSE", instrument_id="NIRNAY-CASH_EQUITY-" + "c" * 32, known_from_ns=3_000)
    )
    with pytest.raises(AmbiguousAliasError):
        registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", None, "2025-06-01", 4_000)
    assert (
        registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2025-06-01", 4_000)
        is not None
    )


def _capability(state: str, **overrides) -> CapabilityRecord:
    base = dict(
        jurisdiction="IN",
        venue="NSE",
        segment="NSE_FO",
        instrument_class="EQUITY_FUTURE",
        provider="upstox",
        provider_kind="BROKER",
        operation="RESEARCH",
        state=state,
        rights_ref="test-only:rights-fixture",
        evidence_digest=DIGEST,
        test_only=True,
    )
    base.update(overrides)
    return CapabilityRecord(**base)


def _successor(previous: CapabilityRecord, state: str, version: int, **overrides) -> CapabilityRecord:
    base = dict(
        record_version=version,
        supersedes_digest=previous.digest(),
        effective_from_ns=version * 100,
        recorded_at_ns=version * 100,
    )
    base.update(overrides)
    return _capability(state, **base)


def _chain_to(registry, final_state: str) -> CapabilityRecord:
    ladder = [
        "DISCOVERED", "SPECIFIED", "RIGHTS_APPROVED", "ENTITLED",
        "NORMALIZED", "RESEARCH_QUALIFIED", "BACKTEST_QUALIFIED",
        "PAPER_QUALIFIED", "LIVE_QUALIFIED",
    ]
    current = _capability("DISCOVERED", effective_from_ns=1, recorded_at_ns=1)
    registry.register(current)
    for version, state in enumerate(ladder[1:], start=2):
        current = _successor(current, state, version)
        registry.register(current)
        if state == final_state:
            return current
    return current


def test_capability_default_deny_and_ranking() -> None:
    registry = IsolatedCapabilityRegistry()
    denied = registry.evaluate("IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH")
    assert not denied.allowed and "DENY" in denied.reason
    registry.register(_capability("DISCOVERED", effective_from_ns=1, recorded_at_ns=1))
    assert not registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    ).allowed
    with pytest.raises(CapabilityConflictError):
        registry.register(_capability("BACKTEST_QUALIFIED"))


def test_capability_qualified_requires_verified_evidence() -> None:
    registry = IsolatedCapabilityRegistry()
    head = _chain_to(registry, "BACKTEST_QUALIFIED")
    # Presence of rights_ref/digest strings alone never authorizes (Evidence verification).
    unverified = registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    )
    assert not unverified.allowed and "not verified" in unverified.reason
    registry.evidence_verifier.approve(head)
    decision = registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    )
    assert decision.allowed and decision.state == "BACKTEST_QUALIFIED"


def test_capability_requires_rights_evidence_and_test_gate() -> None:
    registry = IsolatedCapabilityRegistry()
    current = _capability("DISCOVERED", effective_from_ns=1, recorded_at_ns=1)
    registry.register(current)
    current = _successor(current, "SPECIFIED", 2)
    registry.register(current)
    # Gate evidence: RIGHTS_APPROVED transition without rights_ref is rejected.
    with pytest.raises(CapabilityConflictError):
        registry.register(_successor(current, "RIGHTS_APPROVED", 3, rights_ref=None))
    production = CapabilityRegistry()
    with pytest.raises(CapabilityConflictError):
        production.register(_capability("DISCOVERED", test_only=True))
    assert not production.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "ORDER_ENTRY", as_of_ns=100
    ).allowed
    with pytest.raises(TaxonomyError):
        production.evaluate("IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "P", "FLY", as_of_ns=100)


def test_capability_scope_validation_and_conflicts() -> None:
    registry = CapabilityRegistry()
    with pytest.raises(TaxonomyError):  # jurisdiction/venue mismatch
        registry.register(_capability("DISCOVERED", jurisdiction="US", test_only=False))
    with pytest.raises(TaxonomyError):  # class not in segment
        registry.register(
            _capability("DISCOVERED", instrument_class="DEBT_GOVERNMENT", test_only=False)
        )
    with pytest.raises(TaxonomyError):  # empty provider
        registry.register(_capability("DISCOVERED", provider="", test_only=False))
    with pytest.raises(TaxonomyError):  # whitespace in provider token
        registry.register(_capability("DISCOVERED", provider="a b", test_only=False))
    genesis = CapabilityRecord(
        jurisdiction="IN", venue="NSE", segment="NSE_FO",
        instrument_class="EQUITY_FUTURE", provider="upstox", provider_kind="BROKER",
        operation="RESEARCH", state="DISCOVERED", effective_from_ns=1, recorded_at_ns=1,
    )
    registry.register(genesis)
    blocked = CapabilityRecord(
        jurisdiction="IN", venue="NSE", segment="NSE_FO",
        instrument_class="EQUITY_FUTURE", provider="upstox", provider_kind="BROKER",
        operation="RESEARCH", state="BLOCKED", rights_ref="ref",
        evidence_digest=DIGEST, record_version=2,
        supersedes_digest=genesis.digest(), effective_from_ns=200, recorded_at_ns=200,
    )
    registry.register(blocked)
    with pytest.raises(CapabilityConflictError):
        registry.register(
            CapabilityRecord(
                jurisdiction="IN", venue="NSE", segment="NSE_FO",
                instrument_class="EQUITY_FUTURE", provider="upstox", provider_kind="BROKER",
                operation="RESEARCH", state="RESEARCH_QUALIFIED", rights_ref="ref",
                evidence_digest=DIGEST, record_version=3,
                supersedes_digest=blocked.digest(), effective_from_ns=300, recorded_at_ns=300,
            )
        )
    assert not registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH", as_of_ns=400
    ).allowed


def test_contract_field_validation() -> None:
    valid = validate_contract_fields(
        "EQUITY_FUTURE",
        {"expiry": "2026-12-31", "multiplier": "50", "lot_size": "25", "tick_size": "0.05",
         "settlement_type": "CASH"},
    )
    assert valid.status == "VALID" and valid.ok and valid.missing == () and valid.errors == ()
    errors = validate_contract_fields(
        "EQUITY_OPTION",
        {"expiry": "2026-13-40", "strike": "-5", "exercise_style": "SOMETIMES"},
    )
    assert errors.status == "INVALID"
    assert any("expiry" in e for e in errors.errors)
    assert any("strike" in e for e in errors.errors)
    assert any("exercise_style" in e for e in errors.errors)
    debt_errors = validate_contract_fields(
        "DEBT_GOVERNMENT",
        {
            "issue_date": "2030-01-01",
            "maturity_date": "2020-01-01",
            "coupon_rate": "-1",
            "day_count": "ACTUAL",
            "face_value": "0",
            "currency": "INR",
        },
    )
    assert debt_errors.status == "INVALID"
    assert any("maturity_date" in e for e in debt_errors.errors)
    assert any("coupon_rate" in e for e in debt_errors.errors)
    assert any("day_count" in e for e in debt_errors.errors)
    fund_errors = validate_contract_fields("MUTUAL_FUND", {"nav_currency": "RUPEE", "cutoff_time": "25:99"})
    assert fund_errors.status == "INVALID" and fund_errors.errors


@pytest.mark.parametrize(
    "cls", ["EQUITY_FUTURE", "EQUITY_OPTION", "DEBT_GOVERNMENT", "MUTUAL_FUND"]
)
def test_contract_completeness_empty_is_incomplete_not_valid(cls: str) -> None:
    result = validate_contract_fields(cls, {})
    assert result.status == "INCOMPLETE"
    assert result.missing and result.errors == ()
    assert not result.ok


def test_contract_conditional_requirements() -> None:
    physical_option = validate_contract_fields(
        "EQUITY_OPTION",
        {"expiry": "2026-12-31", "multiplier": "50", "lot_size": "25", "tick_size": "0.05",
         "settlement_type": "PHYSICAL", "strike": "24000", "option_type": "CE",
         "exercise_style": "EUROPEAN", "settlement_style": "PHYSICAL"},
    )
    assert physical_option.status == "INCOMPLETE" and "deliverable" in physical_option.missing
    commodity = validate_contract_fields(
        "COMMODITY_FUTURE",
        {"expiry": "2026-12-31", "multiplier": "1", "lot_size": "1", "tick_size": "1",
         "settlement_type": "PHYSICAL", "delivery_mode": "PHYSICAL"},
    )
    assert commodity.status == "INCOMPLETE"
    assert {"delivery_unit", "delivery_centre"} <= set(commodity.missing)
    coupon_debt = validate_contract_fields(
        "DEBT_CORPORATE",
        {"maturity_date": "2030-01-01", "face_value": "100", "currency": "INR",
         "day_count": "ACT_ACT", "coupon_rate": "0.07"},
    )
    assert coupon_debt.status == "INCOMPLETE" and "coupon_frequency" in coupon_debt.missing


def test_alias_correction_preserves_historical_knowledge() -> None:
    registry = AliasRegistry()
    old = _alias(instrument_id="NIRNAY-CASH_EQUITY-" + "b" * 32, known_from_ns=100)
    registry.register(old)
    new = _alias(
        instrument_id="NIRNAY-CASH_EQUITY-" + "c" * 32,
        known_from_ns=200,
        source_ref="test-fixture:taxonomy-correction",
    )
    registry.register_correction(old, new)
    before = registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2025-06-01", 150)
    at = registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2025-06-01", 200)
    after = registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2025-06-01", 300)
    assert before is not None and before.instrument_id.endswith("b" * 32)
    assert at is not None and at.instrument_id.endswith("c" * 32)
    assert after is not None and after.instrument_id.endswith("c" * 32)
    assert len(registry.corrections()) == 1
    # Original record preserved verbatim in history.
    assert old in registry.aliases_for(old.instrument_id)


def test_alias_correction_rejections_and_symbol_reuse() -> None:
    registry = AliasRegistry()
    old = _alias(valid_to="2025-12-31", known_from_ns=100)
    registry.register(old)
    with pytest.raises(TaxonomyError):
        registry.register_correction(
            _alias(known_from_ns=100), _alias(known_from_ns=200)
        )  # previous not the registered record
    # Symbol reuse after validity ends resolves the later instrument.
    registry.register(
        _alias(
            instrument_id="NIRNAY-CASH_EQUITY-" + "d" * 32,
            valid_from="2026-01-01",
            known_from_ns=150,
        )
    )
    reused = registry.resolve("EXCHANGE_SYMBOL", "TESTSYM", "BSE", "2026-06-01", 300)
    assert reused is not None and reused.instrument_id.endswith("d" * 32)


def test_mutual_fund_canonicalization() -> None:
    upper = derive_instrument_id_v2(
        "MUTUAL_FUND", "FUND_IN", "MF_IN",
        {"isin": "XX0000000055", "plan": "DIRECT", "option": "GROWTH"},
    )
    lower = derive_instrument_id_v2(
        "MUTUAL_FUND", "FUND_IN", "MF_IN",
        {"isin": "XX0000000055", "plan": "direct", "option": "growth"},
    )
    assert upper == lower
    with pytest.raises(TaxonomyError):  # conflicting identity bases
        derive_instrument_id_v2(
            "MUTUAL_FUND", "FUND_IN", "MF_IN",
            {"isin": "XX0000000055", "fund_house_id": "TESTAMC", "scheme_id": "S1",
             "plan": "DIRECT", "option": "GROWTH"},
        )
    with pytest.raises(TaxonomyError):  # unknown plan vocabulary
        derive_instrument_id_v2(
            "MUTUAL_FUND", "FUND_IN", "MF_IN",
            {"isin": "XX0000000055", "plan": "BROKER", "option": "GROWTH"},
        )


def test_identifier_standard_vectors() -> None:
    assert validate_identifier("ISIN", "INE002A01018") == []
    assert validate_identifier("ISIN", "US0378331005") == []
    assert validate_identifier("ISIN", "INE002A01019") != []
    assert validate_identifier("CUSIP", "037833100") == []
    assert validate_identifier("CUSIP", "594918104") == []
    assert validate_identifier("CUSIP", "037833101") != []
    assert validate_identifier("FIGI", "XX0000000001") == []
    assert validate_identifier("FIGI", "short") != []
    assert validate_identifier("CIK", "0000320193") == []


def test_validate_identity_record() -> None:
    good = {
        "instrument_class": "REIT",
        "venue": "NSE",
        "exchange": "NSE",
        "segment": "NSE_EQ",
        "jurisdiction": "IN",
        "identity_schema_version": "v2",
        "fields": {"isin": "INE002A01018", "series": "EQ"},
    }
    good["canonical_instrument_id"] = derive_instrument_id_v2(
        "REIT", "NSE", "NSE_EQ", good["fields"]
    )
    assert validate_identity_record(good) == []
    bad_jurisdiction = {**good, "jurisdiction": "US"}
    assert any("jurisdiction" in e for e in validate_identity_record(bad_jurisdiction))
    bad_id = {**good, "canonical_instrument_id": "NIRNAY-REIT-" + "0" * 32}
    assert any("mismatch" in e for e in validate_identity_record(bad_id))
    bad_class = {**good, "instrument_class": "CASH_EQUITY", "segment": "NSE_FO"}
    assert validate_identity_record(bad_class) != []
    assert any("unexpected top-level field" in e for e in validate_identity_record({**good, "extra": 1}))
    assert validate_identity_record({**good, "instrument_class": "reit"}) != []
    assert any("identity_definition_digest mismatch" in e for e in validate_identity_record({**good, "identity_definition_digest": "0" * 64}))


def test_schema_instances_valid_and_invalid() -> None:
    venue_schema = json.loads(
        (ROOT / "contracts" / "instrument-venue-registry-v1.schema.json").read_text()
    )
    assert list(Draft202012Validator(venue_schema).iter_errors(venue_registry_document())) == []
    broken = venue_registry_document()
    broken["venues"][0]["timezone"] = "Not A Zone!!"
    assert list(Draft202012Validator(venue_schema).iter_errors(broken)) != []
    cap_schema = json.loads(
        (ROOT / "contracts" / "instrument-capability-v2.schema.json").read_text()
    )
    valid_cap = {
        "schema_version": 2,
        "records": [
            {
                "jurisdiction": "IN", "venue": "NSE", "segment": "NSE_FO",
                "instrument_class": "EQUITY_FUTURE", "provider": "p1",
                "provider_kind": "BROKER",
                "operation": "RESEARCH", "state": "DISCOVERED",
                "rights_ref": None, "evidence_digest": None, "test_only": False,
                "record_version": 1, "supersedes_digest": None,
                "effective_from_ns": 1, "effective_to_ns": None, "recorded_at_ns": 1,
                "schema_version": 2,
            }
        ],
    }
    assert list(Draft202012Validator(cap_schema).iter_errors(valid_cap)) == []
    invalid_cap = json.loads(json.dumps(valid_cap))
    invalid_cap["records"][0]["operation"] = "FLY"
    assert list(Draft202012Validator(cap_schema).iter_errors(invalid_cap)) != []
    identity_schema = json.loads(
        (ROOT / "contracts" / "instrument-identity-v2.schema.json").read_text()
    )
    good_doc = {
        "instrument_class": "REIT", "venue": "NSE", "exchange": "NSE",
        "segment": "NSE_EQ", "jurisdiction": "IN", "identity_schema_version": "v2",
        "fields": {"isin": "INE002A01018", "series": "EQ"},
    }
    assert list(Draft202012Validator(identity_schema).iter_errors(good_doc)) == []
    bad_doc = {**good_doc, "instrument_class": "SPACESHIP"}
    assert list(Draft202012Validator(identity_schema).iter_errors(bad_doc)) != []
    # Portable-regex guard: no possessive quantifiers / lookarounds in schemas.
    for name in (
        "instrument-identity-v2.schema.json",
        "instrument-venue-registry-v1.schema.json",
        "instrument-capability-v2.schema.json",
    ):
        text = (ROOT / "contracts" / name).read_text()
        assert "++" not in text and "(?!" not in text and "(?<" not in text, name


def test_venue_registry_immutable_and_mic_snapshot() -> None:
    with pytest.raises(TypeError):
        VENUES["HACK"] = VENUES["NSE"]  # type: ignore[index]
    snapshot = json.loads((ROOT / "governance" / "mic-source-snapshot.json").read_text())
    assert snapshot["publication_date"] == "2026-11-09"
    assert snapshot["implementation_date"] == "2026-11-23"
    for code, venue in VENUES.items():
        if venue.mic == "NONE":
            continue
        entry = snapshot["entries"].get(venue.mic)
        assert entry is not None, (code, venue.mic)
        assert entry["country"] == ("IN" if venue.jurisdiction == "IN" else "US")
    assert VENUES["ARCA"].mic == "ARCX"
    assert VENUES["AMEX"].mic == "XASE"
    assert VENUES["MCX"].mic == "XIMC"


# --- adversarial lifecycle tests ---------------------


def _lifecycle_record(state: str, **overrides) -> CapabilityRecord:
    base = dict(
        jurisdiction="IN",
        venue="NSE",
        segment="NSE_FO",
        instrument_class="EQUITY_FUTURE",
        provider="upstox",
        provider_kind="BROKER",
        operation="RESEARCH",
        state=state,
        rights_ref="test-only:rights-fixture",
        evidence_digest=DIGEST,
        test_only=True,
    )
    base.update(overrides)
    return CapabilityRecord(**base)


def test_capability_lifecycle_progression_and_fork_denial() -> None:
    registry = IsolatedCapabilityRegistry()
    states = [
        "DISCOVERED", "SPECIFIED", "RIGHTS_APPROVED", "ENTITLED",
        "NORMALIZED", "RESEARCH_QUALIFIED",
    ]
    current = _lifecycle_record(states[0], record_version=1)
    registry.register(current)
    for version, state in enumerate(states[1:], start=2):
        nxt = _lifecycle_record(
            state,
            record_version=version,
            supersedes_digest=current.digest(),
            effective_from_ns=version * 100,
            recorded_at_ns=version * 100,
        )
        registry.register(nxt)
        current = nxt
    registry.evidence_verifier.approve(current)
    decision = registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    )
    assert decision.allowed and decision.state == "RESEARCH_QUALIFIED"
    # Valid successor, then a competing fork at the same version is rejected.
    successor = _lifecycle_record(
        "BACKTEST_QUALIFIED",
        record_version=7,
        supersedes_digest=current.digest(),
        effective_from_ns=700,
        recorded_at_ns=700,
    )
    registry.register(successor)
    current = successor
    fork = _lifecycle_record(
        "BACKTEST_QUALIFIED",
        record_version=7,
        supersedes_digest=registry.history(
            ("IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH")
        )[5].digest(),
        effective_from_ns=700,
        recorded_at_ns=700,
    )
    with pytest.raises(CapabilityConflictError):
        registry.register(fork)
    # Downgrade transition is rejected.
    downgrade = _lifecycle_record(
        "DISCOVERED",
        record_version=8,
        supersedes_digest=current.digest(),
        effective_from_ns=800,
        recorded_at_ns=800,
    )
    with pytest.raises(CapabilityConflictError):
        registry.register(downgrade)
    # Historical as-of evaluation sees the earlier head.
    historical = registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH", as_of_ns=250
    )
    assert not historical.allowed and historical.state == "SPECIFIED"


def test_capability_revocation_and_expiry_deny() -> None:
    registry = IsolatedCapabilityRegistry()
    head = _chain_to(registry, "RESEARCH_QUALIFIED")
    revoked = _successor(head, "REVOKED", 7)
    registry.register(revoked)
    assert not registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    ).allowed
    with pytest.raises(CapabilityConflictError):
        registry.register(_successor(revoked, "LIVE_QUALIFIED", 8))
    # Expiry via verified migration import (verified migration path).
    from nirnay.identity.models import MigrationAttestation

    expiring = IsolatedCapabilityRegistry()
    record = _capability(
        "RESEARCH_QUALIFIED", effective_from_ns=100, effective_to_ns=200, recorded_at_ns=100
    )
    expiring.evidence_verifier.approve(record)
    expiring.register_migration(
        record,
        MigrationAttestation(
            attestor_id="test-attestor",
            approval_ref="test-approval:1",
            record_digest=record.digest(),
        ),
    )
    assert expiring.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH", as_of_ns=150
    ).allowed
    assert not expiring.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH", as_of_ns=250
    ).allowed


def test_test_only_registry_cannot_authorize_production() -> None:
    import nirnay.identity.models as instruments

    assert not hasattr(instruments, "IsolatedCapabilityRegistry")
    test_registry = IsolatedCapabilityRegistry()
    head = _chain_to(test_registry, "LIVE_QUALIFIED")
    test_registry.evidence_verifier.approve(head)
    # Inside tests the isolated registry can authorize (test evidence only);
    # the same scope can never enter or authorize through production.
    assert test_registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    ).allowed
    production = CapabilityRegistry()
    with pytest.raises(CapabilityConflictError):
        production.register(_capability("DISCOVERED"))
    assert not production.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "ORDER_ENTRY", as_of_ns=600
    ).allowed


def test_provider_canonicalization() -> None:
    registry = CapabilityRegistry()
    for bad in ("Upstox", "!!!", "a/b", "UPSTOX", "a b", ""):
        with pytest.raises(TaxonomyError):
            registry.register(
                _lifecycle_record("DISCOVERED", provider=bad, test_only=False)
            )


@pytest.mark.parametrize(
    ("scheme", "value"),
    [
        ("ISIN", "garbage"),
        ("ISIN", "INE002A01019"),
        ("CUSIP", "xxxxxxxxx"),
        ("CUSIP", "037833101"),
        ("FIGI", "NOPE"),
        ("CIK", "abc"),
        ("EXCHANGE_SYMBOL", "has space"),
        ("BROKER_TOKEN", "tok en"),
    ],
)
def test_alias_scheme_validation_rejects_bad_values(scheme: str, value: str) -> None:
    with pytest.raises(TaxonomyError):
        _alias(scheme=scheme, value=value).validate()


def test_alias_global_identifier_schemes_accept_valid_values() -> None:
    for scheme, value in [
        ("ISIN", "INE002A01018"),
        ("CUSIP", "037833100"),
        ("FIGI", "XX0000000001"),
        ("CIK", "0000320193"),
    ]:
        _alias(scheme=scheme, value=value).validate()


@pytest.mark.parametrize(
    "cls", ["CASH_EQUITY", "ETF", "REIT", "INVIT", "INDEX", "OTHER_APPROVED"]
)
def test_contract_empty_is_incomplete_for_cash_like_classes(cls: str) -> None:
    result = validate_contract_fields(cls, {})
    assert result.status == "INCOMPLETE"
    assert result.missing


@pytest.mark.parametrize("currency", ["###", "usd", " U$D", "ZZZ", "US"])
def test_contract_currency_strictness(currency: str) -> None:
    result = validate_contract_fields(
        "DEBT_GOVERNMENT",
        {
            "maturity_date": "2030-01-01", "face_value": "100", "currency": currency,
            "day_count": "ACT_ACT", "issuer_ref": "IN-GOV", "coupon_rate": "0",
        },
    )
    assert result.status == "INVALID"
    assert any("currency" in e for e in result.errors)


def test_identity_record_required_fields_match_schema() -> None:
    schema = json.loads(
        (ROOT / "contracts" / "instrument-identity-v2.schema.json").read_text()
    )
    required = schema["required"]
    good = {
        "instrument_class": "REIT", "venue": "NSE", "exchange": "NSE",
        "segment": "NSE_EQ", "jurisdiction": "IN",
        "identity_schema_version": "v2",
        "fields": {"isin": "INE002A01018", "series": "EQ"},
    }
    assert validate_identity_record(good) == []
    for field in required:
        broken = {k: v for k, v in good.items() if k != field}
        assert validate_identity_record(broken) != [], field
    conflicting = {**good, "exchange": "BSE"}
    assert any("exchange" in e for e in validate_identity_record(conflicting))


def test_identity_rules_immutable() -> None:
    import nirnay.identity.models as instruments

    with pytest.raises(TypeError):
        instruments.V2_IDENTITY_FIELDS["REIT"] = ("isin",)  # type: ignore[index]
    with pytest.raises(TypeError):
        instruments._STATE_RANK["DISCOVERED"] = 99  # type: ignore[index]
    with pytest.raises(TypeError):
        instruments._MINIMUM_STATE["RESEARCH"] = "DISCOVERED"  # type: ignore[index]


def test_mic_snapshot_digest_recomputes() -> None:
    import hashlib

    snapshot = json.loads((ROOT / "governance" / "mic-source-snapshot.json").read_text())
    recomputed = hashlib.sha256(
        json.dumps(snapshot["entries"], sort_keys=True).encode()
    ).hexdigest()
    assert recomputed == snapshot["entries_digest"]
    xlsx = ROOT / "wp02-correction-evidence" / "ISO10383_MIC.xlsx"
    if xlsx.is_file():
        assert hashlib.sha256(xlsx.read_bytes()).hexdigest() == snapshot["dataset_sha256"]


# --- adversarial capability tests ----------------------


def test_genesis_must_start_discovered() -> None:
    for state in ("SPECIFIED", "RESEARCH_QUALIFIED", "BACKTEST_QUALIFIED",
                  "PAPER_QUALIFIED", "LIVE_QUALIFIED"):
        registry = IsolatedCapabilityRegistry()
        with pytest.raises(CapabilityConflictError):
            registry.register(_capability(state))


def test_lifecycle_cannot_skip_gates() -> None:
    registry = IsolatedCapabilityRegistry()
    genesis = _capability("DISCOVERED", effective_from_ns=1, recorded_at_ns=1)
    registry.register(genesis)
    with pytest.raises(CapabilityConflictError):
        registry.register(_successor(genesis, "LIVE_QUALIFIED", 2))
    with pytest.raises(CapabilityConflictError):
        registry.register(_successor(genesis, "RESEARCH_QUALIFIED", 2))


def test_degraded_recovery_cannot_escalate() -> None:
    registry = IsolatedCapabilityRegistry()
    head = _chain_to(registry, "RESEARCH_QUALIFIED")
    degraded = _successor(head, "DEGRADED", 7)
    registry.register(degraded)
    with pytest.raises(CapabilityConflictError):
        registry.register(_successor(degraded, "LIVE_QUALIFIED", 8))
    recovered = _successor(degraded, "RESEARCH_QUALIFIED", 8)
    registry.register(recovered)


def test_future_effective_and_missing_time_deny() -> None:
    registry = CapabilityRegistry()
    record = CapabilityRecord(
        jurisdiction="IN", venue="NSE", segment="NSE_FO",
        instrument_class="EQUITY_FUTURE", provider="upstox", provider_kind="BROKER",
        operation="ORDER_ENTRY", state="DISCOVERED",
        effective_from_ns=999_999_999_999_999, recorded_at_ns=1,
    )
    registry.register(record)
    # No as_of and no clock: production evaluation cannot silently authorize.
    assert not registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "ORDER_ENTRY"
    ).allowed
    assert not registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "ORDER_ENTRY", as_of_ns=1000
    ).allowed


def test_arbitrary_evidence_never_authorizes() -> None:
    registry = IsolatedCapabilityRegistry()
    head = _chain_to(registry, "LIVE_QUALIFIED")
    decision = registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    )
    assert not decision.allowed and "not verified" in decision.reason
    registry.evidence_verifier.approve(head)
    assert registry.evaluate(
        "IN", "NSE", "NSE_FO", "EQUITY_FUTURE", "upstox", "RESEARCH"
    ).allowed


def test_provider_unknown_and_kind_mismatch() -> None:
    # Unknown provider: DISCOVERED only, progression rejected at validation.
    unknown = _capability(
        "RESEARCH_QUALIFIED", provider="totally_fake_provider", test_only=False,
        record_version=1,
    )
    with pytest.raises(TaxonomyError):
        unknown.validate()
    discovered_unknown = _capability(
        "DISCOVERED", provider="totally_fake_provider", test_only=False
    )
    discovered_unknown.validate()
    # Known provider with wrong kind is rejected.
    with pytest.raises(TaxonomyError):
        _capability(
            "DISCOVERED", provider="upstox", provider_kind="DATA_VENDOR", test_only=False
        ).validate()


def test_hk_jurisdiction_valid_but_unseeded_denies() -> None:
    from nirnay.identity.models import JURISDICTIONS

    assert "HK" in JURISDICTIONS
    registry = CapabilityRegistry()
    decision = registry.evaluate(
        "HK", "HKEX", "HK_EQ", "CASH_EQUITY", "upstox", "RESEARCH", as_of_ns=1000
    )
    assert not decision.allowed
    schema = json.loads(
        (ROOT / "contracts" / "instrument-capability-v2.schema.json").read_text()
    )
    hk_doc = {
        "schema_version": 2,
        "records": [
            {
                "jurisdiction": "HK", "venue": "HKEX", "segment": "HK_EQ",
                "instrument_class": "CASH_EQUITY", "provider": "upstox",
                "provider_kind": "BROKER", "operation": "RESEARCH",
                "state": "DISCOVERED", "rights_ref": None, "evidence_digest": None,
                "test_only": False, "record_version": 1, "supersedes_digest": None,
                "effective_from_ns": 1, "effective_to_ns": None, "recorded_at_ns": 1,
                "schema_version": 2,
            }
        ],
    }
    assert list(Draft202012Validator(schema).iter_errors(hk_doc)) == []


def test_superseded_alias_cannot_use_ordinary_correction() -> None:
    registry = AliasRegistry()
    superseded = _alias(status="SUPERSEDED", known_from_ns=100)
    registry.register(superseded)
    with pytest.raises(TaxonomyError):
        registry.register_correction(
            superseded,
            _alias(
                instrument_id="NIRNAY-CASH_EQUITY-" + "e" * 32, known_from_ns=200
            ),
        )



def test_repeated_degraded_cycles_recover_to_immediate_previous_state() -> None:
    registry = IsolatedCapabilityRegistry()
    research = _chain_to(registry, "RESEARCH_QUALIFIED")
    degraded = _successor(research, "DEGRADED", 7)
    registry.register(degraded)
    recovered_research = _successor(degraded, "RESEARCH_QUALIFIED", 8)
    registry.register(recovered_research)
    backtest = _successor(recovered_research, "BACKTEST_QUALIFIED", 9)
    registry.register(backtest)
    degraded_again = _successor(backtest, "DEGRADED", 10)
    registry.register(degraded_again)
    recovered_backtest = _successor(degraded_again, "BACKTEST_QUALIFIED", 11)
    registry.register(recovered_backtest)
    assert recovered_backtest.state == "BACKTEST_QUALIFIED"


def test_migration_requires_authenticated_attestation() -> None:
    from nirnay.identity.models import MigrationAttestation

    record = _capability("LIVE_QUALIFIED", effective_from_ns=1, recorded_at_ns=1)
    registry = IsolatedCapabilityRegistry()
    with pytest.raises(CapabilityConflictError):
        registry.register_migration(
            record,
            MigrationAttestation("wrong-attestor", "wrong-approval", record.digest()),
        )
    with pytest.raises(CapabilityConflictError):
        CapabilityRegistry().register_migration(
            record,
            MigrationAttestation("test-attestor", "test-approval:1", record.digest()),
        )
