"""Feature registry metadata tests (abstract specs, no market data)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from nirnay.research.cli import main
from nirnay.research.features import statistical, technical, volatility
from nirnay.research.features.registry import (
    FEATURE_SPECS,
    FeatureSpec,
    feature_digest_for,
    feature_specs_as_dicts,
    get_feature_spec,
    spec_digest,
    validate_feature_specs,
)


def test_registered_specs_cover_compute_families():
    validate_feature_specs()
    versions = {spec.feature_version for spec in FEATURE_SPECS}
    assert versions == {"technical.v1", "volatility.v1", "statistical.v1"}
    assert technical.FEATURE_VERSION in versions
    assert volatility.FEATURE_VERSION in versions
    assert statistical.FEATURE_VERSION in versions
    listed = feature_specs_as_dicts()
    assert [row["feature_version"] for row in listed] == sorted(versions)
    technical_spec = get_feature_spec("technical.v1")
    assert technical_spec.family == "technical"
    assert "roc" in technical_spec.output_names
    assert technical_spec.param_names == ("window", "fast", "slow")


def test_unknown_feature_version_fails_closed():
    with pytest.raises(ValueError, match="unknown feature_version"):
        get_feature_spec("features.v1")
    with pytest.raises(ValueError, match="unknown feature_version"):
        feature_digest_for("does-not-exist.v9")


def test_feature_digest_binds_spec_and_declared_config():
    base = feature_digest_for("technical.v1", {"window": 5, "fast": 3, "slow": 10})
    other_config = feature_digest_for(
        "technical.v1", {"window": 20, "fast": 3, "slow": 10}
    )
    other_version = feature_digest_for(
        "volatility.v1", {"window": 5, "short_window": 5, "long_window": 20}
    )
    assert base != other_config
    assert base != other_version
    assert base == feature_digest_for(
        "technical.v1", {"window": 5, "fast": 3, "slow": 10}
    )
    tampered = replace(
        get_feature_spec("technical.v1"), output_names=("sma", "roc")
    )
    assert spec_digest(tampered) != spec_digest(get_feature_spec("technical.v1"))
    with pytest.raises(ValueError, match="keys must be strings"):
        feature_digest_for("technical.v1", {1: "x"})


def test_registry_validation_rejects_duplicates_and_claims():
    spec = get_feature_spec("technical.v1")
    with pytest.raises(ValueError, match="duplicate feature_version"):
        validate_feature_specs((spec, spec))
    overlapping = FeatureSpec(
        feature_version="other.v1",
        family="other",
        output_names=("roc",),
        param_names=(),
    )
    with pytest.raises(ValueError, match="claimed by multiple"):
        validate_feature_specs((spec, overlapping))
    empty_outputs = replace(spec, output_names=())
    with pytest.raises(ValueError, match="declares no outputs"):
        validate_feature_specs((empty_outputs,))


def test_list_features_cli_prints_canonical_specs(capsys):
    assert main(["list-features"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "listed"
    assert payload["count"] == 3
    assert {row["feature_version"] for row in payload["features"]} == {
        "technical.v1",
        "volatility.v1",
        "statistical.v1",
    }


def test_make_batch_binds_lineage_to_registry_spec():
    from nirnay.research.features._common import FeatureRow, make_batch

    rows = [FeatureRow(timestamp_ns=1000, values={"roc": 0.1})]
    batch = make_batch(
        "technical.v1",
        rows,
        family="technical",
        declared_config={"window": 5, "fast": 3, "slow": 10},
    )
    assert batch.lineage.definition_sha256 == spec_digest(
        get_feature_spec("technical.v1")
    )
    with pytest.raises(ValueError, match="unknown feature_version"):
        make_batch("features.v1", rows, family="technical")
    with pytest.raises(ValueError, match="does not match registered family"):
        make_batch("technical.v1", rows, family="volatility")
    with pytest.raises(ValueError, match="undeclared feature parameters"):
        make_batch(
            "technical.v1",
            rows,
            family="technical",
            declared_config={"nope": 1},
        )
    bad_rows = [FeatureRow(timestamp_ns=1000, values={"nope": 0.1})]
    with pytest.raises(ValueError, match="undeclared feature outputs"):
        make_batch("technical.v1", bad_rows, family="technical")
