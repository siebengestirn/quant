"""Adapter from chronological expanding splits to registered period geometry.

The real split utility lives in ``quantlab.walk_forward``. This module converts
its output into declarations accepted by ``validate_period_geometry`` and
refuses any split that overlaps the holdout or omits the declared embargo.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nirnay.research.experiments.schema import (
    ExperimentError,
    build_search_space,
    content_hash,
    validate_period_geometry,
)
from nirnay.research.walk_forward import (
    WalkForwardSplit,
    calibrate_walk_forward,
    expanding_splits,
    verify_walk_forward_calibration,
)


@dataclass(frozen=True, slots=True)
class WalkForwardDeclaration:
    """One validated expanding split with its declared holdout boundary."""

    split_id: int
    train_period: dict[str, int]
    validation_period: dict[str, int]
    holdout_period: dict[str, int]
    embargo_observations: int

    def as_dict(self) -> dict[str, Any]:
        """Return a canonical JSON-safe view of this declaration."""
        return {
            "split_id": self.split_id,
            "train_period": dict(self.train_period),
            "validation_period": dict(self.validation_period),
            "holdout_period": dict(self.holdout_period),
            "embargo_observations": self.embargo_observations,
        }


def validate_split_geometry(
    split: WalkForwardSplit, holdout_period: dict[str, int], embargo: int
) -> None:
    """Refuse a split whose test window touches the holdout or lacks embargo."""
    if not isinstance(holdout_period, dict) or set(holdout_period) != {
        "start_index",
        "end_index",
    }:
        raise ExperimentError(
            "holdout_period must declare start_index and end_index"
        )
    holdout_start = holdout_period["start_index"]
    if split.test_start < split.train_end + embargo:
        raise ExperimentError(
            "test window omits the declared train/test embargo"
        )
    if split.test_end > holdout_start - embargo:
        raise ExperimentError(
            "test window overlaps or is not embargoed from holdout"
        )
    record = {
        "validation_period": {
            "start_index": split.test_start,
            "end_index": split.test_end,
        },
        "holdout_period": dict(holdout_period),
        "search_space": {
            "embargo_observations": embargo,
            "train_period": {
                "start_index": split.train_start,
                "end_index": split.train_end,
            },
        },
    }
    validate_period_geometry(record)


def build_walk_forward_declarations(
    observations: int,
    *,
    n_splits: int,
    min_train_fraction: float = 0.5,
    test_fraction: float = 0.1,
    embargo: int = 1,
    holdout_fraction: float = 0.2,
) -> dict[str, Any]:
    """Convert expanding splits into validated, holdout-safe declarations."""
    if type(observations) is not int or observations < 10:
        raise ExperimentError("observations must be an integer >= 10")
    if not 0.0 < holdout_fraction < 1.0:
        raise ExperimentError("holdout_fraction must be between zero and one")
    if type(embargo) is not int or embargo < 0:
        raise ExperimentError("embargo must be a non-negative integer")
    holdout_start = int(observations * (1.0 - holdout_fraction))
    development = holdout_start - embargo
    if development < 10:
        raise ExperimentError(
            "holdout geometry leaves no usable development sample"
        )
    holdout_period = {"start_index": holdout_start, "end_index": observations}
    splits = expanding_splits(
        development,
        n_splits=n_splits,
        min_train_fraction=min_train_fraction,
        test_fraction=test_fraction,
        embargo=embargo,
    )
    declarations: list[WalkForwardDeclaration] = []
    for split in splits:
        validate_split_geometry(split, holdout_period, embargo)
        declarations.append(
            WalkForwardDeclaration(
                split_id=split.split_id,
                train_period={
                    "start_index": split.train_start,
                    "end_index": split.train_end,
                },
                validation_period={
                    "start_index": split.test_start,
                    "end_index": split.test_end,
                },
                holdout_period=dict(holdout_period),
                embargo_observations=embargo,
            )
        )
    split_ids_digest = content_hash(
        [
            {
                "split_id": item.split_id,
                "train_period": item.train_period,
                "validation_period": item.validation_period,
            }
            for item in declarations
        ]
    )
    return {
        "schema_version": 1,
        "method": "expanding_walk_forward",
        "holdout_period": holdout_period,
        "embargo_observations": embargo,
        "declarations": [item.as_dict() for item in declarations],
        "split_ids_sha256": split_ids_digest,
        "uses_final_holdout": False,
        "warning": "Research geometry only; no out-of-sample performance or alpha claim.",
    }


def search_space_for_declaration(
    declaration: WalkForwardDeclaration,
    family: str,
    configs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a registered search space that carries one split's geometry."""
    return build_search_space(
        family,
        configs,
        train_period=dict(declaration.train_period),
        validation_period=dict(declaration.validation_period),
        holdout_period=dict(declaration.holdout_period),
        embargo_observations=declaration.embargo_observations,
        split_ids_sha256=content_hash([declaration.as_dict()]),
    )


