"""Registered cross-sectional forecasts to exact constrained paper targets.

Only the registered score calibration creates expected alpha. Panel return
history is used exclusively for covariance estimation. Registry, strategy,
dataset and feature bindings are checked when the forecast is built and again
when it is optimized. The API reads registered records without evaluating or
consuming a sealed holdout and makes no research acceptance or profit claim.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from nirnay.research.experiments.schema import (
    content_hash,
    validate_registered_experiment,
)
from nirnay.research.experiments.store import ExperimentRegistry
from nirnay.research.features.admitted import VerifiedFeaturePanel
from nirnay.research.features.lineage import assert_feature_lineage
from nirnay.research.features.registry import feature_digest_for
from nirnay.research.portfolio.alpha_calibration import (
    WalkForwardAlphaCalibration,
)
from nirnay.research.portfolio.input_snapshot import (
    LiquidityEstimate,
    PortfolioInputSnapshot,
)
from nirnay.research.portfolio.input_snapshot import (
    PortfolioConstraints as PortfolioConstraints,
)
from nirnay.research.portfolio.mean_variance import (
    constrained_mean_variance,
    estimate_covariance,
)
from nirnay.research.strategies.cross_sectional import xs_scores
from nirnay.research.strategies.registry import (
    StrategySpec,
    get_strategy_spec,
    strategy_digest_for,
    validate_strategy_params,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_BINDING_TOLERANCE = Decimal("0.00000001")
_CONTINUOUS_WEIGHT_QUANTUM = Decimal("0.000000000001")
_DATASET_FIELDS = frozenset(
    {
        "dataset_id",
        "dataset_version",
        "dataset_manifest_sha256",
        "dataset_lineage",
        "dataset_lineage_sha256",
        "feature_version",
        "feature_digest",
        "feature_lineage",
        "feature_lineage_sha256",
        "dataset_snapshot_sha256",
        "verified_panel_sha256",
        "dataset_as_of_ns",
    }
)
_DECLARATION_FIELDS = frozenset(
    {
        "schema_version",
        "score_calibration",
        "alpha_per_score",
        "covariance_window",
        "covariance_shrinkage",
        "max_age_ns",
        "calibration_id",
    }
)
_RECEIPT_FIELDS = frozenset(
    {
        "schema_version",
        "experiment_id",
        "experiment_record_hash",
        "experiment_body_sha256",
        "strategy_id",
        "strategy_spec",
        "strategy_spec_sha256",
        "strategy_code_hash",
        "strategy_params",
        "forecast_declaration",
        "panel_sha256",
        "panel_timestamps_sha256",
        "scores_sha256",
        "expected_alpha_sha256",
        "covariance_sha256",
        "as_of_utc_ns",
        "decision_utc_ns",
        "alpha_calibration",
        "alpha_uncertainty",
        *_DATASET_FIELDS,
    }
)


def _decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError(f"{field} must be a Decimal or integer")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _positive_timestamp(value: object, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{field} must be a positive integer UTC timestamp")
    return value


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field} must be a finite number")
    return result


def _exact_keys(
    value: object, instruments: tuple[str, ...], field: str
) -> Mapping:
    if not isinstance(value, Mapping) or set(value) != set(instruments):
        raise ValueError(f"{field} must cover exactly the forecast instruments")
    return value


def _registered_record(registry: ExperimentRegistry, experiment_id: str) -> Any:
    if not isinstance(registry, ExperimentRegistry):
        raise ValueError("registry must be an ExperimentRegistry")
    if not isinstance(experiment_id, str) or not experiment_id.strip():
        raise ValueError("experiment_id must be a non-empty string")
    registry.verify_integrity()
    row = registry.record(experiment_id)
    if row is None:
        raise ValueError(f"unknown registered experiment: {experiment_id}")
    if row.status != "registered":
        raise ValueError(
            "signal forecasts require an active status='registered' record"
        )
    validate_registered_experiment(row.body)
    return row


def _strategy_declaration(row: Any) -> tuple[StrategySpec, dict, dict]:
    body = row.body
    if body["search_space"]["family"] != "cross_sectional_momentum":
        raise ValueError(
            "signal forecasts require registered cross-sectional momentum"
        )
    spec = get_strategy_spec("cross_sectional_momentum.v1")
    config = body["config"]
    params = config.get("strategy_params")
    if not isinstance(params, dict):
        raise ValueError("registered config.strategy_params is required")
    validate_strategy_params(spec, params)
    if params["mode"] != "long_top" or float(params["budget"]) != 1.0:
        raise ValueError(
            "paper signal forecasts require long_top mode and budget 1"
        )
    declared_configs = body["search_space"].get("configs")
    if not isinstance(declared_configs, list) or content_hash(params) not in {
        content_hash(item)
        for item in declared_configs
        if isinstance(item, dict)
    }:
        raise ValueError(
            "strategy_params are outside the registered search space"
        )
    declaration = config.get("signal_forecast")
    if not isinstance(declaration, dict) or set(declaration) not in {
        _DECLARATION_FIELDS,
        _DECLARATION_FIELDS - {"calibration_id"},
    }:
        raise ValueError(
            "registered config.signal_forecast has an invalid shape"
        )
    if (
        declaration["schema_version"] != 1
        or type(declaration["schema_version"]) is not int
    ):
        raise ValueError("signal_forecast.schema_version must be 1")
    if declaration["score_calibration"] not in {
        "cross_sectional_demeaned_v1",
        "walk_forward_affine_ols_v1",
    }:
        raise ValueError("unsupported registered score calibration")
    if declaration["score_calibration"] == "walk_forward_affine_ols_v1":
        if declaration.get("calibration_id") != (
            "walk-forward-alpha-calibration:v1"
        ):
            raise ValueError("registered walk-forward calibration is required")
    if _number(declaration["alpha_per_score"], "alpha_per_score") <= 0.0:
        raise ValueError("alpha_per_score must be positive")
    if (
        type(declaration["covariance_window"]) is not int
        or declaration["covariance_window"] < 2
    ):
        raise ValueError("covariance_window must be an integer >= 2")
    shrinkage = _number(
        declaration["covariance_shrinkage"], "covariance_shrinkage"
    )
    if not 0.0 <= shrinkage <= 1.0:
        raise ValueError("covariance_shrinkage must be within [0, 1]")
    _positive_timestamp(declaration["max_age_ns"], "signal_forecast.max_age_ns")
    if body["strategy_code_hash"] != strategy_digest_for(spec):
        raise ValueError(
            "registered strategy_code_hash does not match the strategy spec"
        )
    return spec, params, declaration


def _dataset_binding(
    row: Any,
    panel: VerifiedFeaturePanel,
    *,
    lookback: int,
) -> dict[str, Any]:
    if not isinstance(panel, VerifiedFeaturePanel):
        raise ValueError("panel must be a VerifiedFeaturePanel")
    panel.verify()
    supplied = panel.binding_fields()
    body = row.body
    for name in (
        "dataset_id",
        "dataset_version",
        "dataset_manifest_sha256",
        "dataset_lineage",
        "feature_version",
        "feature_digest",
    ):
        if supplied[name] != body.get(name):
            raise ValueError(
                f"verified panel {name} mismatches registration"
            )
    if supplied["dataset_lineage_sha256"] != content_hash(
        body["dataset_lineage"]
    ):
        raise ValueError("dataset lineage receipt digest mismatch")
    lineage = supplied["feature_lineage"]
    assert_feature_lineage(
        lineage,
        supplied["feature_lineage_sha256"],
        created_at_utc_ns=panel.source_snapshot.created_at_utc_ns,
    )
    if lineage["feature_version"] != body["feature_version"]:
        raise ValueError("feature lineage version mismatches registration")
    if lineage["declared_config"] != {"window": lookback}:
        raise ValueError(
            "feature lineage window mismatches registered lookback"
        )
    if lineage["as_of_utc_ns"] > panel.timestamps_ns[0]:
        raise ValueError("feature lineage follows a panel observation")
    expected_feature_digest = feature_digest_for(
        body["feature_version"], lineage["declared_config"]
    )
    if supplied["feature_digest"] != expected_feature_digest:
        raise ValueError("feature registry digest mismatches feature lineage")
    if body.get("dataset_origin") != "MARKET":
        raise ValueError("verified forecasts require a MARKET dataset")
    if body.get("universe_id") != panel.source_snapshot.admission_receipt[
        "universe_id"
    ]:
        raise ValueError("verified panel universe mismatches registration")
    return supplied

def _expected_alphas(
    scores: Sequence[float], alpha_per_score: float
) -> tuple[float, ...]:
    center = math.fsum(scores) / len(scores)
    values = tuple(alpha_per_score * (score - center) for score in scores)
    if not all(math.isfinite(value) for value in values):
        raise ValueError(
            "registered score calibration produced non-finite alpha"
        )
    return values


def _static_receipt(
    row: Any,
    spec: StrategySpec,
    params: dict,
    declaration: dict,
    source: Mapping,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "experiment_id": row.experiment_id,
        "experiment_record_hash": row.record_hash,
        "experiment_body_sha256": row.body_sha256,
        "strategy_id": spec.strategy_id,
        "strategy_spec": spec.as_dict(),
        "strategy_spec_sha256": content_hash(spec.as_dict()),
        "strategy_code_hash": row.body["strategy_code_hash"],
        "strategy_params": dict(params),
        "forecast_declaration": dict(declaration),
        **{name: source[name] for name in sorted(_DATASET_FIELDS)},
    }


@dataclass(frozen=True, slots=True)
class RegisteredForecast:
    """Immutable scores, registered alpha and covariance with full lineage."""

    instruments: tuple[str, ...]
    scores: tuple[float, ...]
    expected_alpha: tuple[float, ...]
    covariance: tuple[tuple[float, ...], ...]
    as_of_utc_ns: int
    decision_utc_ns: int
    receipt: dict[str, Any]
    panel: tuple[tuple[str, tuple[float, ...]], ...]
    panel_timestamps_ns: tuple[int, ...]
    verified_panel: VerifiedFeaturePanel = field(repr=False)
    alpha_calibration: WalkForwardAlphaCalibration | None = field(
        default=None, repr=False
    )
    _receipt_sha256: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.instruments, tuple) or any(
            not isinstance(name, str) or not name.strip()
            for name in self.instruments
        ):
            raise ValueError(
                "forecast instrument ids must be non-empty strings"
            )
        size = len(self.instruments)
        if size < 2 or tuple(sorted(set(self.instruments))) != self.instruments:
            raise ValueError("forecast instruments must be unique and sorted")
        if not isinstance(self.scores, tuple) or not isinstance(
            self.expected_alpha, tuple
        ):
            raise ValueError("forecast vectors must be immutable tuples")
        if len(self.scores) != size or len(self.expected_alpha) != size:
            raise ValueError("forecast vectors must match the instruments")
        scores = tuple(
            _number(value, "forecast score") for value in self.scores
        )
        alpha = tuple(
            _number(value, "forecast expected alpha")
            for value in self.expected_alpha
        )
        if not isinstance(self.covariance, tuple) or any(
            not isinstance(row, tuple) for row in self.covariance
        ):
            raise ValueError("forecast covariance must be an immutable matrix")
        if len(self.covariance) != size or any(
            len(row) != size for row in self.covariance
        ):
            raise ValueError(
                "forecast covariance shape must match the instruments"
            )
        covariance = tuple(
            tuple(_number(value, "forecast covariance") for value in row)
            for row in self.covariance
        )
        object.__setattr__(self, "scores", scores)
        object.__setattr__(self, "expected_alpha", alpha)
        object.__setattr__(self, "covariance", covariance)
        _positive_timestamp(self.as_of_utc_ns, "forecast as_of_utc_ns")
        _positive_timestamp(self.decision_utc_ns, "forecast decision_utc_ns")
        if self.decision_utc_ns < self.as_of_utc_ns:
            raise ValueError("forecast decision time precedes its observations")
        if not isinstance(self.panel, tuple) or len(self.panel) != size:
            raise ValueError("forecast panel evidence must be immutable")
        canonical_panel: list[tuple[str, tuple[float, ...]]] = []
        expected_size: int | None = None
        for item in self.panel:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ValueError("forecast panel rows have an invalid shape")
            name, values = item
            if not isinstance(values, tuple) or not values:
                raise ValueError("forecast panel rows must be non-empty tuples")
            converted = tuple(
                _number(value, "forecast panel price") for value in values
            )
            if any(value <= 0.0 for value in converted):
                raise ValueError("forecast panel prices must be positive")
            if expected_size is None:
                expected_size = len(converted)
            if len(converted) != expected_size:
                raise ValueError("forecast panel rows must have equal lengths")
            canonical_panel.append((name, converted))
        if tuple(name for name, _ in canonical_panel) != self.instruments:
            raise ValueError(
                "forecast panel evidence does not match instruments"
            )
        object.__setattr__(self, "panel", tuple(canonical_panel))
        timestamps = _panel_timestamps(
            self.panel_timestamps_ns,
            expected_size or 0,
            self.decision_utc_ns,
        )
        object.__setattr__(self, "panel_timestamps_ns", timestamps)
        if not isinstance(self.verified_panel, VerifiedFeaturePanel):
            raise ValueError("forecast requires its VerifiedFeaturePanel")
        if self.verified_panel.instruments != self.instruments:
            raise ValueError("verified panel instruments mismatch forecast")
        if self.verified_panel.timestamps_ns != timestamps:
            raise ValueError("verified panel timestamps mismatch forecast")
        if self.verified_panel.values != tuple(
            values for _name, values in self.panel
        ):
            raise ValueError("verified panel values mismatch forecast")
        if self.alpha_calibration is not None and not isinstance(
            self.alpha_calibration, WalkForwardAlphaCalibration
        ):
            raise ValueError("invalid walk-forward alpha calibration")
        if (
            not isinstance(self.receipt, dict)
            or set(self.receipt) != _RECEIPT_FIELDS
        ):
            raise ValueError("forecast receipt has missing or unknown fields")
        object.__setattr__(self, "_receipt_sha256", content_hash(self.receipt))

    def scores_by_instrument(self) -> dict[str, float]:
        """Return scores in deterministic instrument order."""
        return dict(zip(self.instruments, self.scores, strict=True))

    def alpha_by_instrument(self) -> dict[str, float]:
        """Return registered alpha in deterministic instrument order."""
        return dict(zip(self.instruments, self.expected_alpha, strict=True))

    def receipt_digest(self) -> str:
        """Return the trust pin a caller must retain independently for replay."""
        return content_hash(self.receipt)


@dataclass(frozen=True, slots=True)
class PositionTarget:
    """One exact target and its alpha, binding and rounding explanation."""

    instrument_id: str
    sector: str
    score: float
    expected_alpha: float
    previous_quantity: int
    quantity: int
    continuous_weight: Decimal
    continuous_value: Decimal
    weight: Decimal
    target_value: Decimal
    rounding_value_delta: Decimal
    rounding_adjustment: int
    name_limit: Decimal
    liquidity_limit: Decimal
    binding_constraints: tuple[str, ...]

    def explanation(self) -> dict[str, Any]:
        """Return a canonical per-position selection or rejection record."""
        if self.quantity > 0:
            selection = "selected"
            reason = "nonzero_quantity_after_alpha_risk_optimization"
        elif self.continuous_weight > 0:
            selection = "rejected"
            reason = "below_one_quantity_after_deterministic_rounding"
        elif self.expected_alpha <= 0:
            selection = "rejected"
            reason = "nonpositive_alpha_received_zero_optimizer_weight"
        else:
            selection = "rejected"
            reason = "positive_alpha_received_zero_weight_under_constraints"
        return {
            "alpha_source": "registered_cross_sectional_demeaned_v1",
            "target_selection": selection,
            "decision_reason": reason,
            "score": self.score,
            "expected_alpha": self.expected_alpha,
            "previous_quantity": self.previous_quantity,
            "target_quantity": self.quantity,
            "quantity_delta": self.quantity - self.previous_quantity,
            "continuous_weight": str(self.continuous_weight),
            "continuous_value": str(self.continuous_value),
            "target_weight": str(self.weight),
            "target_value": str(self.target_value),
            "rounding_value_delta": str(self.rounding_value_delta),
            "rounding_adjustment": self.rounding_adjustment,
            "name_limit": str(self.name_limit),
            "liquidity_limit": str(self.liquidity_limit),
            "effective_weight_limit": str(
                min(self.name_limit, self.liquidity_limit)
            ),
            "binding_constraints": list(self.binding_constraints),
            "rounding_policy": (
                "floor_to_nonnegative_integer_quantity"
                if self.rounding_adjustment == 0
                else "floor_then_one_quantity_turnover_repair"
            ),
        }

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical target and explanation mapping."""
        return {
            "instrument_id": self.instrument_id,
            "sector": self.sector,
            "explanation": self.explanation(),
        }


