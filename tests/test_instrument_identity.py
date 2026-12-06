from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from instrument_master import observation
from nirnay.instrument_identity import (
    IdentityError,
    RegistryRecord,
    RegistryRevision,
    canonical_json,
    class_rules,
    contract_digest,
    decimal_text,
    derive_instrument_id,
    derive_reference_asset_id,
    identity_contract_bytes,
    identity_definition_digest,
    identity_preimage,
    registry_contract_bytes,
    resolve_provider_instrument,
    sha256_hex,
    validate_revision,
    verify_definition_document,
    verify_resolution_proof,
)
from nirnay.research.quantlab.providers import FyersV3Normalizer, UpstoxV3Normalizer

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "contracts" / "fixtures"


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def registry_fixture():
    payload = load("instrument-registry-revision.json")
    revision = RegistryRevision(
        records=tuple(RegistryRecord(**row) for row in payload["revision"]["records"]),
        identity_contract_digest=payload["revision"]["identity_contract_digest"],
        registry_revision_digest=payload["revision"]["registry_revision_digest"],
        resolver_algorithm_version=payload["revision"]["resolver_algorithm_version"],
        registry_version=payload["revision"]["registry_version"],
    )
    return payload, revision


def replace_revision(revision: RegistryRevision, records) -> RegistryRevision:
    unsigned = {
        "identity_contract_digest": revision.identity_contract_digest,
        "records": records,
        "registry_version": revision.registry_version,
        "resolver_algorithm_version": revision.resolver_algorithm_version,
    }
    return RegistryRevision(
        records=tuple(RegistryRecord(**row) for row in records),
        identity_contract_digest=revision.identity_contract_digest,
        registry_revision_digest=sha256_hex(canonical_json(unsigned)),
        resolver_algorithm_version=revision.resolver_algorithm_version,
        registry_version=revision.registry_version,
    )


def registry_record(kind: str, family: str, record_id: str, payload: dict) -> dict:
    return {
        "family_id": family,
        "ingested_at_utc_ns": 1700000001000000000,
        "observed_at_utc_ns": 1700000000000000000,
        "payload": payload,
        "payload_digest": sha256_hex(canonical_json(payload)),
        "record_id": record_id,
        "record_kind": kind,
        "registry_version": "instrument-registry-v2",
        "source_digest": "33d05db39c4419595553028ca8c24cd68f5ff950c4367cd58e2c2f3f29a430a0",
        "supersedes": None,
        "tombstone": False,
        "valid_from": "2026-01-01",
        "valid_to": None,
    }


def add_instrument_records(
    rows: list,
    instrument_class: str,
    exchange: str,
    segment: str,
    fields: dict,
    listing_id: str,
    provider_key: str,
) -> str:
    canonical_id = derive_instrument_id(instrument_class, exchange, segment, fields)
    definition = {
        "canonical_instrument_id": canonical_id,
        "exchange": exchange,
        "fields": fields,
        "identity_definition_digest": identity_definition_digest(
            instrument_class, exchange, segment, fields
        ),
        "identity_schema_version": "v1",
        "instrument_class": instrument_class,
        "segment": segment,
    }
    listing = {
        "canonical_instrument_id": canonical_id,
        "listing_id": listing_id,
        "trading_symbol": provider_key,
    }
    mapping = {
        "listing_id": listing_id,
        "provider": "upstox",
        "provider_instrument_id": provider_key,
    }
    rows.extend(
        (
            registry_record(
                "INSTRUMENT_DEFINITION",
                canonical_id,
                "definition-" + provider_key,
                definition,
            ),
            registry_record("LISTING", listing_id, "listing-" + provider_key, listing),
            registry_record(
                "PROVIDER_MAPPING",
                "upstox:" + provider_key,
                "mapping-" + provider_key,
                mapping,
            ),
        )
    )
    return canonical_id