def _validated_declaration_bundle(
    bundle: Mapping[str, Any],
) -> tuple[list[WalkForwardSplit], dict[str, int], int, dict[str, Any]]:
    """Authenticate declaration geometry before using any research outcome."""
    expected = {
        "schema_version",
        "method",
        "holdout_period",
        "embargo_observations",
        "declarations",
        "split_ids_sha256",
        "uses_final_holdout",
        "warning",
    }
    if not isinstance(bundle, Mapping) or set(bundle) != expected:
        raise ExperimentError(
            "walk-forward declaration bundle has missing or unknown fields"
        )
    if bundle["schema_version"] != 1 or bundle["method"] != (
        "expanding_walk_forward"
    ):
        raise ExperimentError("unsupported walk-forward declaration bundle")
    if bundle["uses_final_holdout"] is not False:
        raise ExperimentError(
            "calibration declarations must reserve the holdout"
        )
    declarations = bundle["declarations"]
    if not isinstance(declarations, list) or not declarations:
        raise ExperimentError("walk-forward declarations must not be empty")
    fields = {
        "split_id",
        "train_period",
        "validation_period",
        "holdout_period",
        "embargo_observations",
    }
    if any(
        not isinstance(item, dict) or set(item) != fields
        for item in declarations
    ):
        raise ExperimentError("walk-forward declaration has invalid fields")
    holdout = copy.deepcopy(bundle["holdout_period"])
    embargo = bundle["embargo_observations"]
    if type(embargo) is not int or embargo < 0:
        raise ExperimentError(
            "declaration embargo must be a non-negative integer"
        )
    split_ids_digest = content_hash(
        [
            {
                "split_id": item["split_id"],
                "train_period": item["train_period"],
                "validation_period": item["validation_period"],
            }
            for item in declarations
        ]
    )
    if split_ids_digest != bundle["split_ids_sha256"]:
        raise ExperimentError("walk-forward declaration split digest mismatch")
    splits: list[WalkForwardSplit] = []
    for item in declarations:
        if item["holdout_period"] != holdout:
            raise ExperimentError(
                "declaration holdout geometry is inconsistent"
            )
        if item["embargo_observations"] != embargo:
            raise ExperimentError(
                "declaration embargo geometry is inconsistent"
            )
        train = item["train_period"]
        validation = item["validation_period"]
        if not isinstance(train, dict) or set(train) != {
            "start_index",
            "end_index",
        }:
            raise ExperimentError("declaration train period is invalid")
        if not isinstance(validation, dict) or set(validation) != {
            "start_index",
            "end_index",
        }:
            raise ExperimentError("declaration validation period is invalid")
        try:
            split = WalkForwardSplit(
                split_id=item["split_id"],
                train_start=train["start_index"],
                train_end=train["end_index"],
                test_start=validation["start_index"],
                test_end=validation["end_index"],
            )
        except (TypeError, ValueError) as exc:
            raise ExperimentError(
                "declaration split geometry is invalid"
            ) from exc
        validate_split_geometry(split, holdout, embargo)
        splits.append(split)
    canonical = copy.deepcopy(dict(bundle))
    return splits, holdout, embargo, canonical


