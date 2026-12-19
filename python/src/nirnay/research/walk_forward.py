"""Training-only walk-forward score calibration with tamper-evident receipts.

Each expanding window fits an affine ordinary-least-squares map from a score to
its forward return. The fitted parameters and training-derived calibration bins
are frozen before any validation outcome is summarized. Reports are research
diagnostics, not strategy acceptance, production approval, or evidence of future
profitability.
"""

from __future__ import annotations

import bisect
import copy
import hmac
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

from nirnay.research._canonical import content_hash

CALIBRATION_SCHEMA_VERSION = 1
CALIBRATION_ID = "walk-forward-alpha-calibration:v1"
CALIBRATION_METHOD = "training_only_affine_ols_v1"
_ZERO_DIGEST = "0" * 64
_WARNING = (
    "Research calibration diagnostics only; no strategy acceptance, alpha "
    "certification, profitability, or production-readiness claim."
)
_TURNOVER_CONVENTION = "previous_observation_absolute_change_v1"
_TOP_FIELDS = frozenset(
    {
        "schema_version",
        "calibration_id",
        "method",
        "status",
        "warning",
        "uses_final_holdout",
        "observations",
        "holdout_period",
        "configuration",
        "input_lineage",
        "windows",
        "aggregate",
        "final_receipt_sha256",
        "report_sha256",
    }
)
_WINDOW_FIELDS = frozenset(
    {
        "split",
        "model",
        "model_sha256",
        "training",
        "predictions",
        "metrics",
        "diagnostics",
        "train_lineage",
        "test_lineage",
        "lineage_receipt",
    }
)
_RECEIPT_FIELDS = frozenset(
    {
        "schema_version",
        "calibration_id",
        "split_id",
        "model_sha256",
        "fit_sha256",
        "evaluation_sha256",
        "previous_receipt_sha256",
        "receipt_sha256",
    }
)


class CalibrationIntegrityError(ValueError):
    """Raised when a calibration report or its lineage fails verification."""


@dataclass(frozen=True)
class WalkForwardSplit:
    """Half-open training and future validation indices for one window."""

    split_id: int
    train_start: int
    train_end: int
    test_start: int
    test_end: int

    def __post_init__(self) -> None:
        """Reject malformed, empty, reversed, or overlapping window geometry."""
        values = (
            self.split_id,
            self.train_start,
            self.train_end,
            self.test_start,
            self.test_end,
        )
        if any(type(value) is not int for value in values):
            raise ValueError("split indices and split_id must be integers")
        if self.split_id < 0 or self.train_start < 0:
            raise ValueError("split_id and train_start must not be negative")
        if not self.train_start < self.train_end <= self.test_start:
            raise ValueError("training must be non-empty and precede testing")
        if self.test_start >= self.test_end:
            raise ValueError("test window must be non-empty")

    def as_dict(self) -> dict[str, int]:
        """Return the canonical JSON-safe window declaration."""
        return {
            "split_id": self.split_id,
            "train_start": self.train_start,
            "train_end": self.train_end,
            "test_start": self.test_start,
            "test_end": self.test_end,
        }


@dataclass(frozen=True, slots=True)
class AlphaCalibrationParameters:
    """Immutable affine fit and its uncertainty sufficient statistics."""

    intercept: float
    slope: float
    residual_standard_error: float
    score_mean: float
    score_centered_sum_squares: float
    forward_return_mean: float
    training_observations: int
    confidence_level: float
    schema_version: int = CALIBRATION_SCHEMA_VERSION
    method: str = CALIBRATION_METHOD

    def __post_init__(self) -> None:
        """Validate a decoded or newly fitted immutable parameter block."""
        if self.schema_version != CALIBRATION_SCHEMA_VERSION:
            raise ValueError("unsupported alpha calibration schema version")
        if self.method != CALIBRATION_METHOD:
            raise ValueError("unsupported alpha calibration method")
        numeric = (
            self.intercept,
            self.slope,
            self.residual_standard_error,
            self.score_mean,
            self.score_centered_sum_squares,
            self.forward_return_mean,
            self.confidence_level,
        )
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            for value in numeric
        ):
            raise ValueError("calibration parameters must be finite numbers")
        if self.residual_standard_error < 0.0:
            raise ValueError("residual standard error must not be negative")
        if self.score_centered_sum_squares <= 0.0:
            raise ValueError("training score variation must be positive")
        if type(self.training_observations) is not int:
            raise ValueError("training_observations must be an integer")
        if self.training_observations < 3:
            raise ValueError(
                "affine calibration needs at least three observations"
            )
        if not 0.0 < self.confidence_level < 1.0:
            raise ValueError("confidence_level must be between zero and one")

    def as_dict(self) -> dict[str, Any]:
        """Return every parameter needed to replay validation predictions."""
        return {
            "schema_version": self.schema_version,
            "method": self.method,
            "intercept": self.intercept,
            "slope": self.slope,
            "residual_standard_error": self.residual_standard_error,
            "score_mean": self.score_mean,
            "score_centered_sum_squares": self.score_centered_sum_squares,
            "forward_return_mean": self.forward_return_mean,
            "training_observations": self.training_observations,
            "confidence_level": self.confidence_level,
            "parameter_covariance": self.parameter_covariance(),
        }

    def parameter_covariance(self) -> dict[str, float]:
        """Return the classical training-only OLS coefficient covariance."""
        residual_variance = self.residual_standard_error**2
        count = self.training_observations
        centered = self.score_centered_sum_squares
        slope_variance = residual_variance / centered
        intercept_variance = residual_variance * (
            1.0 / count + self.score_mean**2 / centered
        )
        covariance = -residual_variance * self.score_mean / centered
        return {
            "intercept_variance": intercept_variance,
            "slope_variance": slope_variance,
            "intercept_slope_covariance": covariance,
        }

    def predict(self, score: float) -> float:
        """Apply frozen parameters without updating from validation data."""
        value = _finite_number(score, "score")
        prediction = self.intercept + self.slope * value
        if not math.isfinite(prediction):
            raise ValueError("calibration produced a non-finite prediction")
        return prediction

    def prediction_uncertainty(self, score: float) -> dict[str, float]:
        """Return normal-approximation mean and new-observation intervals."""
        value = _finite_number(score, "score")
        prediction = self.predict(value)
        count = self.training_observations
        centered = self.score_centered_sum_squares
        leverage = 1.0 / count + (value - self.score_mean) ** 2 / centered
        residual_variance = self.residual_standard_error**2
        mean_standard_error = math.sqrt(residual_variance * leverage)
        prediction_standard_error = math.sqrt(
            residual_variance * (1.0 + leverage)
        )
        critical = NormalDist().inv_cdf(0.5 + self.confidence_level / 2.0)
        return {
            "expected_forward_return": prediction,
            "mean_standard_error": mean_standard_error,
            "prediction_standard_error": prediction_standard_error,
            "mean_lower": prediction - critical * mean_standard_error,
            "mean_upper": prediction + critical * mean_standard_error,
            "prediction_lower": (
                prediction - critical * prediction_standard_error
            ),
            "prediction_upper": (
                prediction + critical * prediction_standard_error
            ),
        }


