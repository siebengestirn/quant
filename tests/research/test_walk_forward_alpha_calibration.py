"""Abstract numeric tests for training-only walk-forward alpha calibration."""

from __future__ import annotations

import copy
import math

import pytest

from nirnay.research._canonical import content_hash
from nirnay.research.walk_forward import (
    CALIBRATION_METHOD,
    CALIBRATION_SCHEMA_VERSION,
    CalibrationIntegrityError,
    WalkForwardSplit,
    calibrate_walk_forward,
    verify_walk_forward_calibration,
)


def _inputs(
    count: int = 80,
) -> tuple[list[float], list[float], list[float]]:
    """Return deterministic abstract scores, outcomes, and explicit exposures."""
    scores = [((index * 17) % 23 - 11) / 10 for index in range(count)]
    outcomes = [
        0.02 * score + ((index * 7) % 5 - 2) / 1000
        for index, score in enumerate(scores)
    ]
    positions = [max(-1.0, min(1.0, score)) for score in scores]
    return scores, outcomes, positions


def _splits() -> list[WalkForwardSplit]:
    """Return three disjoint future tests with strictly expanding fits."""
    return [
        WalkForwardSplit(0, 0, 30, 31, 43),
        WalkForwardSplit(1, 0, 43, 44, 56),
        WalkForwardSplit(2, 0, 56, 57, 70),
    ]


def _report() -> dict:
    """Build the standard receipt-bound abstract calibration report."""
    scores, outcomes, positions = _inputs()
    return calibrate_walk_forward(
        scores,
        outcomes,
        splits=_splits(),
        positions=positions,
        cost_per_unit_turnover=0.0001,
        source_lineage={"input": "abstract-calibration:v1"},
    )


def test_refits_training_only_and_freezes_each_validation_model() -> None:
    """Validation outcomes cannot alter the model that predicted them."""
    scores, outcomes, positions = _inputs()
    first = _report()
    second = calibrate_walk_forward(
        scores,
        outcomes,
        splits=_splits(),
        positions=positions,
        cost_per_unit_turnover=0.0001,
        source_lineage={"input": "abstract-calibration:v1"},
    )
    assert first == second
    assert first["schema_version"] == CALIBRATION_SCHEMA_VERSION
    assert first["method"] == CALIBRATION_METHOD
    assert first["status"] == "research_diagnostics_complete"
    assert first["uses_final_holdout"] is False
    assert len({window["model_sha256"] for window in first["windows"]}) == 3

    changed = list(outcomes)
    final_split = _splits()[-1]
    for index in range(final_split.test_start, final_split.test_end):
        changed[index] = 100.0 + index
    changed_report = calibrate_walk_forward(
        scores,
        changed,
        splits=_splits(),
        positions=positions,
        cost_per_unit_turnover=0.0001,
        source_lineage={"input": "abstract-calibration:v1"},
    )
    original_window = first["windows"][-1]
    changed_window = changed_report["windows"][-1]
    assert changed_window["model"] == original_window["model"]
    assert changed_window["model_sha256"] == original_window["model_sha256"]
    assert changed_window["train_lineage"] == original_window["train_lineage"]
    assert (
        original_window["training"]["fit_completed_before_validation"] is True
    )
    for row in original_window["predictions"]:
        expected = (
            original_window["model"]["intercept"]
            + original_window["model"]["slope"] * row["score"]
        )
        assert row["expected_forward_return"] == pytest.approx(expected)


def test_uncertainty_errors_baselines_costs_and_diagnostics_are_complete() -> (
    None
):
    """The report exposes predictive uncertainty and research-only diagnostics."""
    _, outcomes, positions = _inputs()
    report = _report()
    window = report["windows"][0]
    metrics = window["metrics"]
    assert set(metrics["baselines"]) == {"training_mean", "zero", "raw_score"}
    assert metrics["calibrated"]["observations"] == 12
    assert metrics["calibrated"]["root_mean_squared_error"] >= 0.0
    assert metrics["calibration"]["expected_calibration_error"] >= 0.0
    assert metrics["calibration"]["maximum_calibration_error"] >= 0.0
    assert metrics["calibration"]["method"].endswith("v1")

    net = metrics["net_cost"]
    assert net["status"] == "computed_from_explicit_positions"
    assert net["net_total"] == pytest.approx(
        net["gross_total"] - net["cost_total"]
    )
    assert net["cost_total"] >= 0.0
    assert net["turnover_total"] >= 0.0
    split = _splits()[0]
    first_row = window["predictions"][0]
    expected_turnover = abs(
        positions[split.test_start] - positions[split.test_start - 1]
    )
    assert first_row["turnover"] == pytest.approx(expected_turnover)
    expected_net = (
        positions[split.test_start] * outcomes[split.test_start]
        - 0.0001 * expected_turnover
    )
    assert first_row["net_return"] == pytest.approx(expected_net)

    for row in window["predictions"]:
        assert row["mean_standard_error"] >= 0.0
        assert row["prediction_standard_error"] >= row["mean_standard_error"]
        assert row["prediction_lower"] <= row["expected_forward_return"]
        assert row["expected_forward_return"] <= row["prediction_upper"]
    coverage = window["diagnostics"]["coverage"]
    assert coverage["prediction_coverage"] == 1.0
    assert 0.0 <= coverage["prediction_interval_coverage"] <= 1.0
    assert set(window["diagnostics"]) == {
        "monotonicity",
        "drift",
        "decay",
        "coverage",
        "turnover",
    }
    aggregate = report["aggregate"]
    assert "stability" in aggregate["diagnostics"]
    assert "slope_population_std" in aggregate["diagnostics"]["stability"]
    assert aggregate["calibrated"]["observations"] == 37
    assert aggregate["net_cost"]["net_total"] == pytest.approx(
        math.fsum(
            row["net_return"]
            for item in report["windows"]
            for row in item["predictions"]
        )
    )