def test_every_valid_identity_matches_golden_schema_and_digest() -> None:
    schema = json.loads(
        (ROOT / "contracts" / "instrument-identity-v1.schema.json").read_text()
    )
    validator = Draft202012Validator(schema)
    for expected in load("instrument-identity-valid.json")["identities"]:
        definition = {
            key: value
            for key, value in expected.items()
            if key != "canonical_preimage_hex"
        }
        validator.validate(definition)
        actual = derive_instrument_id(
            expected["instrument_class"],
            expected["exchange"],
            expected["segment"],
            expected["fields"],
        )
        assert actual == expected["canonical_instrument_id"]
        assert (
            identity_definition_digest(
                expected["instrument_class"],
                expected["exchange"],
                expected["segment"],
                expected["fields"],
            )
            == expected["identity_definition_digest"]
        )
        if expected["instrument_class"] != "CASH_EQUITY":
            assert (
                identity_preimage(
                    expected["instrument_class"],
                    expected["exchange"],
                    expected["segment"],
                    expected["fields"],
                ).hex()
                == expected["canonical_preimage_hex"]
            )


def test_invalid_golden_cases_are_rejected() -> None:
    for case in load("instrument-identity-invalid.json")["cases"]:
        with pytest.raises(IdentityError, match=case["error"]):
            derive_instrument_id(
                case["class"],
                case.get("exchange", "NSE"),
                case.get("segment", "NSE_EQ"),
                case["fields"],
            )


def test_canonical_json_control_escapes_and_integer_boundaries() -> None:
    fixture = load("instrument-canonical-json.json")
    for case in fixture["valid_values"]:
        assert canonical_json(case["value"]).hex() == case["canonical_hex"]
    for value in fixture["invalid_values"] + [18446744073709551616]:
        with pytest.raises(IdentityError):
            canonical_json(value)
    assert decimal_text("123456789012345678901234567890", "strike") == (
        "123456789012345678901234567890"
    )


def test_definition_document_envelope_is_strict() -> None:
    definition = copy.deepcopy(load("instrument-identity-valid.json")["identities"][0])
    definition.pop("canonical_preimage_hex", None)
    verify_definition_document(definition)
    for mutate in (
        lambda row: row.pop("identity_schema_version"),
        lambda row: row.update(identity_schema_version="v2"),
        lambda row: row.update(unexpected=True),
        lambda row: row.pop("identity_definition_digest"),
        lambda row: row.update(fields=[]),
    ):
        invalid = copy.deepcopy(definition)
        mutate(invalid)
        with pytest.raises(IdentityError):
            verify_definition_document(invalid)
    etf = copy.deepcopy(load("instrument-identity-valid.json")["identities"][1])
    etf.pop("canonical_preimage_hex")
    etf["fields"] = dict(etf["fields"], ets=etf["fields"]["series"])
    etf["fields"].pop("series")
    with pytest.raises(IdentityError, match="require series"):
        verify_definition_document(etf)
    option = next(
        copy.deepcopy(row)
        for row in load("instrument-identity-valid.json")["identities"]
        if row["instrument_class"] == "EQUITY_OPTION"
    )
    option.pop("canonical_preimage_hex")
    option["fields"]["option_type"] = "CALL"
    with pytest.raises(IdentityError, match="require CE or PE"):
        verify_definition_document(option)
    for value in ([], {}):
        invalid_option = copy.deepcopy(option)
        invalid_option["fields"]["option_type"] = value
        with pytest.raises(IdentityError, match="require CE or PE"):
            verify_definition_document(invalid_option)


def test_legacy_cash_id_is_exact_and_raw_fields_are_not_normalized() -> None:
    fields = {"isin": "INE002A01018", "trading_series": "EQ"}
    assert derive_instrument_id("CASH_EQUITY", "NSE", "NSE_EQ", fields) == (
        "NSE-CASH-14cfc95d85251914eae612536c350312"
    )