@dataclass(frozen=True, slots=True)
class SignalPortfolioPlan:
    """Replayable optimizer output and exact Decimal paper-target state."""

    forecast: RegisteredForecast
    integration_receipt: dict[str, Any]
    positions: tuple[PositionTarget, ...]
    capital: Decimal
    previous_cash: Decimal
    residual_cash: Decimal
    turnover: Decimal
    continuous_turnover: Decimal
    expected_alpha: float
    continuous_expected_alpha: float
    volatility: float
    continuous_volatility: float
    objective_value: float
    iterations: int
    previous_sector_exposures: tuple[tuple[str, Decimal], ...]
    continuous_sector_exposures: tuple[tuple[str, Decimal], ...]
    target_sector_exposures: tuple[tuple[str, Decimal], ...]
    portfolio_binding_constraints: tuple[str, ...]

    def paper_targets(self) -> dict[str, Decimal]:
        """Return Decimal weights compatible with the daily paper runner."""
        return {
            position.instrument_id: position.weight
            for position in self.positions
        }

    def as_dict(self) -> dict[str, Any]:
        """Return a strict-JSON replay record without acceptance claims."""
        return {
            "schema_version": 1,
            "disposition": "research_paper_targets_only",
            "forecast_receipt": dict(self.forecast.receipt),
            "integration_receipt": dict(self.integration_receipt),
            "capital": str(self.capital),
            "previous_cash": str(self.previous_cash),
            "residual_cash": str(self.residual_cash),
            "turnover": str(self.turnover),
            "continuous_turnover": str(self.continuous_turnover),
            "expected_alpha": self.expected_alpha,
            "continuous_expected_alpha": self.continuous_expected_alpha,
            "volatility": self.volatility,
            "continuous_volatility": self.continuous_volatility,
            "objective_value": self.objective_value,
            "iterations": self.iterations,
            "previous_sector_exposures": {
                name: str(value)
                for name, value in self.previous_sector_exposures
            },
            "continuous_sector_exposures": {
                name: str(value)
                for name, value in self.continuous_sector_exposures
            },
            "target_sector_exposures": {
                name: str(value) for name, value in self.target_sector_exposures
            },
            "portfolio_binding_constraints": list(
                self.portfolio_binding_constraints
            ),
            "paper_targets": {
                name: str(value)
                for name, value in sorted(self.paper_targets().items())
            },
            "positions": [position.as_dict() for position in self.positions],
        }

    def digest(self) -> str:
        """Return the canonical replay digest for the complete plan."""
        return content_hash(self.as_dict())