def test_costs_never_imply_that_scores_are_positions() -> None:
    """Missing exposure data produces an explicit unavailable net diagnostic."""
    scores, outcomes, _ = _inputs()
    report = calibrate_walk_forward(scores, outcomes, splits=_splits())
    net = report["windows"][0]["metrics"]["net_cost"]
    assert net["status"] == "not_computable"
    assert net["net_mean"] is None
    assert report["configuration"]["position_source"] == "not_supplied"
    with pytest.raises(ValueError, match="explicit positions"):
        calibrate_walk_forward(
            scores,
            outcomes,
            splits=_splits(),
            cost_per_unit_turnover=0.0001,
        )


def test_unresolved_training_label_is_rejected_as_lookahead() -> None:
    """A label available only after the validation boundary cannot be fitted."""
    scores, outcomes, positions = _inputs()
    label_ends = [index + 1 for index in range(len(scores))]
    split = _splits()[0]
    label_ends[split.train_end - 1] = split.test_start + 1
    with pytest.raises(ValueError, match="lookahead"):
        calibrate_walk_forward(
            scores,
            outcomes,
            splits=_splits(),
            positions=positions,
            label_end_indices=label_ends,
        )


def test_invalid_windows_and_degenerate_training_data_are_rejected() -> None:
    """Overlap, range errors, empty geometry, and constant fits fail closed."""
    scores, outcomes, _ = _inputs()
    overlap = [
        WalkForwardSplit(0, 0, 30, 31, 41),
        WalkForwardSplit(1, 0, 40, 40, 45),
    ]
    with pytest.raises(ValueError, match="disjoint"):
        calibrate_walk_forward(scores, outcomes, splits=overlap)
    with pytest.raises(ValueError, match="exceeds"):
        calibrate_walk_forward(
            scores,
            outcomes,
            splits=[WalkForwardSplit(0, 0, 30, 31, 81)],
        )
    with pytest.raises(ValueError, match="precede"):
        WalkForwardSplit(0, 0, 31, 30, 40)
    with pytest.raises(ValueError, match="variation"):
        calibrate_walk_forward([1.0] * len(scores), outcomes, splits=_splits())
    invalid = list(outcomes)
    invalid[35] = float("nan")
    with pytest.raises(ValueError, match="finite"):
        calibrate_walk_forward(scores, invalid, splits=_splits())


def test_single_validation_observation_has_explicit_decay_coverage() -> None:
    """A one-row test remains valid without inventing a two-half decay value."""
    scores, outcomes, _ = _inputs()
    split = WalkForwardSplit(0, 0, 30, 31, 32)
    report = calibrate_walk_forward(scores, outcomes, splits=[split])
    decay = report["windows"][0]["diagnostics"]["decay"]
    assert decay["status"] == "not_computable"
    assert decay["rmse_change"] is None
    assert (
        report["windows"][0]["diagnostics"]["coverage"]["prediction_coverage"]
        == 1.0
    )


def test_versioned_receipts_detect_tampering_and_support_rebinding() -> None:
    """Hash chains, trusted pins, and raw-data replay all reject edits."""
    scores, outcomes, positions = _inputs()
    report = _report()
    receipts = [window["lineage_receipt"] for window in report["windows"]]
    assert receipts[0]["previous_receipt_sha256"] == "0" * 64
    assert (
        receipts[1]["previous_receipt_sha256"] == receipts[0]["receipt_sha256"]
    )
    assert report["final_receipt_sha256"] == receipts[-1]["receipt_sha256"]
    verified = verify_walk_forward_calibration(
        report,
        expected_report_sha256=report["report_sha256"],
        scores=scores,
        forward_returns=outcomes,
        positions=positions,
    )
    assert verified["source_data_rebound"] is True

    tampered = copy.deepcopy(report)
    tampered["windows"][0]["model"]["slope"] += 1.0
    tampered["report_sha256"] = content_hash(
        {
            key: value
            for key, value in tampered.items()
            if key != "report_sha256"
        }
    )
    with pytest.raises(CalibrationIntegrityError, match="model digest"):
        verify_walk_forward_calibration(tampered)

    changed = list(outcomes)
    changed[35] += 0.5
    with pytest.raises(CalibrationIntegrityError, match="recomputation"):
        verify_walk_forward_calibration(
            report,
            scores=scores,
            forward_returns=changed,
            positions=positions,
        )
    with pytest.raises(CalibrationIntegrityError, match="trusted"):
        verify_walk_forward_calibration(report, expected_report_sha256="0" * 64)
