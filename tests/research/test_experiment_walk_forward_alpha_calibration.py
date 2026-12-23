"""Declared-geometry tests for development-only walk-forward calibration."""

from __future__ import annotations

import copy

import pytest

from nirnay.research.experiments import ExperimentError
from nirnay.research.experiments.walk_forward import (
    build_walk_forward_declarations,
    calibrate_walk_forward_declarations,
    verify_declared_walk_forward_calibration,
)
from nirnay.research.walk_forward import CalibrationIntegrityError


def _inputs(
    count: int = 100,
) -> tuple[list[float], list[float], list[float]]:
    """Return abstract numeric inputs with a reserved trailing segment."""
    scores = [((index * 11) % 29 - 14) / 20 for index in range(count)]
    outcomes = [
        0.01 * score + ((index * 3) % 7 - 3) / 2000
        for index, score in enumerate(scores)
    ]
    positions = [max(-1.0, min(1.0, score)) for score in scores]
    return scores, outcomes, positions


def _declarations() -> dict:
    """Build authenticated expanding declarations with a reserved holdout."""
    return build_walk_forward_declarations(
        100,
        n_splits=3,
        min_train_fraction=0.4,
        test_fraction=0.1,
        embargo=1,
        holdout_fraction=0.2,
    )


def test_declared_calibration_never_reads_holdout_values() -> None:
    """Holdout edits, including non-finite values, cannot change the report."""
    scores, outcomes, positions = _inputs()
    declarations = _declarations()
    first = calibrate_walk_forward_declarations(
        scores,
        outcomes,
        declarations=declarations,
        positions=positions,
        cost_per_unit_turnover=0.0002,
        source_lineage={"dataset": "abstract:v2"},
    )
    changed_scores = list(scores)
    changed_outcomes = list(outcomes)
    for index in range(declarations["holdout_period"]["start_index"], 100):
        changed_scores[index] = float("nan")
        changed_outcomes[index] = float("inf")
    second = calibrate_walk_forward_declarations(
        changed_scores,
        changed_outcomes,
        declarations=declarations,
        positions=positions,
        cost_per_unit_turnover=0.0002,
        source_lineage={"dataset": "abstract:v2"},
    )
    assert first == second
    assert first["observations"] == 80
    assert first["uses_final_holdout"] is False
    assert first["holdout_period"] == declarations["holdout_period"]
    geometry = first["input_lineage"]["source"]["walk_forward_geometry"]
    assert geometry == declarations
    verified = verify_declared_walk_forward_calibration(
        first,
        scores,
        outcomes,
        declarations=declarations,
        positions=positions,
        source_lineage={"dataset": "abstract:v2"},
        expected_report_sha256=first["report_sha256"],
    )
    assert verified["source_data_rebound"] is True


def test_declaration_tampering_is_rejected_before_calibration() -> None:
    """A changed validation boundary fails its independently stored digest."""
    scores, outcomes, _ = _inputs()
    declarations = copy.deepcopy(_declarations())
    declarations["declarations"][0]["validation_period"]["end_index"] += 1
    with pytest.raises(ExperimentError, match="split digest mismatch"):
        calibrate_walk_forward_declarations(
            scores, outcomes, declarations=declarations
        )


def test_declared_report_tampering_and_input_rebinding_fail_closed() -> None:
    """Declared replay rejects edited reports and changed development outcomes."""
    scores, outcomes, positions = _inputs()
    declarations = _declarations()
    report = calibrate_walk_forward_declarations(
        scores,
        outcomes,
        declarations=declarations,
        positions=positions,
        cost_per_unit_turnover=0.0002,
    )
    tampered = copy.deepcopy(report)
    tampered["windows"][0]["predictions"][0]["expected_forward_return"] += 1.0
    with pytest.raises(CalibrationIntegrityError, match="report digest"):
        verify_declared_walk_forward_calibration(
            tampered,
            scores,
            outcomes,
            declarations=declarations,
            positions=positions,
        )

    changed = list(outcomes)
    changed[35] += 1.0
    with pytest.raises(ExperimentError, match="recomputation"):
        verify_declared_walk_forward_calibration(
            report,
            scores,
            changed,
            declarations=declarations,
            positions=positions,
        )