def _finite_number(value: object, field: str) -> float:
    """Return a finite float while rejecting booleans and non-numeric values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def _nonnegative_number(value: object, field: str) -> float:
    """Validate a finite non-negative configuration scalar."""
    number = _finite_number(value, field)
    if number < 0.0:
        raise ValueError(f"{field} must not be negative")
    return number


def _confidence_level(value: object) -> float:
    """Validate the interval probability used by every frozen window fit."""
    number = _finite_number(value, "confidence_level")
    if not 0.0 < number < 1.0:
        raise ValueError("confidence_level must be between zero and one")
    return number


def _series(values: Sequence[float], field: str) -> tuple[float, ...]:
    """Materialize a numeric series once so all window slices are identical."""
    if isinstance(values, (str, bytes, bytearray, Mapping)):
        raise ValueError(f"{field} must be a numeric sequence")
    try:
        raw = tuple(values)
    except TypeError as exc:
        raise ValueError(f"{field} must be a numeric sequence") from exc
    if not raw:
        raise ValueError(f"{field} must not be empty")
    return tuple(
        _finite_number(value, f"{field}[{index}]")
        for index, value in enumerate(raw)
    )


def _mean(values: Sequence[float]) -> float:
    """Compute a deterministic mean with compensated summation."""
    return math.fsum(values) / len(values)


def _population_std(values: Sequence[float]) -> float:
    """Compute population dispersion for a stability diagnostic."""
    center = _mean(values)
    return math.sqrt(
        math.fsum((value - center) ** 2 for value in values) / len(values)
    )


def _rmse_from_errors(errors: Sequence[float]) -> float:
    """Compute root mean squared error without omitting any observation."""
    return math.sqrt(math.fsum(error**2 for error in errors) / len(errors))


def _ranks(values: Sequence[float]) -> list[float]:
    """Return deterministic average ranks with exact tie handling."""
    order = sorted(range(len(values)), key=lambda index: (values[index], index))
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start + 1
        while end < len(order) and values[order[end]] == values[order[start]]:
            end += 1
        rank = (start + end - 1) / 2.0 + 1.0
        for position in range(start, end):
            ranks[order[position]] = rank
        start = end
    return ranks


def _pearson(left: Sequence[float], right: Sequence[float]) -> float | None:
    """Return a correlation, or ``None`` when either input is constant."""
    left_center = _mean(left)
    right_center = _mean(right)
    left_ss = math.fsum((value - left_center) ** 2 for value in left)
    right_ss = math.fsum((value - right_center) ** 2 for value in right)
    if left_ss <= 0.0 or right_ss <= 0.0:
        return None
    cross = math.fsum(
        (a - left_center) * (b - right_center)
        for a, b in zip(left, right, strict=True)
    )
    return max(-1.0, min(1.0, cross / math.sqrt(left_ss * right_ss)))


def _spearman(left: Sequence[float], right: Sequence[float]) -> float | None:
    """Return rank correlation without treating a constant series as zero."""
    if len(left) < 2:
        return None
    return _pearson(_ranks(left), _ranks(right))


def _json_copy(value: Mapping[str, Any] | None, field: str) -> dict[str, Any]:
    """Copy and canonically validate external lineage without adding timestamps."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{field} must be an object")
    result = copy.deepcopy(dict(value))
    try:
        content_hash(result)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{field} must contain only finite JSON values"
        ) from exc
    return result