def _panel_timestamps(
    timestamps: Sequence[int], expected_size: int, decision_utc_ns: int
) -> tuple[int, ...]:
    if isinstance(timestamps, (str, bytes)) or not isinstance(
        timestamps, Sequence
    ):
        raise ValueError("panel_timestamps_ns must be a sequence")
    values = tuple(timestamps)
    if len(values) != expected_size or not values:
        raise ValueError("panel timestamps must align with every panel row")
    for value in values:
        _positive_timestamp(value, "panel timestamp")
    if any(
        later <= earlier
        for earlier, later in zip(values, values[1:], strict=False)
    ):
        raise ValueError("panel timestamps must be strictly increasing")
    if values[-1] > decision_utc_ns:
        raise ValueError("forecast observations occur after the decision time")
    return values


def _build_forecast(
    registry: ExperimentRegistry,
    experiment_id: str,
    panel: VerifiedFeaturePanel,
    *,
    decision_utc_ns: int,
    calibration: WalkForwardAlphaCalibration | None,
) -> RegisteredForecast:
    """Build registered alpha only from an admitted, verified dataset panel."""
    decision = _positive_timestamp(decision_utc_ns, "decision_utc_ns")
    row = _registered_record(registry, experiment_id)
    spec, params, declaration = _strategy_declaration(row)
    if not isinstance(panel, VerifiedFeaturePanel):
        raise ValueError("panel must be a VerifiedFeaturePanel")
    supplied = _dataset_binding(row, panel, lookback=params["lookback"])
    timestamps = _panel_timestamps(
        panel.timestamps_ns, len(panel.timestamps_ns), decision
    )
    as_of = timestamps[-1]
    if decision - as_of > declaration["max_age_ns"]:
        raise ValueError(
            "stale forecast observations exceed registered max_age_ns"
        )
    canonical_panel = panel.as_mapping()
    aligned_scores = xs_scores(canonical_panel, lookback=params["lookback"])
    expected_size = len(timestamps)
    latest = aligned_scores[-1]
    instruments = tuple(sorted(latest))
    if instruments != panel.instruments:
        raise ValueError("score instruments differ from the verified panel")
    scores = tuple(float(latest[name]) for name in instruments)
    if calibration is None:
        if declaration["score_calibration"] != "cross_sectional_demeaned_v1":
            raise ValueError("registered calibration artifact is required")
        alpha = _expected_alphas(scores, float(declaration["alpha_per_score"]))
        uncertainty = None
    else:
        if declaration["score_calibration"] != "walk_forward_affine_ols_v1":
            raise ValueError("forecast registration rejects calibrated alpha")
        if calibration.source_snapshot_digest != panel.snapshot_digest():
            raise ValueError("calibration dataset snapshot mismatch")
        alpha = calibration.expected_alpha(scores)
        uncertainty = calibration.uncertainty(instruments, scores)
    covariance_window = declaration["covariance_window"]
    if covariance_window > expected_size - 1:
        raise ValueError("covariance_window exceeds available panel returns")
    matrix = [
        [
            canonical_panel[name][index] / canonical_panel[name][index - 1]
            - 1.0
            for name in instruments
        ]
        for index in range(expected_size - covariance_window, expected_size)
    ]
    covariance = estimate_covariance(
        matrix, shrinkage=float(declaration["covariance_shrinkage"])
    )
    covariance_rows = tuple(
        tuple(float(value) for value in row_values)
        for row_values in covariance.tolist()
    )
    static = _static_receipt(row, spec, params, declaration, supplied)
    receipt = {
        **static,
        "panel_sha256": content_hash(canonical_panel),
        "panel_timestamps_sha256": content_hash(list(timestamps)),
        "scores_sha256": content_hash(
            dict(zip(instruments, scores, strict=True))
        ),
        "expected_alpha_sha256": content_hash(
            dict(zip(instruments, alpha, strict=True))
        ),
        "covariance_sha256": content_hash(
            [list(row) for row in covariance_rows]
        ),
        "as_of_utc_ns": as_of,
        "decision_utc_ns": decision,
        "alpha_calibration": (
            calibration.receipt_fields() if calibration is not None else None
        ),
        "alpha_uncertainty": uncertainty,
    }
    return RegisteredForecast(
        instruments=instruments,
        scores=scores,
        expected_alpha=alpha,
        covariance=covariance_rows,
        as_of_utc_ns=as_of,
        decision_utc_ns=decision,
        receipt=receipt,
        panel=tuple(
            (name, tuple(canonical_panel[name])) for name in instruments
        ),
        panel_timestamps_ns=timestamps,
        verified_panel=panel,
        alpha_calibration=calibration,
    )