def test_class_rules_cover_all_ten_classes() -> None:
    assert len(class_rules()) == 10
    assert set(class_rules()) == {
        "CASH_EQUITY",
        "ETF",
        "INDEX",
        "EQUITY_FUTURE",
        "EQUITY_OPTION",
        "CURRENCY_FUTURE",
        "CURRENCY_OPTION",
        "COMMODITY_FUTURE",
        "COMMODITY_OPTION",
        "OTHER_APPROVED",
    }
    with pytest.raises(TypeError):
        class_rules()["CASH_EQUITY"] = {}
    with pytest.raises(TypeError):
        class_rules()["CASH_EQUITY"]["identity_fields"][0] = "changed"
    with pytest.raises(AttributeError):
        class_rules()["CASH_EQUITY"]["identity_fields"].append("changed")


def test_underlier_classes_are_enforced() -> None:
    fields = {
        "contract_series_id": "USDINR26DECFUT",
        "underlying_reference_class": "CASH_EQUITY",
        "underlying_reference_id": "NSE-CASH-14cfc95d85251914eae612536c350312",
        "expiry": "2026-12-31",
    }
    with pytest.raises(IdentityError, match="not permitted"):
        derive_instrument_id("CURRENCY_FUTURE", "NSE", "NSE_CD", fields)


def test_reference_assets_are_typed_and_deterministic() -> None:
    fields = {"exchange": "NSE", "segment": "NSE_CD", "currency": "USDINR"}
    first = derive_reference_asset_id("CURRENCY_PAIR", fields)
    assert first == derive_reference_asset_id("CURRENCY_PAIR", fields)
    assert first.startswith("REFERENCE-CURRENCY_PAIR-")
    with pytest.raises(IdentityError):
        derive_reference_asset_id("OTHER_APPROVED", fields)


def test_effective_correction_and_immutable_correction_have_distinct_effects() -> None:
    fields = {
        "contract_series_id": "NIFTY26DECFUT",
        "underlying_reference_class": "CASH_EQUITY",
        "underlying_reference_id": "NSE-CASH-14cfc95d85251914eae612536c350312",
        "expiry": "2026-12-31",
    }
    original = derive_instrument_id("EQUITY_FUTURE", "NSE", "NSE_FO", fields)
    effective = dict(fields, tick_size="0.05")
    assert derive_instrument_id("EQUITY_FUTURE", "NSE", "NSE_FO", effective) == original
    assert identity_definition_digest("EQUITY_FUTURE", "NSE", "NSE_FO", effective) != (
        identity_definition_digest("EQUITY_FUTURE", "NSE", "NSE_FO", fields)
    )
    changed_underlier = dict(
        fields, underlying_reference_id="NSE-CASH-00000000000000000000000000000000"
    )
    assert (
        derive_instrument_id("EQUITY_FUTURE", "NSE", "NSE_FO", changed_underlier)
        != original
    )


def test_immutable_registry_revision_and_proof_match_golden_values() -> None:
    expected, revision = registry_fixture()
    validate_revision(revision)
    proof = resolve_provider_instrument(
        revision, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
    )
    assert proof.as_dict() == expected["expected_proof"]
    verify_resolution_proof(proof, revision)


def test_old_revision_still_resolves_after_registry_advances() -> None:
    _expected, revision = registry_fixture()
    rows = [row.as_dict() for row in revision.records]
    mapping = next(row for row in rows if row["record_kind"] == "PROVIDER_MAPPING")
    mapping["supersedes"] = None
    mapping["observed_at_utc_ns"] = 1700000003000000000
    mapping["ingested_at_utc_ns"] = 1700000003000000000
    mapping["payload"] = dict(mapping["payload"], listing_id="new-listing")
    mapping["payload_digest"] = sha256_hex(canonical_json(mapping["payload"]))
    advanced = replace_revision(revision, rows)
    assert advanced.registry_revision_digest != revision.registry_revision_digest
    proof = resolve_provider_instrument(
        revision, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
    )
    verify_resolution_proof(proof, revision)


def test_invalid_visible_mapping_head_does_not_fallback_to_parent() -> None:
    _expected, revision = registry_fixture()
    rows = [row.as_dict() for row in revision.records]
    parent = next(row for row in rows if row["record_kind"] == "PROVIDER_MAPPING")
    child = copy.deepcopy(parent)
    child["record_id"] = "mapping-v2"
    child["supersedes"] = "mapping-v1"
    child["tombstone"] = True
    rows.append(child)
    advanced = replace_revision(revision, rows)
    with pytest.raises(IdentityError, match="unresolved"):
        resolve_provider_instrument(
            advanced, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
        )