def calibrate_walk_forward_declarations(
    scores: Sequence[float],
    forward_returns: Sequence[float],
    *,
    declarations: Mapping[str, Any],
    positions: Sequence[float] | None = None,
    cost_per_unit_turnover: float = 0.0,
    confidence_level: float = 0.95,
    calibration_bins: int = 5,
    forward_return_horizon: int = 1,
    label_end_indices: Sequence[int] | None = None,
    source_lineage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Calibrate only development rows bound to authenticated declarations.

    Input sequences must cover the declared full observation range, but values
    at and after the holdout start are sliced away before numeric validation,
    hashing, fitting, or diagnostics. Changing holdout outcomes therefore cannot
    change this development-only report.
    """
    splits, holdout, embargo, bundle = _validated_declaration_bundle(
        declarations
    )
    try:
        score_values = tuple(scores)
        return_values = tuple(forward_returns)
    except TypeError as exc:
        raise ExperimentError("calibration inputs must be sequences") from exc
    observations = holdout["end_index"]
    if len(score_values) != observations or len(return_values) != observations:
        raise ExperimentError(
            "calibration inputs must match declared holdout end_index"
        )
    development = holdout["start_index"]
    position_values = tuple(positions) if positions is not None else None
    if position_values is not None and len(position_values) != observations:
        raise ExperimentError("positions must match declared observations")
    label_values = (
        tuple(label_end_indices) if label_end_indices is not None else None
    )
    if label_values is not None and len(label_values) != observations:
        raise ExperimentError(
            "label_end_indices must match declared observations"
        )
    external = copy.deepcopy(dict(source_lineage or {}))
    if "walk_forward_geometry" in external:
        raise ExperimentError("source_lineage reserves walk_forward_geometry")
    external["walk_forward_geometry"] = bundle
    external["walk_forward_geometry_sha256"] = content_hash(bundle)
    try:
        return calibrate_walk_forward(
            score_values[:development],
            return_values[:development],
            splits=splits,
            positions=(
                position_values[:development]
                if position_values is not None
                else None
            ),
            cost_per_unit_turnover=cost_per_unit_turnover,
            confidence_level=confidence_level,
            calibration_bins=calibration_bins,
            forward_return_horizon=forward_return_horizon,
            label_end_indices=(
                label_values[:development] if label_values is not None else None
            ),
            embargo=embargo,
            holdout_period=holdout,
            source_lineage=external,
        )
    except ValueError as exc:
        raise ExperimentError(str(exc)) from exc


def verify_declared_walk_forward_calibration(
    report: Mapping[str, Any],
    scores: Sequence[float],
    forward_returns: Sequence[float],
    *,
    declarations: Mapping[str, Any],
    positions: Sequence[float] | None = None,
    label_end_indices: Sequence[int] | None = None,
    source_lineage: Mapping[str, Any] | None = None,
    expected_report_sha256: str | None = None,
) -> dict[str, Any]:
    """Recompute a declared development report and reject any tampering."""
    verify_walk_forward_calibration(
        report, expected_report_sha256=expected_report_sha256
    )
    configuration = report["configuration"]
    rebuilt = calibrate_walk_forward_declarations(
        scores,
        forward_returns,
        declarations=declarations,
        positions=positions,
        cost_per_unit_turnover=configuration["cost_per_unit_turnover"],
        confidence_level=configuration["confidence_level"],
        calibration_bins=configuration["calibration_bins"],
        forward_return_horizon=configuration["forward_return_horizon"],
        label_end_indices=label_end_indices,
        source_lineage=source_lineage,
    )
    if rebuilt["report_sha256"] != report["report_sha256"]:
        raise ExperimentError("declared calibration recomputation mismatch")
    return {
        "status": "verified_internal_integrity",
        "report_sha256": report["report_sha256"],
        "source_data_rebound": True,
    }