def _split_from_dict(value: object) -> WalkForwardSplit:
    """Decode a closed split object and reject unknown or missing fields."""
    expected = {
        "split_id",
        "train_start",
        "train_end",
        "test_start",
        "test_end",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("split has missing or unknown fields")
    return WalkForwardSplit(**value)


def _validated_splits(
    splits: Sequence[WalkForwardSplit],
    observations: int,
    embargo: int,
) -> tuple[WalkForwardSplit, ...]:
    """Require disjoint validation windows and strictly expanding training fits."""
    if isinstance(splits, (str, bytes, bytearray)):
        raise ValueError("splits must be a non-empty sequence")
    result = tuple(splits)
    if not result:
        raise ValueError("at least one walk-forward split is required")
    previous: WalkForwardSplit | None = None
    seen_ids: set[int] = set()
    for split in result:
        if not isinstance(split, WalkForwardSplit):
            raise ValueError("every split must be a WalkForwardSplit")
        if split.split_id in seen_ids:
            raise ValueError("split_id values must be unique")
        seen_ids.add(split.split_id)
        if split.train_start != 0:
            raise ValueError(
                "walk-forward calibration requires expanding origin zero"
            )
        if split.train_end - split.train_start < 3:
            raise ValueError(
                "each training window needs at least three observations"
            )
        if split.test_end > observations:
            raise ValueError("test window exceeds the available observations")
        if split.test_start < split.train_end + embargo:
            raise ValueError("test window omits the declared embargo")
        if previous is not None:
            if split.split_id <= previous.split_id:
                raise ValueError("split_id values must be strictly increasing")
            if split.train_end <= previous.train_end:
                raise ValueError("training windows must strictly expand")
            if split.test_start < previous.test_end:
                raise ValueError(
                    "validation windows must be chronological and disjoint"
                )
        previous = split
    return result


def _validated_holdout(
    holdout_period: Mapping[str, int] | None,
    observations: int,
    embargo: int,
    splits: Sequence[WalkForwardSplit],
) -> dict[str, int] | None:
    """Bind a reserved holdout and prove that no validation window touches it."""
    if holdout_period is None:
        return None
    if not isinstance(holdout_period, Mapping) or set(holdout_period) != {
        "start_index",
        "end_index",
    }:
        raise ValueError(
            "holdout_period must declare start_index and end_index"
        )
    start = holdout_period["start_index"]
    end = holdout_period["end_index"]
    if type(start) is not int or type(end) is not int:
        raise ValueError("holdout indices must be integers")
    if not 0 < start <= observations or end <= start:
        raise ValueError(
            "holdout geometry is empty or outside development data"
        )
    boundary = start - embargo
    if any(split.test_end > boundary for split in splits):
        raise ValueError(
            "test window overlaps or is not embargoed from holdout"
        )
    return {"start_index": start, "end_index": end}


def _label_ends(
    observations: int,
    forward_return_horizon: int,
    label_end_indices: Sequence[int] | None,
) -> tuple[int, ...]:
    """Declare when each forward-return label becomes available for fitting."""
    if type(forward_return_horizon) is not int or forward_return_horizon < 1:
        raise ValueError("forward_return_horizon must be a positive integer")
    if label_end_indices is None:
        return tuple(
            index + forward_return_horizon for index in range(observations)
        )
    if isinstance(label_end_indices, (str, bytes, bytearray, Mapping)):
        raise ValueError("label_end_indices must be an integer sequence")
    try:
        values = tuple(label_end_indices)
    except TypeError as exc:
        raise ValueError(
            "label_end_indices must be an integer sequence"
        ) from exc
    if len(values) != observations:
        raise ValueError("label_end_indices must match the input observations")
    for index, value in enumerate(values):
        if type(value) is not int or not index < value <= observations:
            raise ValueError(
                "each label end must be after its score and within the data"
            )
    return values


def expanding_splits(
    observations: int,
    *,
    n_splits: int,
    min_train_fraction: float = 0.5,
    test_fraction: float = 0.1,
    embargo: int = 0,
) -> list[WalkForwardSplit]:
    """Build expanding train windows followed by disjoint future test windows.

    Indices are half-open `[start, end)`. `embargo` observations are omitted
    between train and test to reduce leakage from overlapping labels/holding
    periods. This utility does not choose features or tune on the final holdout.
    """
    if type(observations) is not int or observations <= 0:
        raise ValueError("observations must be a positive integer")
    if type(n_splits) is not int or n_splits <= 0:
        raise ValueError("n_splits must be a positive integer")
    train_fraction = _finite_number(min_train_fraction, "min_train_fraction")
    validation_fraction = _finite_number(test_fraction, "test_fraction")
    if not 0.0 < train_fraction < 1.0:
        raise ValueError("min_train_fraction must be between zero and one")
    if not 0.0 < validation_fraction < 1.0:
        raise ValueError("test_fraction must be between zero and one")
    if type(embargo) is not int or embargo < 0:
        raise ValueError("embargo must be a non-negative integer")

    first_train_end = int(observations * train_fraction)
    test_size = int(observations * validation_fraction)
    if first_train_end < 1:
        raise ValueError("min_train_fraction yields an empty train window")
    if test_size < 1:
        raise ValueError("test_fraction yields an empty test window")
    splits: list[WalkForwardSplit] = []
    train_end = first_train_end
    for split_id in range(n_splits):
        test_start = train_end + embargo
        test_end = test_start + test_size
        if test_end > observations:
            raise ValueError(
                "requested splits do not fit in the observation range"
            )
        splits.append(
            WalkForwardSplit(
                split_id=split_id,
                train_start=0,
                train_end=train_end,
                test_start=test_start,
                test_end=test_end,
            )
        )
        train_end = test_end
    return splits


def fit_alpha_calibration(
    scores: Sequence[float],
    forward_returns: Sequence[float],
    *,
    confidence_level: float = 0.95,
) -> AlphaCalibrationParameters:
    """Fit only the supplied training slice and return immutable parameters."""
    score_values = _series(scores, "scores")
    return_values = _series(forward_returns, "forward_returns")
    if len(score_values) != len(return_values):
        raise ValueError("scores and forward_returns must have equal lengths")
    if len(score_values) < 3:
        raise ValueError("affine calibration needs at least three observations")
    level = _confidence_level(confidence_level)
    score_mean = _mean(score_values)
    return_mean = _mean(return_values)
    centered_ss = math.fsum((value - score_mean) ** 2 for value in score_values)
    if not math.isfinite(centered_ss) or centered_ss <= 0.0:
        raise ValueError("training scores must have positive finite variation")
    cross = math.fsum(
        (score - score_mean) * (value - return_mean)
        for score, value in zip(score_values, return_values, strict=True)
    )
    slope = cross / centered_ss
    intercept = return_mean - slope * score_mean
    residuals = [
        value - intercept - slope * score
        for score, value in zip(score_values, return_values, strict=True)
    ]
    residual_variance = math.fsum(value**2 for value in residuals) / (
        len(score_values) - 2
    )
    residual_standard_error = math.sqrt(max(0.0, residual_variance))
    return AlphaCalibrationParameters(
        intercept=intercept,
        slope=slope,
        residual_standard_error=residual_standard_error,
        score_mean=score_mean,
        score_centered_sum_squares=centered_ss,
        forward_return_mean=return_mean,
        training_observations=len(score_values),
        confidence_level=level,
    )


def _error_metrics(
    predictions: Sequence[float], actual: Sequence[float]
) -> dict[str, Any]:
    """Summarize signed forecast errors and outcome-variance-relative error."""
    errors = [
        prediction - value
        for prediction, value in zip(predictions, actual, strict=True)
    ]
    actual_mean = _mean(actual)
    total_ss = math.fsum((value - actual_mean) ** 2 for value in actual)
    residual_ss = math.fsum(error**2 for error in errors)
    return {
        "observations": len(actual),
        "mean_error": _mean(errors),
        "mean_absolute_error": math.fsum(abs(value) for value in errors)
        / len(errors),
        "root_mean_squared_error": _rmse_from_errors(errors),
        "r_squared": 1.0 - residual_ss / total_ss if total_ss > 0.0 else None,
    }


def _baseline_metrics(
    scores: Sequence[float], actual: Sequence[float], training_mean: float
) -> dict[str, dict[str, Any]]:
    """Compare against frozen training-mean, zero, and raw-score baselines."""
    count = len(actual)
    return {
        "training_mean": _error_metrics([training_mean] * count, actual),
        "zero": _error_metrics([0.0] * count, actual),
        "raw_score": _error_metrics(list(scores), actual),
    }


def _skill_scores(
    calibrated: Mapping[str, Any], baselines: Mapping[str, Mapping[str, Any]]
) -> dict[str, float | None]:
    """Report RMSE skill relative to each baseline without a pass/fail verdict."""
    result: dict[str, float | None] = {}
    calibrated_rmse = float(calibrated["root_mean_squared_error"])
    for name, metrics in baselines.items():
        baseline_rmse = float(metrics["root_mean_squared_error"])
        result[name] = (
            1.0 - calibrated_rmse / baseline_rmse
            if baseline_rmse > 0.0
            else None
        )
    return result


def _quantile_edges(values: Sequence[float], bins: int) -> list[float]:
    """Derive interpolation-fixed quantile edges from training predictions only."""
    ordered = sorted(values)
    edges: list[float] = []
    for index in range(1, bins):
        position = (len(ordered) - 1) * index / bins
        lower = math.floor(position)
        upper = math.ceil(position)
        fraction = position - lower
        edge = ordered[lower] + fraction * (ordered[upper] - ordered[lower])
        edges.append(edge)
    return edges


def _calibration_bins(
    training_predictions: Sequence[float],
    test_predictions: Sequence[float],
    actual: Sequence[float],
    bins: int,
) -> dict[str, Any]:
    """Measure calibration in frozen training-derived prediction bins."""
    edges = _quantile_edges(training_predictions, bins)
    grouped: list[list[int]] = [[] for _ in range(bins)]
    for index, prediction in enumerate(test_predictions):
        bin_index = min(bins - 1, bisect.bisect_right(edges, prediction))
        grouped[bin_index].append(index)
    rows: list[dict[str, Any]] = []
    for bin_index, indices in enumerate(grouped):
        predicted = [test_predictions[index] for index in indices]
        realized = [actual[index] for index in indices]
        predicted_mean = _mean(predicted) if predicted else None
        realized_mean = _mean(realized) if realized else None
        rows.append(
            {
                "bin": bin_index,
                "lower_edge": (
                    None if bin_index == 0 else edges[bin_index - 1]
                ),
                "upper_edge": (
                    None if bin_index == bins - 1 else edges[bin_index]
                ),
                "observations": len(indices),
                "predicted_mean": predicted_mean,
                "realized_mean": realized_mean,
                "calibration_error": (
                    predicted_mean - realized_mean
                    if predicted_mean is not None and realized_mean is not None
                    else None
                ),
            }
        )
    occupied = [row for row in rows if row["observations"]]
    expected = math.fsum(
        row["observations"] * abs(row["calibration_error"]) for row in occupied
    ) / len(actual)
    maximum = max(abs(row["calibration_error"]) for row in occupied)
    realized_means = [row["realized_mean"] for row in occupied]
    return {
        "method": "frozen_training_prediction_quantile_bins_v1",
        "training_edges": edges,
        "bins": rows,
        "expected_calibration_error": expected,
        "maximum_calibration_error": maximum,
        "bin_realized_mean_nondecreasing": (
            all(
                right >= left
                for left, right in zip(
                    realized_means, realized_means[1:], strict=False
                )
            )
            if len(realized_means) >= 2
            else None
        ),
    }


def _net_cost_values(
    split: WalkForwardSplit,
    actual: Sequence[float],
    positions: tuple[float, ...] | None,
    cost_per_unit_turnover: float,
) -> dict[str, list[float]] | None:
    """Evaluate explicit exposures with previous-observation turnover accounting."""
    if positions is None:
        return None
    turnover: list[float] = []
    gross: list[float] = []
    costs: list[float] = []
    net: list[float] = []
    previous = positions[split.test_start - 1]
    for offset, index in enumerate(range(split.test_start, split.test_end)):
        position = positions[index]
        changed = abs(position - previous)
        gross_value = position * actual[offset]
        cost = cost_per_unit_turnover * changed
        turnover.append(changed)
        gross.append(gross_value)
        costs.append(cost)
        net.append(gross_value - cost)
        previous = position
    return {
        "turnover": turnover,
        "gross_returns": gross,
        "costs": costs,
        "net_returns": net,
    }


def _net_cost_metrics(
    values: Mapping[str, list[float]] | None,
) -> dict[str, Any]:
    """Summarize gross, explicit cost, net, and turnover without inventing positions."""
    if values is None:
        return {
            "status": "not_computable",
            "reason": "explicit positions are required; scores are not positions",
            "observations": 0,
            "gross_mean": None,
            "net_mean": None,
            "gross_total": None,
            "net_total": None,
            "cost_total": None,
            "turnover_mean": None,
            "turnover_total": None,
        }
    gross = values["gross_returns"]
    net = values["net_returns"]
    costs = values["costs"]
    turnover = values["turnover"]
    return {
        "status": "computed_from_explicit_positions",
        "reason": None,
        "observations": len(net),
        "gross_mean": _mean(gross),
        "net_mean": _mean(net),
        "gross_total": math.fsum(gross),
        "net_total": math.fsum(net),
        "cost_total": math.fsum(costs),
        "turnover_mean": _mean(turnover),
        "turnover_total": math.fsum(turnover),
        "turnover_convention": _TURNOVER_CONVENTION,
    }


def _monotonicity(
    scores: Sequence[float],
    predictions: Sequence[float],
    actual: Sequence[float],
) -> dict[str, Any]:
    """Measure rank association without selecting or refitting on validation data."""
    return {
        "score_return_spearman": _spearman(scores, actual),
        "prediction_return_spearman": _spearman(predictions, actual),
    }


def _drift(
    train_scores: Sequence[float],
    test_scores: Sequence[float],
    train_returns: Sequence[float],
    test_returns: Sequence[float],
) -> dict[str, Any]:
    """Measure validation-versus-training location and support drift."""
    train_mean = _mean(train_scores)
    test_mean = _mean(test_scores)
    train_std = _population_std(train_scores)
    lower = min(train_scores)
    upper = max(train_scores)
    return {
        "score_mean_shift": test_mean - train_mean,
        "score_standardized_mean_shift": (
            (test_mean - train_mean) / train_std if train_std > 0.0 else None
        ),
        "forward_return_mean_shift": _mean(test_returns) - _mean(train_returns),
        "outside_training_score_range_fraction": (
            sum(value < lower or value > upper for value in test_scores)
            / len(test_scores)
        ),
    }


def _decay(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare chronological halves of frozen validation predictions."""
    if len(rows) < 2:
        return {
            "status": "not_computable",
            "first_half_rmse": None,
            "second_half_rmse": None,
            "first_half_forward_return_mean": None,
            "second_half_forward_return_mean": None,
            "first_half_net_mean": None,
            "second_half_net_mean": None,
            "rmse_change": None,
            "forward_return_mean_change": None,
            "net_mean_change": None,
        }
    midpoint = len(rows) // 2
    halves = (list(rows[:midpoint]), list(rows[midpoint:]))
    result: dict[str, Any] = {"status": "computed"}
    for name, part in zip(("first_half", "second_half"), halves, strict=True):
        errors = [
            row["expected_forward_return"] - row["realized_forward_return"]
            for row in part
        ]
        net_values = [row["net_return"] for row in part]
        result[f"{name}_rmse"] = _rmse_from_errors(errors)
        result[f"{name}_forward_return_mean"] = _mean(
            [row["realized_forward_return"] for row in part]
        )
        result[f"{name}_net_mean"] = (
            _mean(net_values) if net_values[0] is not None else None
        )
    result["rmse_change"] = (
        result["second_half_rmse"] - result["first_half_rmse"]
    )
    result["forward_return_mean_change"] = (
        result["second_half_forward_return_mean"]
        - result["first_half_forward_return_mean"]
    )
    result["net_mean_change"] = (
        result["second_half_net_mean"] - result["first_half_net_mean"]
        if result["first_half_net_mean"] is not None
        else None
    )
    return result


def _fit_payload(
    window: Mapping[str, Any], configuration_sha256: str, source_sha256: str
) -> dict[str, Any]:
    """Bind only training information and frozen parameters in a fit receipt."""
    return {
        "split": window["split"],
        "model": window["model"],
        "training": window["training"],
        "train_lineage": window["train_lineage"],
        "configuration_sha256": configuration_sha256,
        "source_sha256": source_sha256,
    }


def _evaluation_payload(window: Mapping[str, Any]) -> dict[str, Any]:
    """Bind post-fit predictions and every diagnostic to the same window."""
    return {
        "predictions": window["predictions"],
        "metrics": window["metrics"],
        "diagnostics": window["diagnostics"],
        "test_lineage": window["test_lineage"],
    }


def _window_receipt(
    window: Mapping[str, Any],
    configuration_sha256: str,
    source_sha256: str,
    previous_receipt_sha256: str,
) -> dict[str, Any]:
    """Create one deterministic, versioned, hash-chained lineage receipt."""
    body = {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "calibration_id": CALIBRATION_ID,
        "split_id": window["split"]["split_id"],
        "model_sha256": window["model_sha256"],
        "fit_sha256": content_hash(
            _fit_payload(window, configuration_sha256, source_sha256)
        ),
        "evaluation_sha256": content_hash(_evaluation_payload(window)),
        "previous_receipt_sha256": previous_receipt_sha256,
    }
    return {**body, "receipt_sha256": content_hash(body)}


def _window_data_lineage(
    scores: Sequence[float],
    returns: Sequence[float],
    label_ends: Sequence[int],
    positions: tuple[float, ...] | None,
) -> dict[str, Any]:
    """Hash exact row slices and label-availability metadata for one window."""
    return {
        "scores_sha256": content_hash(list(scores)),
        "forward_returns_sha256": content_hash(list(returns)),
        "label_end_indices_sha256": content_hash(list(label_ends)),
        "positions_sha256": (
            content_hash(list(positions)) if positions is not None else None
        ),
    }


def _build_window(
    split: WalkForwardSplit,
    scores: tuple[float, ...],
    returns: tuple[float, ...],
    label_ends: tuple[int, ...],
    positions: tuple[float, ...] | None,
    configuration: Mapping[str, Any],
    source_sha256: str,
    previous_receipt_sha256: str,
) -> dict[str, Any]:
    """Fit on one training slice, freeze, then evaluate its future slice."""
    train_slice = slice(split.train_start, split.train_end)
    test_slice = slice(split.test_start, split.test_end)
    train_scores = scores[train_slice]
    train_returns = returns[train_slice]
    test_scores = scores[test_slice]
    test_returns = returns[test_slice]
    if max(label_ends[train_slice]) > split.test_start:
        raise ValueError(
            "lookahead: a training forward return is unresolved at test_start"
        )
    model_value = fit_alpha_calibration(
        train_scores,
        train_returns,
        confidence_level=configuration["confidence_level"],
    )
    model = model_value.as_dict()
    training_predictions = [
        model_value.predict(value) for value in train_scores
    ]
    test_predictions = [model_value.predict(value) for value in test_scores]
    net_values = _net_cost_values(
        split,
        test_returns,
        positions,
        configuration["cost_per_unit_turnover"],
    )
    rows: list[dict[str, Any]] = []
    for offset, index in enumerate(range(split.test_start, split.test_end)):
        uncertainty = model_value.prediction_uncertainty(scores[index])
        row: dict[str, Any] = {
            "observation_index": index,
            "label_end_index": label_ends[index],
            "score": scores[index],
            "realized_forward_return": returns[index],
            **uncertainty,
            "position": positions[index] if positions is not None else None,
            "turnover": None,
            "cost": None,
            "gross_return": None,
            "net_return": None,
        }
        if net_values is not None:
            row.update(
                {
                    "turnover": net_values["turnover"][offset],
                    "cost": net_values["costs"][offset],
                    "gross_return": net_values["gross_returns"][offset],
                    "net_return": net_values["net_returns"][offset],
                }
            )
        rows.append(row)
    calibrated = _error_metrics(test_predictions, test_returns)
    baselines = _baseline_metrics(
        test_scores, test_returns, model_value.forward_return_mean
    )
    calibration = _calibration_bins(
        training_predictions,
        test_predictions,
        test_returns,
        configuration["calibration_bins"],
    )
    metrics = {
        "calibrated": calibrated,
        "baselines": baselines,
        "rmse_skill_vs_baselines": _skill_scores(calibrated, baselines),
        "calibration": calibration,
        "net_cost": _net_cost_metrics(net_values),
    }
    interval_hits = sum(
        row["prediction_lower"]
        <= row["realized_forward_return"]
        <= row["prediction_upper"]
        for row in rows
    )
    monotonicity = _monotonicity(test_scores, test_predictions, test_returns)
    monotonicity["bin_realized_mean_nondecreasing"] = calibration[
        "bin_realized_mean_nondecreasing"
    ]
    diagnostics = {
        "monotonicity": monotonicity,
        "drift": _drift(train_scores, test_scores, train_returns, test_returns),
        "decay": _decay(rows),
        "coverage": {
            "prediction_coverage": 1.0,
            "prediction_interval_coverage": interval_hits / len(rows),
            "mean_prediction_interval_width": _mean(
                [
                    row["prediction_upper"] - row["prediction_lower"]
                    for row in rows
                ]
            ),
            "outside_training_score_range_fraction": (
                _outside_range(train_scores, test_scores)
            ),
        },
        "turnover": metrics["net_cost"],
    }
    training = {
        "observations": len(train_scores),
        "score_mean": model_value.score_mean,
        "forward_return_mean": model_value.forward_return_mean,
        "residual_root_mean_squared_error": _rmse_from_errors(
            [
                prediction - value
                for prediction, value in zip(
                    training_predictions, train_returns, strict=True
                )
            ]
        ),
        "score_return_spearman": _spearman(train_scores, train_returns),
        "maximum_label_end_index": max(label_ends[train_slice]),
        "fit_completed_before_validation": True,
    }
    train_positions = positions[train_slice] if positions is not None else None
    test_positions = positions[test_slice] if positions is not None else None
    window: dict[str, Any] = {
        "split": split.as_dict(),
        "model": model,
        "model_sha256": content_hash(model),
        "training": training,
        "predictions": rows,
        "metrics": metrics,
        "diagnostics": diagnostics,
        "train_lineage": _window_data_lineage(
            train_scores,
            train_returns,
            label_ends[train_slice],
            train_positions,
        ),
        "test_lineage": _window_data_lineage(
            test_scores,
            test_returns,
            label_ends[test_slice],
            test_positions,
        ),
    }
    window["lineage_receipt"] = _window_receipt(
        window,
        configuration["configuration_sha256"],
        source_sha256,
        previous_receipt_sha256,
    )
    return window


def _outside_range(
    training_scores: Sequence[float], test_scores: Sequence[float]
) -> float:
    """Return the extrapolation fraction used by the coverage diagnostic."""
    lower = min(training_scores)
    upper = max(training_scores)
    return sum(value < lower or value > upper for value in test_scores) / len(
        test_scores
    )


def _aggregate_windows(windows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Pool only disjoint frozen validation predictions across all windows."""
    rows = [row for window in windows for row in window["predictions"]]
    scores = [row["score"] for row in rows]
    actual = [row["realized_forward_return"] for row in rows]
    predictions = [row["expected_forward_return"] for row in rows]
    training_means = [
        window["training"]["forward_return_mean"]
        for window in windows
        for _ in window["predictions"]
    ]
    calibrated = _error_metrics(predictions, actual)
    baselines = {
        "training_mean": _error_metrics(training_means, actual),
        "zero": _error_metrics([0.0] * len(actual), actual),
        "raw_score": _error_metrics(scores, actual),
    }
    has_net = rows[0]["net_return"] is not None
    net_values = (
        {
            "turnover": [row["turnover"] for row in rows],
            "gross_returns": [row["gross_return"] for row in rows],
            "costs": [row["cost"] for row in rows],
            "net_returns": [row["net_return"] for row in rows],
        }
        if has_net
        else None
    )
    net_cost = _net_cost_metrics(net_values)
    slopes = [window["model"]["slope"] for window in windows]
    intercepts = [window["model"]["intercept"] for window in windows]
    slope_changes = [
        abs(right - left)
        for left, right in zip(slopes, slopes[1:], strict=False)
    ]
    interval_hits = sum(
        row["prediction_lower"]
        <= row["realized_forward_return"]
        <= row["prediction_upper"]
        for row in rows
    )
    spearman_values = [
        window["diagnostics"]["monotonicity"]["score_return_spearman"]
        for window in windows
        if window["diagnostics"]["monotonicity"]["score_return_spearman"]
        is not None
    ]
    drift_values = [
        abs(window["diagnostics"]["drift"]["score_standardized_mean_shift"])
        for window in windows
        if window["diagnostics"]["drift"]["score_standardized_mean_shift"]
        is not None
    ]
    total = len(rows)
    expected_calibration = (
        math.fsum(
            window["metrics"]["calibration"]["expected_calibration_error"]
            * len(window["predictions"])
            for window in windows
        )
        / total
    )
    aggregate = {
        "calibrated": calibrated,
        "baselines": baselines,
        "rmse_skill_vs_baselines": _skill_scores(calibrated, baselines),
        "calibration": {
            "expected_calibration_error": expected_calibration,
            "maximum_calibration_error": max(
                window["metrics"]["calibration"]["maximum_calibration_error"]
                for window in windows
            ),
        },
        "net_cost": net_cost,
        "diagnostics": {
            "monotonicity": {
                "score_return_spearman": _spearman(scores, actual),
                "prediction_return_spearman": _spearman(predictions, actual),
                "mean_window_score_return_spearman": (
                    _mean(spearman_values) if spearman_values else None
                ),
                "positive_window_spearman_fraction": (
                    sum(value > 0.0 for value in spearman_values)
                    / len(spearman_values)
                    if spearman_values
                    else None
                ),
            },
            "stability": {
                "intercept_mean": _mean(intercepts),
                "intercept_population_std": _population_std(intercepts),
                "slope_mean": _mean(slopes),
                "slope_population_std": _population_std(slopes),
                "slope_min": min(slopes),
                "slope_max": max(slopes),
                "slope_sign_consistent": all(value > 0.0 for value in slopes)
                or all(value < 0.0 for value in slopes),
                "mean_absolute_successive_slope_change": (
                    _mean(slope_changes) if slope_changes else None
                ),
                "last_minus_first_rmse": (
                    windows[-1]["metrics"]["calibrated"][
                        "root_mean_squared_error"
                    ]
                    - windows[0]["metrics"]["calibrated"][
                        "root_mean_squared_error"
                    ]
                ),
            },
            "drift": {
                "mean_absolute_window_standardized_score_shift": (
                    _mean(drift_values) if drift_values else None
                ),
                "outside_training_score_range_fraction": _mean(
                    [
                        window["diagnostics"]["drift"][
                            "outside_training_score_range_fraction"
                        ]
                        for window in windows
                    ]
                ),
            },
            "decay": _decay(rows),
            "coverage": {
                "prediction_coverage": 1.0,
                "prediction_interval_coverage": interval_hits / total,
                "mean_prediction_interval_width": _mean(
                    [
                        row["prediction_upper"] - row["prediction_lower"]
                        for row in rows
                    ]
                ),
            },
            "turnover": net_cost,
        },
    }
    return aggregate


def calibrate_walk_forward(
    scores: Sequence[float],
    forward_returns: Sequence[float],
    *,
    splits: Sequence[WalkForwardSplit],
    positions: Sequence[float] | None = None,
    cost_per_unit_turnover: float = 0.0,
    confidence_level: float = 0.95,
    calibration_bins: int = 5,
    forward_return_horizon: int = 1,
    label_end_indices: Sequence[int] | None = None,
    embargo: int = 0,
    holdout_period: Mapping[str, int] | None = None,
    source_lineage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Refit training-only calibration per window and freeze validation predictions.

    `label_end_indices` are exclusive availability boundaries. A training label
    ending after `test_start` is rejected as lookahead. With no explicit label
    ends, `forward_return_horizon` supplies them. Net-cost diagnostics require
    explicit positions; a score is never silently interpreted as a position.
    """
    score_values = _series(scores, "scores")
    return_values = _series(forward_returns, "forward_returns")
    if len(score_values) != len(return_values):
        raise ValueError("scores and forward_returns must have equal lengths")
    if type(embargo) is not int or embargo < 0:
        raise ValueError("embargo must be a non-negative integer")
    split_values = _validated_splits(splits, len(score_values), embargo)
    holdout = _validated_holdout(
        holdout_period, len(score_values), embargo, split_values
    )
    position_values = (
        _series(positions, "positions") if positions is not None else None
    )
    if position_values is not None and len(position_values) != len(
        score_values
    ):
        raise ValueError("positions must match the input observations")
    cost = _nonnegative_number(cost_per_unit_turnover, "cost_per_unit_turnover")
    if cost > 0.0 and position_values is None:
        raise ValueError("positive costs require explicit positions")
    level = _confidence_level(confidence_level)
    if type(calibration_bins) is not int or calibration_bins < 2:
        raise ValueError("calibration_bins must be an integer >= 2")
    label_ends = _label_ends(
        len(score_values), forward_return_horizon, label_end_indices
    )
    source = _json_copy(source_lineage, "source_lineage")
    configuration: dict[str, Any] = {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "calibration_id": CALIBRATION_ID,
        "cost_per_unit_turnover": cost,
        "confidence_level": level,
        "calibration_bins": calibration_bins,
        "forward_return_horizon": forward_return_horizon,
        "label_index_source": (
            "explicit" if label_end_indices is not None else "unit_horizon"
        ),
        "embargo_observations": embargo,
        "position_source": (
            "explicit" if position_values is not None else "not_supplied"
        ),
        "turnover_convention": (
            _TURNOVER_CONVENTION if position_values is not None else None
        ),
        "interval_method": "normal_approximation_ols_v1",
    }
    configuration["configuration_sha256"] = content_hash(configuration)
    source_sha256 = content_hash(source)
    windows: list[dict[str, Any]] = []
    previous_receipt = _ZERO_DIGEST
    for split in split_values:
        window = _build_window(
            split,
            score_values,
            return_values,
            label_ends,
            position_values,
            configuration,
            source_sha256,
            previous_receipt,
        )
        previous_receipt = window["lineage_receipt"]["receipt_sha256"]
        windows.append(window)
    input_lineage = {
        "source": source,
        "source_sha256": source_sha256,
        "scores_sha256": content_hash(list(score_values)),
        "forward_returns_sha256": content_hash(list(return_values)),
        "positions_sha256": (
            content_hash(list(position_values))
            if position_values is not None
            else None
        ),
        "label_end_indices_sha256": content_hash(list(label_ends)),
        "splits_sha256": content_hash(
            [split.as_dict() for split in split_values]
        ),
        "configuration_sha256": configuration["configuration_sha256"],
    }
    report: dict[str, Any] = {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "calibration_id": CALIBRATION_ID,
        "method": CALIBRATION_METHOD,
        "status": "research_diagnostics_complete",
        "warning": _WARNING,
        "uses_final_holdout": False,
        "observations": len(score_values),
        "holdout_period": holdout,
        "configuration": configuration,
        "input_lineage": input_lineage,
        "windows": windows,
        "aggregate": _aggregate_windows(windows),
        "final_receipt_sha256": previous_receipt,
    }
    report["report_sha256"] = content_hash(report)
    return report


def _require_digest(value: object, field: str) -> str:
    """Validate a lowercase SHA-256 value used by the verifier."""
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise CalibrationIntegrityError(f"{field} must be a lowercase SHA-256")
    return value


def _verify_internal(report: Mapping[str, Any]) -> tuple[WalkForwardSplit, ...]:
    """Verify closed shapes, self-hashes, window receipts, and the hash chain."""
    if not isinstance(report, dict) or set(report) != _TOP_FIELDS:
        raise CalibrationIntegrityError(
            "calibration report has missing or unknown fields"
        )
    if report["schema_version"] != CALIBRATION_SCHEMA_VERSION:
        raise CalibrationIntegrityError(
            "unsupported calibration schema version"
        )
    if report["calibration_id"] != CALIBRATION_ID:
        raise CalibrationIntegrityError("calibration identifier mismatch")
    if report["method"] != CALIBRATION_METHOD:
        raise CalibrationIntegrityError("calibration method mismatch")
    declared = _require_digest(report["report_sha256"], "report_sha256")
    body = {
        key: value for key, value in report.items() if key != "report_sha256"
    }
    if not hmac.compare_digest(content_hash(body), declared):
        raise CalibrationIntegrityError("calibration report digest mismatch")
    if not isinstance(report["windows"], list) or not report["windows"]:
        raise CalibrationIntegrityError("calibration report has no windows")
    try:
        splits = tuple(
            _split_from_dict(window["split"]) for window in report["windows"]
        )
        embargo = report["configuration"]["embargo_observations"]
        _validated_splits(splits, report["observations"], embargo)
        _validated_holdout(
            report["holdout_period"],
            report["observations"],
            embargo,
            splits,
        )
        if (
            content_hash([split.as_dict() for split in splits])
            != report["input_lineage"]["splits_sha256"]
        ):
            raise CalibrationIntegrityError("split lineage digest mismatch")
        source = report["input_lineage"]["source"]
        if content_hash(source) != report["input_lineage"]["source_sha256"]:
            raise CalibrationIntegrityError("source lineage digest mismatch")
        configuration = dict(report["configuration"])
        config_digest = configuration.pop("configuration_sha256")
        if content_hash(configuration) != config_digest:
            raise CalibrationIntegrityError("configuration digest mismatch")
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, CalibrationIntegrityError):
            raise
        raise CalibrationIntegrityError(
            "calibration geometry or lineage is invalid"
        ) from exc
    previous = _ZERO_DIGEST
    for split, window in zip(splits, report["windows"], strict=True):
        if not isinstance(window, dict) or set(window) != _WINDOW_FIELDS:
            raise CalibrationIntegrityError(
                "calibration window has missing or unknown fields"
            )
        if window["split"] != split.as_dict():
            raise CalibrationIntegrityError("window split order mismatch")
        model_digest = _require_digest(window["model_sha256"], "model_sha256")
        if content_hash(window["model"]) != model_digest:
            raise CalibrationIntegrityError("frozen model digest mismatch")
        receipt = window["lineage_receipt"]
        if not isinstance(receipt, dict) or set(receipt) != _RECEIPT_FIELDS:
            raise CalibrationIntegrityError(
                "lineage receipt has invalid fields"
            )
        if receipt["schema_version"] != CALIBRATION_SCHEMA_VERSION:
            raise CalibrationIntegrityError(
                "unsupported lineage receipt version"
            )
        if receipt["calibration_id"] != CALIBRATION_ID:
            raise CalibrationIntegrityError(
                "lineage receipt identifier mismatch"
            )
        if receipt["split_id"] != split.split_id:
            raise CalibrationIntegrityError("lineage receipt split mismatch")
        if receipt["model_sha256"] != model_digest:
            raise CalibrationIntegrityError("lineage receipt model mismatch")
        if receipt["previous_receipt_sha256"] != previous:
            raise CalibrationIntegrityError("lineage receipt chain mismatch")
        fit_hash = content_hash(
            _fit_payload(
                window, config_digest, report["input_lineage"]["source_sha256"]
            )
        )
        evaluation_hash = content_hash(_evaluation_payload(window))
        if receipt["fit_sha256"] != fit_hash:
            raise CalibrationIntegrityError("lineage fit digest mismatch")
        if receipt["evaluation_sha256"] != evaluation_hash:
            raise CalibrationIntegrityError(
                "lineage evaluation digest mismatch"
            )
        receipt_body = {
            key: value
            for key, value in receipt.items()
            if key != "receipt_sha256"
        }
        if content_hash(receipt_body) != receipt["receipt_sha256"]:
            raise CalibrationIntegrityError("lineage receipt digest mismatch")
        previous = receipt["receipt_sha256"]
    if report["final_receipt_sha256"] != previous:
        raise CalibrationIntegrityError("final lineage receipt mismatch")
    return splits


def verify_walk_forward_calibration(
    report: Mapping[str, Any],
    *,
    expected_report_sha256: str | None = None,
    scores: Sequence[float] | None = None,
    forward_returns: Sequence[float] | None = None,
    splits: Sequence[WalkForwardSplit] | None = None,
    positions: Sequence[float] | None = None,
    label_end_indices: Sequence[int] | None = None,
    source_lineage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reject tampering and optionally recompute from independently supplied data.

    Internal hashes detect edits to an unmodified report. An independently held
    `expected_report_sha256` pins the whole report. Supplying the source series
    additionally recomputes every fit, prediction, metric, and receipt.
    """
    if expected_report_sha256 is not None:
        expected = _require_digest(
            expected_report_sha256, "expected_report_sha256"
        )
        actual = (
            report.get("report_sha256") if isinstance(report, Mapping) else None
        )
        if not isinstance(actual, str) or not hmac.compare_digest(
            expected, actual
        ):
            raise CalibrationIntegrityError(
                "trusted calibration digest mismatch"
            )
    embedded_splits = _verify_internal(report)
    rebound = scores is not None or forward_returns is not None
    if rebound:
        if scores is None or forward_returns is None:
            raise CalibrationIntegrityError(
                "both scores and forward_returns are required for rebinding"
            )
        configuration = report["configuration"]
        source = (
            source_lineage
            if source_lineage is not None
            else report["input_lineage"]["source"]
        )
        rebuilt = calibrate_walk_forward(
            scores,
            forward_returns,
            splits=embedded_splits if splits is None else splits,
            positions=positions,
            cost_per_unit_turnover=configuration["cost_per_unit_turnover"],
            confidence_level=configuration["confidence_level"],
            calibration_bins=configuration["calibration_bins"],
            forward_return_horizon=configuration["forward_return_horizon"],
            label_end_indices=label_end_indices,
            embargo=configuration["embargo_observations"],
            holdout_period=report["holdout_period"],
            source_lineage=source,
        )
        if rebuilt["report_sha256"] != report["report_sha256"]:
            raise CalibrationIntegrityError(
                "source-data calibration recomputation mismatch"
            )
    return {
        "status": "verified_internal_integrity",
        "report_sha256": report["report_sha256"],
        "source_data_rebound": rebound,
    }


def assert_walk_forward_calibration_integrity(
    report: Mapping[str, Any], *, expected_report_sha256: str | None = None
) -> None:
    """Assert internal and optionally trusted-pin integrity, returning no claim."""
    verify_walk_forward_calibration(
        report, expected_report_sha256=expected_report_sha256
    )