def test_lifecycle_failures_are_scoped_to_the_affected_resolution() -> None:
    _expected, revision = registry_fixture()
    rows = [row.as_dict() for row in revision.records]
    duplicate = copy.deepcopy(rows[0])
    duplicate["record_id"] = "definition-zz"
    rows.insert(1, duplicate)
    multiple = replace_revision(revision, rows)
    validate_revision(multiple)
    with pytest.raises(IdentityError, match="multiple or missing visible heads"):
        resolve_provider_instrument(
            multiple, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
        )
    rows = [row.as_dict() for row in revision.records]
    conflicting = copy.deepcopy(rows[0])
    conflicting["payload"] = dict(conflicting["payload"], tick_size="0.05")
    conflicting["payload_digest"] = sha256_hex(canonical_json(conflicting["payload"]))
    rows.insert(1, conflicting)
    conflicted = replace_revision(revision, rows)
    validate_revision(conflicted)
    with pytest.raises(IdentityError, match="conflicting duplicate"):
        resolve_provider_instrument(
            conflicted, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
        )


def test_unrelated_lifecycle_failure_does_not_block_valid_resolution() -> None:
    _expected, revision = registry_fixture()
    rows = [row.as_dict() for row in revision.records]
    mapping = next(row for row in rows if row["record_kind"] == "PROVIDER_MAPPING")
    other = copy.deepcopy(mapping)
    other["family_id"] = "other:KEY"
    other["record_id"] = "other-mapping-v1"
    other["payload"] = dict(
        other["payload"], provider="other", provider_instrument_id="KEY"
    )
    other["payload_digest"] = sha256_hex(canonical_json(other["payload"]))
    second = copy.deepcopy(other)
    second["record_id"] = "other-mapping-v2"
    rows.extend((other, second))
    rows.sort(key=lambda row: (row["record_kind"], row["family_id"], row["record_id"]))
    advanced = replace_revision(revision, rows)
    validate_revision(advanced)
    resolve_provider_instrument(
        advanced, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
    )
    with pytest.raises(IdentityError, match="multiple or missing visible heads"):
        resolve_provider_instrument(
            advanced, "other", "KEY", "2026-06-01", 1700000002000000000
        )


def test_identical_record_retry_is_idempotent_in_supersession_chain() -> None:
    _expected, revision = registry_fixture()
    rows = [row.as_dict() for row in revision.records]
    mapping = next(row for row in rows if row["record_kind"] == "PROVIDER_MAPPING")
    child = copy.deepcopy(mapping)
    child["record_id"] = "mapping-v2"
    child["supersedes"] = "mapping-v1"
    rows.extend((child, copy.deepcopy(mapping)))
    rows.sort(key=lambda row: (row["record_kind"], row["family_id"], row["record_id"]))
    advanced = replace_revision(revision, rows)
    validate_revision(advanced)
    resolve_provider_instrument(
        advanced, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
    )


def test_knowledge_time_and_half_open_intervals_are_enforced() -> None:
    _expected, revision = registry_fixture()
    with pytest.raises(IdentityError, match="knowledge time"):
        resolve_provider_instrument(revision, "upstox", "TEST_KEY", "2026-06-01", 1)
    rows = [row.as_dict() for row in revision.records]
    for row in rows:
        row["valid_to"] = "2026-06-01"
    bounded = replace_revision(revision, rows)
    with pytest.raises(IdentityError, match="validity interval"):
        resolve_provider_instrument(
            bounded, "upstox", "TEST_KEY", "2026-06-01", 1700000002000000000
        )


def test_malformed_listing_fields_match_native_rejection() -> None:
    _expected, revision = registry_fixture()
    for case in load("instrument-registry-invalid.json")["listing_field_cases"]:
        rows = [row.as_dict() for row in revision.records]
        listing = next(row for row in rows if row["record_kind"] == "LISTING")
        listing["payload"][case["field"]] = case["value"]
        listing["payload_digest"] = sha256_hex(canonical_json(listing["payload"]))
        with pytest.raises(IdentityError, match=case["error"]):
            resolve_provider_instrument(
                replace_revision(revision, rows),
                "upstox",
                "TEST_KEY",
                "2026-06-01",
                1700000002000000000,
            )