def build_registered_xs_forecast(
    registry: ExperimentRegistry,
    experiment_id: str,
    panel: VerifiedFeaturePanel,
    *,
    decision_utc_ns: int,
) -> RegisteredForecast:
    """Build a forecast using the registered fixed score scale."""
    return _build_forecast(
        registry,
        experiment_id,
        panel,
        decision_utc_ns=decision_utc_ns,
        calibration=None,
    )


def build_calibrated_xs_forecast(
    registry: ExperimentRegistry,
    experiment_id: str,
    panel: VerifiedFeaturePanel,
    *,
    decision_utc_ns: int,
    calibration: WalkForwardAlphaCalibration,
) -> RegisteredForecast:
    """Build a forecast from a frozen, dataset-bound calibration window."""
    if not isinstance(calibration, WalkForwardAlphaCalibration):
        raise ValueError("calibration must be WalkForwardAlphaCalibration")
    if calibration.verified_panel_digest != panel.digest():
        raise ValueError("calibration verified panel mismatch")
    return _build_forecast(
        registry,
        experiment_id,
        panel,
        decision_utc_ns=decision_utc_ns,
        calibration=calibration,
    )


def _revalidate_forecast(
    registry: ExperimentRegistry,
    forecast: RegisteredForecast,
    expected_forecast_receipt_sha256: str,
) -> None:
    if not isinstance(forecast, RegisteredForecast):
        raise ValueError("forecast must be a RegisteredForecast")
    if (
        not isinstance(expected_forecast_receipt_sha256, str)
        or len(expected_forecast_receipt_sha256) != 64
        or any(
            character not in "0123456789abcdef"
            for character in expected_forecast_receipt_sha256
        )
    ):
        raise ValueError("expected forecast receipt digest must be SHA-256")
    if content_hash(forecast.receipt) != expected_forecast_receipt_sha256:
        raise ValueError("trusted forecast receipt digest mismatch")
    if content_hash(forecast.receipt) != forecast._receipt_sha256:
        raise ValueError("forecast receipt digest mismatch")
    receipt = forecast.receipt
    row = _registered_record(registry, receipt["experiment_id"])
    spec, params, declaration = _strategy_declaration(row)
    supplied = _dataset_binding(
        row, forecast.verified_panel, lookback=params["lookback"]
    )
    for name, value in supplied.items():
        if receipt.get(name) != value:
            raise ValueError(f"forecast receipt {name} binding mismatch")
    expected_static = _static_receipt(row, spec, params, declaration, supplied)
    for name, value in expected_static.items():
        if receipt[name] != value:
            raise ValueError(f"forecast receipt {name} is stale or mismatched")
    if (
        receipt["as_of_utc_ns"] != forecast.as_of_utc_ns
        or receipt["decision_utc_ns"] != forecast.decision_utc_ns
    ):
        raise ValueError("forecast receipt timestamps are mismatched")
    if (
        forecast.decision_utc_ns - forecast.as_of_utc_ns
        > declaration["max_age_ns"]
    ):
        raise ValueError("stale forecast exceeds registered max_age_ns")
    canonical_panel = {name: list(values) for name, values in forecast.panel}
    if receipt["panel_sha256"] != content_hash(canonical_panel):
        raise ValueError("forecast receipt panel_sha256 digest mismatch")
    if receipt["panel_timestamps_sha256"] != content_hash(
        list(forecast.panel_timestamps_ns)
    ):
        raise ValueError("forecast receipt panel timestamps digest mismatch")
    if forecast.as_of_utc_ns != forecast.panel_timestamps_ns[-1]:
        raise ValueError("forecast observation time does not match its panel")
    latest = xs_scores(canonical_panel, lookback=params["lookback"])[-1]
    expected_scores = tuple(
        float(latest[name]) for name in forecast.instruments
    )
    if forecast.scores != expected_scores:
        raise ValueError("forecast scores do not match panel evidence")
    if forecast.alpha_calibration is None:
        expected_alpha = _expected_alphas(
            expected_scores, float(declaration["alpha_per_score"])
        )
        expected_uncertainty = None
        expected_calibration = None
    else:
        expected_alpha = forecast.alpha_calibration.expected_alpha(
            expected_scores
        )
        expected_uncertainty = forecast.alpha_calibration.uncertainty(
            forecast.instruments, expected_scores
        )
        expected_calibration = forecast.alpha_calibration.receipt_fields()
    if forecast.expected_alpha != expected_alpha:
        raise ValueError(
            "forecast alpha does not match registered score calibration"
        )
    if receipt["alpha_uncertainty"] != expected_uncertainty:
        raise ValueError("forecast alpha uncertainty receipt mismatch")
    if receipt["alpha_calibration"] != expected_calibration:
        raise ValueError("forecast calibration receipt mismatch")
    covariance_window = declaration["covariance_window"]
    expected_size = len(forecast.panel_timestamps_ns)
    if covariance_window > expected_size - 1:
        raise ValueError("covariance_window exceeds available panel returns")
    matrix = [
        [
            canonical_panel[name][index] / canonical_panel[name][index - 1]
            - 1.0
            for name in forecast.instruments
        ]
        for index in range(expected_size - covariance_window, expected_size)
    ]
    expected_covariance = estimate_covariance(
        matrix, shrinkage=float(declaration["covariance_shrinkage"])
    )
    covariance_rows = tuple(
        tuple(float(value) for value in row_values)
        for row_values in expected_covariance.tolist()
    )
    if forecast.covariance != covariance_rows:
        raise ValueError("forecast covariance does not match panel evidence")
    digests = {
        "scores_sha256": forecast.scores_by_instrument(),
        "expected_alpha_sha256": forecast.alpha_by_instrument(),
        "covariance_sha256": [
            list(row_values) for row_values in forecast.covariance
        ],
    }
    for name, value in digests.items():
        if receipt[name] != content_hash(value):
            raise ValueError(f"forecast receipt {name} digest mismatch")


