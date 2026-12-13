"""Offline tests for the full-universe instrument taxonomy."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from test_loader_support import load_test_module

ROOT = Path(__file__).resolve().parent.parent
taxonomy = load_test_module(
    "quant_instrument_taxonomy_test",
    ROOT / "python" / "src" / "nirnay" / "identity" / "taxonomy.py",
)
IC = taxonomy.InstrumentClass
FD = taxonomy.FieldDisposition

SAMPLE_VALUES: dict[str, str] = {
    "exchange": "TESTEX",
    "segment": "TESTSEG",
    "isin": "INE000000123",
    "trading_series": "TESTSERIES",
    "ets": "TESTETS",
    "series": "TESTSERIES",
    "index_id": "TESTINDEXID",
    "currency": "INR",
    "underlying": "TESTUNDERLYING",
    "expiry": "2026-12-31",
    "lot_size": "1",
    "tick_size": "0.05",
    "multiplier": "1",
    "strike": "100.50",
    "option_type": "CE",
    "quote_convention": "TESTQUOTE",
    "delivery_mode": "TESTDELIVERY",
    "settlement_type": "TESTSETTLEMENT",
    "contract_id": "TESTCONTRACT",
    "contract_schema_version": "v1",
    "fund_house_id": "TESTFUNDHOUSE",
    "scheme_id": "TESTSCHEME",
    "plan": "DIRECT",
    "option": "GROWTH",
}
GREEKS = ("delta", "gamma", "theta", "vega", "rho")
DERIVATIVES = tuple(item for item in IC if "FUTURE" in item or "OPTION" in item)


def _fields(instrument_class: Any, **overrides: Any) -> dict[str, Any]:
    """Build a synthetic record from the declared class schema."""
    record = {
        name: SAMPLE_VALUES[name]
        for name in taxonomy.identity_fields(instrument_class)
        if name in SAMPLE_VALUES
    }
    record.update(overrides)
    return record


def _expect(volume: FD, open_interest: FD, greeks: FD) -> dict[str, FD]:
    """Build expected dispositions for the non-price analytics fields."""
    result = {"volume": volume, "open_interest": open_interest}
    result.update({name: greeks for name in GREEKS})
    return result


def test_enum_vocabulary_is_exact():
    """Class and disposition names and values are the public vocabulary."""
    classes = {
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
        "REIT",
        "INVIT",
        "DEBT_GOVERNMENT",
        "DEBT_CORPORATE",
        "MUTUAL_FUND",
    }
    dispositions = {
        "SUPPORTED",
        "NOT_APPLICABLE",
        "NOT_PROVIDED",
        "NOT_ENTITLED",
        "UNKNOWN",
        "INVALID",
    }
    assert {item.name for item in IC} == classes
    assert {item.value for item in IC} == classes
    assert {item.name for item in FD} == dispositions
    assert {item.value for item in FD} == dispositions
    assert all(isinstance(item, str) for item in (*IC, *FD))


def test_every_class_has_a_distinct_explicit_schema():
    """The identity map covers every class with class-specific fields."""
    assert set(taxonomy.IDENTITY_FIELDS) == set(IC)
    schemas = [taxonomy.identity_fields(item) for item in IC]
    shared_shape = ("exchange", "segment", "isin", "series")
    for cls in (IC.REIT, IC.INVIT, IC.DEBT_GOVERNMENT, IC.DEBT_CORPORATE):
        assert taxonomy.identity_fields(cls) == shared_shape
    assert len({tuple(schema) for schema in schemas}) == len(IC) - 3
    for instrument_class, schema in zip(IC, schemas, strict=True):
        assert isinstance(schema, tuple)
        assert schema == taxonomy.IDENTITY_FIELDS[instrument_class]
        assert schema
        assert all(name in SAMPLE_VALUES for name in schema)


def test_every_class_validates_with_its_own_fields():
    """Synthetic records pass only when built from the class schema."""
    for instrument_class in IC:
        assert (
            taxonomy.validate_identity(
                instrument_class, _fields(instrument_class)
            )
            == []
        )


@pytest.mark.parametrize("instrument_class", list(IC))
def test_each_required_field_is_required(instrument_class):
    """Removing one required field produces a precise sorted error."""
    for name in taxonomy.identity_fields(instrument_class):
        if instrument_class is IC.ETF and name in ("ets", "series"):
            continue
        if instrument_class is IC.MUTUAL_FUND and name in (
            "isin",
            "fund_house_id",
            "scheme_id",
        ):
            continue
        record = _fields(instrument_class)
        record.pop(name)
        errors = taxonomy.validate_identity(instrument_class, record)
        assert f"missing required field: {name}" in errors
        assert errors == sorted(errors)


def test_etf_series_accepts_either_provider_field():
    """ETF series identity is explicit without demanding both aliases."""
    record = _fields(IC.ETF)
    record.pop("ets")
    record.pop("series")
    for name in ("ets", "series"):
        candidate = dict(record)
        candidate[name] = SAMPLE_VALUES[name]
        assert taxonomy.validate_identity(IC.ETF, candidate) == []
    errors = taxonomy.validate_identity(IC.ETF, record)
    assert "missing required field: ets" in errors
    assert "missing required field: series" in errors


def test_isin_is_not_a_universal_identity():
    """Index and contract classes carry no ISIN identity requirement."""
    for instrument_class in (IC.INDEX, *DERIVATIVES, IC.OTHER_APPROVED):
        assert "isin" not in taxonomy.identity_fields(instrument_class)
        assert (
            taxonomy.validate_identity(
                instrument_class, _fields(instrument_class)
            )
            == []
        )
        with_isin = _fields(instrument_class)
        with_isin["isin"] = SAMPLE_VALUES["isin"]
        errors = taxonomy.validate_identity(instrument_class, with_isin)
        assert any("isin present for" in error for error in errors)
    assert "isin" in taxonomy.identity_fields(IC.CASH_EQUITY)
    assert "isin" in taxonomy.identity_fields(IC.ETF)
    for cls in (IC.REIT, IC.INVIT, IC.DEBT_GOVERNMENT, IC.DEBT_CORPORATE):
        assert "isin" in taxonomy.identity_fields(cls)


def test_malformed_dates_strikes_and_contract_terms_are_rejected():
    """Malformed observations produce exact grammar errors."""
    for expiry in ("2026-13-45", "31-12-2026", "20261231", "2026-02-30"):
        record = _fields(IC.EQUITY_FUTURE, expiry=expiry)
        assert any(
            "malformed expiry" in error
            for error in taxonomy.validate_identity(IC.EQUITY_FUTURE, record)
        )
    for strike in ("abc", "0", "-1", float("nan"), float("inf"), True):
        record = _fields(IC.EQUITY_OPTION, strike=strike)
        assert any(
            "malformed strike" in error
            for error in taxonomy.validate_identity(IC.EQUITY_OPTION, record)
        )
    for name in ("lot_size", "tick_size", "multiplier"):
        record = _fields(IC.COMMODITY_FUTURE, **{name: "bad"})
        assert any(
            f"malformed {name}" in error
            for error in taxonomy.validate_identity(IC.COMMODITY_FUTURE, record)
        )


def test_malformed_isin_and_option_type_are_rejected():
    """Format checks apply only where the field belongs to the schema."""
    errors = taxonomy.validate_identity(
        IC.CASH_EQUITY, _fields(IC.CASH_EQUITY, isin="bad")
    )
    assert "malformed isin: expected 12-character ISIN" in errors
    errors = taxonomy.validate_identity(
        IC.EQUITY_OPTION, _fields(IC.EQUITY_OPTION, option_type="XX")
    )
    assert "malformed option_type: expected CE, PE, CALL or PUT" in errors
    errors = taxonomy.validate_identity(
        IC.CASH_EQUITY, _fields(IC.CASH_EQUITY, exchange=42)
    )
    assert "invalid exchange: expected non-empty string" in errors


def test_unknown_classes_and_non_mappings_fail_closed():
    """Unsupported input is reported, not silently accepted."""
    assert taxonomy.validate_identity("NOT_A_CLASS", {}) == [
        "unknown instrument class: 'NOT_A_CLASS'"
    ]
    assert taxonomy.identity_fields("NOT_A_CLASS") == ()
    assert taxonomy.validate_identity(IC.CASH_EQUITY, []) == [
        "identity fields must be a mapping"
    ]
    assert set(taxonomy.applicable_fields("NOT_A_CLASS").values()) == {
        FD.UNKNOWN
    }


@pytest.mark.parametrize(
    ("instrument_class", "expected"),
    [
        (
            IC.CASH_EQUITY,
            _expect(FD.SUPPORTED, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.ETF,
            _expect(FD.SUPPORTED, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.REIT,
            _expect(FD.SUPPORTED, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.INVIT,
            _expect(FD.SUPPORTED, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.DEBT_GOVERNMENT,
            _expect(FD.UNKNOWN, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.DEBT_CORPORATE,
            _expect(FD.UNKNOWN, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.MUTUAL_FUND,
            _expect(FD.NOT_APPLICABLE, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.INDEX,
            _expect(FD.UNKNOWN, FD.NOT_APPLICABLE, FD.NOT_APPLICABLE),
        ),
        (
            IC.EQUITY_FUTURE,
            _expect(FD.SUPPORTED, FD.SUPPORTED, FD.NOT_APPLICABLE),
        ),
        (
            IC.CURRENCY_FUTURE,
            _expect(FD.SUPPORTED, FD.SUPPORTED, FD.NOT_APPLICABLE),
        ),
        (
            IC.COMMODITY_FUTURE,
            _expect(FD.SUPPORTED, FD.SUPPORTED, FD.NOT_APPLICABLE),
        ),
        (
            IC.EQUITY_OPTION,
            _expect(FD.SUPPORTED, FD.SUPPORTED, FD.SUPPORTED),
        ),
        (
            IC.CURRENCY_OPTION,
            _expect(FD.SUPPORTED, FD.SUPPORTED, FD.SUPPORTED),
        ),
        (
            IC.COMMODITY_OPTION,
            _expect(FD.SUPPORTED, FD.SUPPORTED, FD.SUPPORTED),
        ),
    ],
)
def test_dispositions_are_class_specific(instrument_class, expected):
    """OI, volume and Greeks depend on the declared instrument class."""
    dispositions = taxonomy.applicable_fields(instrument_class)
    assert set(dispositions) == set(taxonomy.ANALYTICS_FIELDS)
    assert all(isinstance(item, FD) for item in dispositions.values())
    assert not any(
        isinstance(item, (int, float)) for item in dispositions.values()
    )
    assert dispositions["close"] is FD.SUPPORTED
    for name, value in expected.items():
        assert dispositions[name] is value


def test_other_approved_has_no_inferred_dispositions():
    """An approval class without a contract carries UNKNOWN fields."""
    dispositions = taxonomy.applicable_fields(IC.OTHER_APPROVED)
    assert set(dispositions.values()) == {FD.UNKNOWN}
    assert (
        taxonomy.validate_identity(
            IC.OTHER_APPROVED, _fields(IC.OTHER_APPROVED)
        )
        == []
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (FD.SUPPORTED, FD.SUPPORTED),
        ("SUPPORTED", FD.SUPPORTED),
        (" supported ", FD.SUPPORTED),
        ("NOT-APPLICABLE", FD.NOT_APPLICABLE),
        ("not provided", FD.NOT_PROVIDED),
        ("NOT_ENTITLED", FD.NOT_ENTITLED),
        ("invalid", FD.INVALID),
        ("unknown", FD.UNKNOWN),
    ],
)
def test_normalise_disposition_accepts_canonical_labels(value, expected):
    """Canonical labels and harmless spacing variants are recognised."""
    result = taxonomy.normalise_disposition(value)
    assert isinstance(result, FD)
    assert result is expected


@pytest.mark.parametrize(
    "value",
    ["", "n/a", "MAYBE", "NOT_PROVIDED_X", 1, None, object(), ["SUPPORTED"]],
)
def test_normalise_disposition_fails_closed(value):
    """Unrecognised labels and non-strings map to UNKNOWN."""
    assert taxonomy.normalise_disposition(value) is FD.UNKNOWN


def test_module_declares_full_universe_scope_and_no_trade():
    """The public module contract states scope and operating limits."""
    doc = taxonomy.__doc__.lower()
    assert "full-universe" in doc
    assert "disposition" in doc
    assert "no security symbols" in doc
    assert "no provider qualification" in doc
    assert "no trade" in doc


def test_cpp_taxonomy_alignment_conformance_matrix():
    """R9-014/R9-023: C++ carries every taxonomy class and disposition."""
    header = (ROOT / "include" / "quant.hpp").read_text(encoding="utf-8")
    engine = (ROOT / "src" / "engine.cpp").read_text(encoding="utf-8")
    aligned_cpp = {
        "CASH_EQUITY": "kCashEquity",
        "ETF": "kEtf",
        "INDEX": "kIndex",
        "EQUITY_FUTURE": "kEquityFuture",
        "EQUITY_OPTION": "kEquityOption",
        "CURRENCY_FUTURE": "kCurrencyFuture",
        "CURRENCY_OPTION": "kCurrencyOption",
        "COMMODITY_FUTURE": "kCommodityFuture",
        "COMMODITY_OPTION": "kCommodityOption",
        "OTHER_APPROVED": "kOtherApproved",
        "REIT": "kReit",
        "INVIT": "kInvit",
        "DEBT_GOVERNMENT": "kDebtGovernment",
        "DEBT_CORPORATE": "kDebtCorporate",
        "MUTUAL_FUND": "kMutualFund",
    }
    assert set(aligned_cpp) == {item.value for item in IC}
    for canonical, cpp_name in aligned_cpp.items():
        assert cpp_name in header, canonical
        assert f'"{canonical}"' in engine, canonical
    for disposition in FD:
        assert f'"{disposition.value}"' in engine

    assert "kEquity" in header and "kDerivative" in header


def test_module_contains_no_security_symbol_constants():
    """No selected-security symbol appears anywhere in the taxonomy module."""
    source = (ROOT / "python" / "src" / "nirnay" / "identity" / "taxonomy.py").read_text(
        encoding="utf-8"
    )
    selected = re.compile(r"\b(?:SBIN|INFY|RELIANCE|TCS|HDFCBANK)\b")
    assert selected.search(source) is None