def test_exactly_one_active_listing_is_required() -> None:
    _expected, revision = registry_fixture()
    rows = [row.as_dict() for row in revision.records]
    listing = next(row for row in rows if row["record_kind"] == "LISTING")
    second = copy.deepcopy(listing)
    second["family_id"] = "NSE-CASH-LISTING-SECOND"
    second["record_id"] = "listing-v2-second"
    second["payload"] = dict(second["payload"], listing_id=second["family_id"])
    second["payload_digest"] = sha256_hex(canonical_json(second["payload"]))
    rows.append(second)
    rows.sort(key=lambda row: (row["record_kind"], row["family_id"], row["record_id"]))
    with pytest.raises(IdentityError, match="exactly one active listing"):
        resolve_provider_instrument(
            replace_revision(revision, rows),
            "upstox",
            "TEST_KEY",
            "2026-06-01",
            1700000002000000000,
        )
    second["valid_to"] = "2026-06-01"
    rows.sort(key=lambda row: (row["record_kind"], row["family_id"], row["record_id"]))
    resolve_provider_instrument(
        replace_revision(revision, rows),
        "upstox",
        "TEST_KEY",
        "2026-06-01",
        1700000002000000000,
    )


def test_derivative_resolution_binds_instrument_underlier() -> None:
    _expected, revision = registry_fixture()
    identity = next(
        row
        for row in load("instrument-identity-valid.json")["identities"]
        if row["instrument_class"] == "EQUITY_FUTURE"
    )
    rows = [row.as_dict() for row in revision.records]
    add_instrument_records(
        rows,
        identity["instrument_class"],
        identity["exchange"],
        identity["segment"],
        identity["fields"],
        "FUT-LISTING",
        "FUT_KEY",
    )
    rows.sort(key=lambda row: (row["record_kind"], row["family_id"], row["record_id"]))
    proof = resolve_provider_instrument(
        replace_revision(revision, rows),
        "upstox",
        "FUT_KEY",
        "2026-06-01",
        1700000002000000000,
    )
    assert proof.instrument_class == "EQUITY_FUTURE"


def test_derivative_resolution_rejects_missing_and_mismatched_reference_asset() -> None:
    _expected, revision = registry_fixture()
    identity = next(
        row
        for row in load("instrument-identity-valid.json")["identities"]
        if row["instrument_class"] == "CURRENCY_FUTURE"
    )
    rows = [row.as_dict() for row in revision.records]
    add_instrument_records(
        rows,
        identity["instrument_class"],
        identity["exchange"],
        identity["segment"],
        identity["fields"],
        "CURRENCY-FUT-LISTING",
        "CURRENCY_FUT_KEY",
    )
    reference_id = identity["fields"]["underlying_reference_id"]
    reference_fields = {
        "exchange": "NSE",
        "segment": "NSE_CD",
        "currency": "USDINR",
    }
    assert derive_reference_asset_id("CURRENCY_PAIR", reference_fields) == reference_id
    reference_payload = {
        "fields": reference_fields,
        "reference_asset_id": reference_id,
        "reference_class": "CURRENCY_PAIR",
        "reference_schema_version": "v1",
    }
    rows.append(
        registry_record(
            "REFERENCE_ASSET",
            reference_id,
            "reference-currency-pair",
            reference_payload,
        )
    )
    rows.sort(key=lambda row: (row["record_kind"], row["family_id"], row["record_id"]))
    proof = resolve_provider_instrument(
        replace_revision(revision, rows),
        "upstox",
        "CURRENCY_FUT_KEY",
        "2026-06-01",
        1700000002000000000,
    )
    assert proof.instrument_class == "CURRENCY_FUTURE"

    reference = next(row for row in rows if row["record_kind"] == "REFERENCE_ASSET")
    reference["payload"] = dict(
        reference["payload"], fields=dict(reference_fields, currency="EURINR")
    )
    reference["payload_digest"] = sha256_hex(canonical_json(reference["payload"]))
    with pytest.raises(IdentityError, match="reference asset identity mismatch"):
        resolve_provider_instrument(
            replace_revision(revision, rows),
            "upstox",
            "CURRENCY_FUT_KEY",
            "2026-06-01",
            1700000002000000000,
        )

    rows.remove(reference)
    with pytest.raises(IdentityError, match="reference asset is unresolved"):
        resolve_provider_instrument(
            replace_revision(revision, rows),
            "upstox",
            "CURRENCY_FUT_KEY",
            "2026-06-01",
            1700000002000000000,
        )