def _sector_exposures(
    instruments: tuple[str, ...],
    sectors: Mapping[str, str],
    values: Mapping[str, Decimal],
    capital: Decimal,
) -> tuple[tuple[str, Decimal], ...]:
    totals: dict[str, Decimal] = {}
    for name in instruments:
        sector = sectors[name]
        totals[sector] = totals.get(sector, _ZERO) + values[name]
    return tuple(
        (sector, totals[sector] / capital) for sector in sorted(totals)
    )


def _is_binding(left: Decimal, right: Decimal) -> bool:
    return abs(left - right) <= _BINDING_TOLERANCE


def optimize_registered_forecast(
    forecast: RegisteredForecast,
    *,
    registry: ExperimentRegistry,
    expected_forecast_receipt_sha256: str,
    inputs: PortfolioInputSnapshot,
) -> SignalPortfolioPlan:
    """Optimize only against a complete evidence-bound input snapshot.

    ``expected_forecast_receipt_sha256`` must be retained independently from
    the trusted forecast build boundary. The snapshot rebinds that forecast to
    its admitted dataset and all exact market, account and policy inputs.
    """
    _revalidate_forecast(registry, forecast, expected_forecast_receipt_sha256)
    if not isinstance(inputs, PortfolioInputSnapshot):
        raise ValueError("inputs must be a PortfolioInputSnapshot")
    inputs.verify(
        panel=forecast.verified_panel, forecast_receipt=forecast.receipt
    )
    previous_holdings = inputs.previous_holdings_map()
    capital = inputs.capital
    reference_prices = inputs.reference_prices_map()
    liquidity_estimates = inputs.liquidity_map()
    sectors = inputs.sectors_map()
    constraints = inputs.constraints()
    instruments = forecast.instruments
    previous = _exact_keys(previous_holdings, instruments, "previous_holdings")
    prices = _exact_keys(reference_prices, instruments, "reference_prices")
    liquidity = _exact_keys(
        liquidity_estimates, instruments, "liquidity_estimates"
    )
    sector_map = _exact_keys(sectors, instruments, "sectors")
    name_limits = _exact_keys(
        constraints.name_weight_limits, instruments, "name_weight_limits"
    )
    capital_value = _decimal(capital, "capital")
    if capital_value <= 0:
        raise ValueError("capital must be positive")
    clean_previous: dict[str, int] = {}
    clean_prices: dict[str, Decimal] = {}
    clean_names: dict[str, Decimal] = {}
    clean_sectors: dict[str, str] = {}
    clean_liquidity_caps: dict[str, Decimal] = {}
    for name in instruments:
        quantity = previous[name]
        if (
            isinstance(quantity, bool)
            or not isinstance(quantity, int)
            or quantity < 0
        ):
            raise ValueError("previous holdings must be non-negative integers")
        clean_previous[name] = quantity
        price = _decimal(prices[name], f"reference_prices[{name}]")
        if price <= 0:
            raise ValueError("reference prices must be positive")
        clean_prices[name] = price
        limit = _decimal(name_limits[name], f"name_weight_limits[{name}]")
        if not _ZERO <= limit <= _ONE:
            raise ValueError("name weight limits must be within [0, 1]")
        clean_names[name] = limit
        sector = sector_map[name]
        if not isinstance(sector, str) or not sector.strip():
            raise ValueError("sectors must contain non-empty strings")
        clean_sectors[name] = sector
        estimate = liquidity[name]
        if not isinstance(estimate, LiquidityEstimate):
            raise ValueError(
                "liquidity estimates must be LiquidityEstimate values"
            )
        if estimate.as_of_utc_ns > forecast.decision_utc_ns:
            raise ValueError("liquidity estimate occurs after the decision")
        max_age = forecast.receipt["forecast_declaration"]["max_age_ns"]
        if forecast.decision_utc_ns - estimate.as_of_utc_ns > max_age:
            raise ValueError(
                "stale liquidity estimate exceeds registered max_age_ns"
            )
    sector_names = set(clean_sectors.values())
    if set(constraints.sector_weight_limits) != sector_names:
        raise ValueError(
            "sector_weight_limits must cover exactly the declared sectors"
        )
    clean_sector_limits: dict[str, Decimal] = {}
    for sector in sorted(sector_names):
        limit = _decimal(
            constraints.sector_weight_limits[sector],
            f"sector_weight_limits[{sector}]",
        )
        if not _ZERO <= limit <= _ONE:
            raise ValueError("sector weight limits must be within [0, 1]")
        clean_sector_limits[sector] = limit
    decimal_inputs = [
        capital_value,
        constraints.turnover_budget,
        *clean_prices.values(),
        *clean_names.values(),
        *(
            value
            for name in instruments
            for value in (
                liquidity[name].average_daily_value,
                liquidity[name].participation_limit,
            )
        ),
        *clean_sector_limits.values(),
    ]
    precision = 80 + sum(
        len(value.as_tuple().digits) + abs(value.as_tuple().exponent)
        for value in decimal_inputs
    )
    with localcontext() as context:
        context.prec = precision
        context.rounding = ROUND_HALF_EVEN
        clean_liquidity_values = {
            name: (
                liquidity[name].average_daily_value
                * liquidity[name].participation_limit
            )
            for name in instruments
        }
        clean_liquidity_caps = {
            name: clean_liquidity_values[name] / capital_value
            for name in instruments
        }
        clean_name_value_caps = {
            name: capital_value * clean_names[name] for name in instruments
        }
        effective_value_caps = {
            name: min(clean_name_value_caps[name], clean_liquidity_values[name])
            for name in instruments
        }
        previous_values = {
            name: clean_prices[name] * clean_previous[name]
            for name in instruments
        }
        previous_total = sum(previous_values.values(), _ZERO)
        if previous_total > capital_value:
            raise ValueError("previous holdings exceed declared capital")
        previous_cash = capital_value - previous_total
        if previous_cash != inputs.cash:
            raise ValueError("portfolio snapshot account cash mismatch")
        integration_receipt = {
            "schema_version": 1,
            "portfolio_input_snapshot": inputs.as_dict(),
            "portfolio_input_sha256": inputs.digest(),
            "forecast_receipt": dict(forecast.receipt),
            "strategy_id": forecast.receipt["strategy_id"],
            "strategy_spec": dict(forecast.receipt["strategy_spec"]),
            "strategy_spec_sha256": forecast.receipt["strategy_spec_sha256"],
            **{
                name: forecast.receipt[name] for name in sorted(_DATASET_FIELDS)
            },
            "capital": str(capital_value),
            "previous_cash": str(previous_cash),
            "previous_holdings": {
                name: clean_previous[name] for name in instruments
            },
            "previous_values": {
                name: str(previous_values[name]) for name in instruments
            },
            "reference_prices": {
                name: str(clean_prices[name]) for name in instruments
            },
            "liquidity_estimates": {
                name: {
                    "average_daily_value": str(
                        liquidity[name].average_daily_value
                    ),
                    "participation_limit": str(
                        liquidity[name].participation_limit
                    ),
                    "as_of_utc_ns": liquidity[name].as_of_utc_ns,
                }
                for name in instruments
            },
            "sectors": {name: clean_sectors[name] for name in instruments},
            "constraints": {
                "name_weight_limits": {
                    name: str(clean_names[name]) for name in instruments
                },
                "sector_weight_limits": {
                    name: str(clean_sector_limits[name])
                    for name in sorted(clean_sector_limits)
                },
                "turnover_budget": str(constraints.turnover_budget),
                "max_volatility": constraints.max_volatility,
                "risk_aversion": constraints.risk_aversion,
                "max_iterations": constraints.max_iterations,
                "tolerance": constraints.tolerance,
            },
            "rounding_policy": (
                "continuous_weight_quantum_1e-12_then_"
                "floor_then_deterministic_one_quantity_turnover_repair_v2"
            ),
            "continuous_weight_quantum": str(_CONTINUOUS_WEIGHT_QUANTUM),
            "residual_cash_policy": "retain_nonnegative_uninvested_cash",
        }
        content_hash(integration_receipt)
        effective_caps = {
            name: min(clean_names[name], clean_liquidity_caps[name])
            for name in instruments
        }
        previous_weights = [
            float(previous_values[name] / capital_value) for name in instruments
        ]
        result = constrained_mean_variance(
            forecast.expected_alpha,
            forecast.covariance,
            upper_bounds=[float(effective_caps[name]) for name in instruments],
            sectors=[clean_sectors[name] for name in instruments],
            sector_limits={
                sector: float(clean_sector_limits[sector])
                for sector in sector_names
            },
            previous_weights=previous_weights,
            turnover_limit=float(constraints.turnover_budget),
            max_volatility=constraints.max_volatility,
            risk_aversion=constraints.risk_aversion,
            max_iterations=constraints.max_iterations,
            tolerance=constraints.tolerance,
        )
        numerical_tolerance = Decimal(
            str(max(1e-10, constraints.tolerance * 100.0))
        )
        continuous_weights: dict[str, Decimal] = {}
        for index, name in enumerate(instruments):
            value = Decimal(str(float(result.weights[index]))).quantize(
                _CONTINUOUS_WEIGHT_QUANTUM, rounding=ROUND_HALF_EVEN
            )
            if -numerical_tolerance <= value < 0:
                value = _ZERO
            cap = effective_caps[name]
            if cap < value <= cap + numerical_tolerance:
                value = cap
            if value < 0 or value > cap:
                raise ArithmeticError(
                    "continuous weights violate name or liquidity limits"
                )
            continuous_weights[name] = value
        continuous_values = {
            name: capital_value * continuous_weights[name]
            for name in instruments
        }
        continuous_exposures = _sector_exposures(
            instruments, clean_sectors, continuous_values, capital_value
        )
        continuous_traded_value = sum(
            (
                abs(continuous_values[name] - previous_values[name])
                for name in instruments
            ),
            _ZERO,
        )
        continuous_turnover = continuous_traded_value / capital_value
        if continuous_turnover > (
            constraints.turnover_budget + numerical_tolerance
        ):
            raise ArithmeticError(
                "continuous weights exceed the turnover budget"
            )
        for sector, exposure in continuous_exposures:
            if exposure > clean_sector_limits[sector] + numerical_tolerance:
                raise ArithmeticError(
                    "continuous weights violate a sector limit"
                )
        quantities = {
            name: min(
                int(continuous_values[name] // clean_prices[name]),
                int(effective_value_caps[name] // clean_prices[name]),
            )
            for name in instruments
        }
        floor_quantities = dict(quantities)

        def turnover_for(values: Mapping[str, Decimal]) -> Decimal:
            traded = sum(
                (
                    abs(values[name] - previous_values[name])
                    for name in instruments
                ),
                _ZERO,
            )
            return traded / capital_value

        initial_values = {
            name: clean_prices[name] * quantities[name] for name in instruments
        }
        if turnover_for(initial_values) > constraints.turnover_budget:
            for name in instruments:
                quantity = quantities[name]
                previous_quantity = clean_previous[name]
                if quantity >= previous_quantity:
                    continue
                candidate_quantity = quantity + 1
                candidate_quantities = dict(quantities)
                candidate_quantities[name] = candidate_quantity
                candidate_values = {
                    item: clean_prices[item] * candidate_quantities[item]
                    for item in instruments
                }
                if sum(candidate_values.values(), _ZERO) > capital_value:
                    continue
                if candidate_values[name] > effective_value_caps[name]:
                    continue
                candidate_exposures = _sector_exposures(
                    instruments, clean_sectors, candidate_values, capital_value
                )
                if any(
                    exposure > clean_sector_limits[sector]
                    for sector, exposure in candidate_exposures
                ):
                    continue
                if turnover_for(candidate_values) >= turnover_for(
                    initial_values
                ):
                    continue
                quantities = candidate_quantities
                initial_values = candidate_values
                if turnover_for(initial_values) <= constraints.turnover_budget:
                    break
        target_values = {
            name: clean_prices[name] * quantities[name] for name in instruments
        }
        invested = sum(target_values.values(), _ZERO)
        residual_cash = capital_value - invested
        if residual_cash < 0:
            raise ArithmeticError("rounded targets over-allocate capital")
        target_weights = {
            name: target_values[name] / capital_value for name in instruments
        }
        for name in instruments:
            if target_values[name] > effective_value_caps[name]:
                raise ArithmeticError(
                    "rounded target values violate exact name or liquidity limits"
                )
            if target_weights[name] > effective_caps[name]:
                raise ArithmeticError(
                    "rounded targets violate name or liquidity limits"
                )
        previous_exposures = _sector_exposures(
            instruments, clean_sectors, previous_values, capital_value
        )
        target_exposures = _sector_exposures(
            instruments, clean_sectors, target_values, capital_value
        )
        for sector, exposure in target_exposures:
            if exposure > clean_sector_limits[sector]:
                raise ArithmeticError("rounded targets violate a sector limit")
        traded_value = sum(
            (
                abs(target_values[name] - previous_values[name])
                for name in instruments
            ),
            _ZERO,
        )
        turnover = traded_value / capital_value
        if turnover > constraints.turnover_budget:
            raise ArithmeticError(
                "rounded targets exceed turnover budget; no relaxation applied"
            )
        actual_vector = [float(target_weights[name]) for name in instruments]
        actual_expected_alpha = math.fsum(
            weight * forecast.expected_alpha[index]
            for index, weight in enumerate(actual_vector)
        )
        if not math.isfinite(actual_expected_alpha):
            raise ArithmeticError(
                "rounded targets have non-finite expected alpha"
            )
        variance = 0.0
        for row_index, row_values in enumerate(forecast.covariance):
            for column_index, covariance in enumerate(row_values):
                variance += (
                    actual_vector[row_index]
                    * covariance
                    * actual_vector[column_index]
                )
        if variance < -1e-12 or not math.isfinite(variance):
            raise ArithmeticError(
                "rounded targets have invalid covariance risk"
            )
        volatility = math.sqrt(max(variance, 0.0))
        if volatility > constraints.max_volatility:
            raise ArithmeticError("rounded targets exceed the volatility limit")
        portfolio_bindings: list[str] = []
        if _is_binding(continuous_turnover, constraints.turnover_budget):
            portfolio_bindings.append("turnover_budget")
        if math.isclose(
            float(result.volatility),
            constraints.max_volatility,
            rel_tol=0.0,
            abs_tol=1e-8,
        ):
            portfolio_bindings.append("volatility_limit")
        for sector, exposure in continuous_exposures:
            if _is_binding(exposure, clean_sector_limits[sector]):
                portfolio_bindings.append(f"sector_limit:{sector}")
        if _is_binding(turnover, constraints.turnover_budget):
            portfolio_bindings.append("turnover_budget")
        if math.isclose(
            volatility,
            constraints.max_volatility,
            rel_tol=0.0,
            abs_tol=1e-8,
        ):
            portfolio_bindings.append("volatility_limit")
        for sector, exposure in target_exposures:
            if _is_binding(exposure, clean_sector_limits[sector]):
                portfolio_bindings.append(f"sector_limit:{sector}")
        portfolio_bindings = list(dict.fromkeys(portfolio_bindings))
        positions: list[PositionTarget] = []
        for index, name in enumerate(instruments):
            bindings: list[str] = []
            if clean_names[name] <= clean_liquidity_caps[name] and _is_binding(
                continuous_weights[name], clean_names[name]
            ):
                bindings.append("name_limit")
            if clean_liquidity_caps[name] <= clean_names[name] and _is_binding(
                continuous_weights[name], clean_liquidity_caps[name]
            ):
                bindings.append("liquidity_limit")
            if clean_names[name] <= clean_liquidity_caps[name] and _is_binding(
                target_weights[name], clean_names[name]
            ):
                bindings.append("name_limit")
            if clean_liquidity_caps[name] <= clean_names[name] and _is_binding(
                target_weights[name], clean_liquidity_caps[name]
            ):
                bindings.append("liquidity_limit")
            sector_exposure = dict(continuous_exposures)[clean_sectors[name]]
            if _is_binding(
                sector_exposure, clean_sector_limits[clean_sectors[name]]
            ):
                bindings.append(f"sector_limit:{clean_sectors[name]}")
            target_sector_exposure = dict(target_exposures)[clean_sectors[name]]
            if _is_binding(
                target_sector_exposure,
                clean_sector_limits[clean_sectors[name]],
            ):
                bindings.append(f"sector_limit:{clean_sectors[name]}")
            bindings.extend(
                binding
                for binding in portfolio_bindings
                if not binding.startswith("sector_limit:")
            )
            positions.append(
                PositionTarget(
                    instrument_id=name,
                    sector=clean_sectors[name],
                    score=forecast.scores[index],
                    expected_alpha=forecast.expected_alpha[index],
                    previous_quantity=clean_previous[name],
                    quantity=quantities[name],
                    continuous_weight=continuous_weights[name],
                    continuous_value=continuous_values[name],
                    weight=target_weights[name],
                    target_value=target_values[name],
                    rounding_value_delta=continuous_values[name]
                    - target_values[name],
                    rounding_adjustment=quantities[name]
                    - floor_quantities[name],
                    name_limit=clean_names[name],
                    liquidity_limit=clean_liquidity_caps[name],
                    binding_constraints=tuple(dict.fromkeys(bindings)),
                )
            )
        return SignalPortfolioPlan(
            forecast=forecast,
            integration_receipt=integration_receipt,
            positions=tuple(positions),
            capital=capital_value,
            previous_cash=previous_cash,
            residual_cash=residual_cash,
            turnover=turnover,
            continuous_turnover=continuous_turnover,
            expected_alpha=actual_expected_alpha,
            continuous_expected_alpha=float(result.expected_return),
            volatility=volatility,
            continuous_volatility=float(result.volatility),
            objective_value=float(result.objective_value),
            iterations=int(result.iterations),
            previous_sector_exposures=previous_exposures,
            continuous_sector_exposures=continuous_exposures,
            target_sector_exposures=target_exposures,
            portfolio_binding_constraints=tuple(portfolio_bindings),
        )


def build_signal_portfolio(
    registry: ExperimentRegistry,
    experiment_id: str,
    panel: VerifiedFeaturePanel,
    *,
    decision_utc_ns: int,
    inputs: PortfolioInputSnapshot,
) -> SignalPortfolioPlan:
    """Run the verified dataset-to-exact-paper-target decision path."""
    forecast = build_registered_xs_forecast(
        registry,
        experiment_id,
        panel,
        decision_utc_ns=decision_utc_ns,
    )
    return optimize_registered_forecast(
        forecast,
        registry=registry,
        expected_forecast_receipt_sha256=forecast.receipt_digest(),
        inputs=inputs,
    )