def test_foreign_registry_versions_are_rejected() -> None:
    _expected, revision = registry_fixture()
    invalid = RegistryRevision(
        records=revision.records,
        identity_contract_digest=revision.identity_contract_digest,
        registry_revision_digest=revision.registry_revision_digest,
        resolver_algorithm_version=revision.resolver_algorithm_version,
        registry_version="instrument-registry-v1",
    )
    with pytest.raises(IdentityError, match="unsupported registry version"):
        validate_revision(invalid)


def test_registry_contract_resource_matches_normative_contract() -> None:
    assert (
        registry_contract_bytes()
        == (ROOT / "contracts" / "instrument-registry-v2.schema.json").read_bytes()
    )
    assert contract_digest() == sha256_hex(identity_contract_bytes())


def test_static_provider_maps_do_not_assign_identity_without_a_proof() -> None:
    message = {
        "currentTs": 1_700_000_000_000,
        "feeds": {
            "NSE_EQ|TEST": {
                "fullFeed": {
                    "marketFF": {
                        "ltpc": {"ltp": 100, "ltq": 1, "ltt": 1_600_000_000_000},
                        "marketLevel": {
                            "bidAskQuote": [
                                {"bidP": 99, "askP": 101, "bidQ": 1, "askQ": 1}
                            ]
                        },
                        "vtt": 10,
                    }
                }
            }
        },
    }
    normalizer = UpstoxV3Normalizer(instrument_map={"NSE_EQ|TEST": "LEGACY-UNVERIFIED"})
    event = normalizer.normalize(message, received_utc_ns=1_700_000_000_000_000_000)[0]
    assert event.instrument_id is None
    assert "identity_unresolved" in event.quality_flags


def test_normalizers_use_injected_resolution_proofs() -> None:
    class Proof:
        canonical_instrument_id = "NSE-CASH-14cfc95d85251914eae612536c350312"
        exchange = "NSE"
        listing_id = "NSE-EQ"

    message = {
        "type": "sf",
        "symbol": "NSE:TEST",
        "ltp": 100,
        "bid_price": 99,
        "ask_price": 101,
        "exch_feed_time": 1_600_000_000,
        "last_traded_time": 1_600_000_000,
        "vol_traded_today": 10,
        "last_traded_qty": 1,
    }
    unresolved = FyersV3Normalizer(
        instrument_map={"NSE:TEST": "LEGACY-UNVERIFIED"}
    ).normalize_observations(message, received_utc_ns=1_700_000_000_000_000_000)[0]
    assert unresolved.instrument_id is None
    resolved = FyersV3Normalizer(
        identity_resolver=lambda identifier, market_date, known_at: Proof()
    ).normalize_observations(message, received_utc_ns=1_700_000_000_000_000_000)[0]
    assert resolved.instrument_id == Proof.canonical_instrument_id
    assert resolved.venue == "NSE"


def test_v1_observation_loader_rejects_foreign_registry_versions() -> None:
    with pytest.raises(ValueError, match="unsupported registry_version"):
        observation(
            "NSE-CASH-14cfc95d85251914eae612536c350312",
            "provider:upstox:provider_key",
            "TEST_KEY",
            observed_at="2026-01-01T00:00:00Z",
            source_digest="a" * 64,
            registry_version="instrument-registry-v2",
        )
