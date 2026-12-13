"""Registered, deterministic grid search over a declared configuration space.

No evaluation occurs before a registered, still-open experiment with
declared acceptance criteria is verified. Validation outcomes select one
configuration; the sealed holdout is evaluated exactly once through the
registry consumption gate, and terminal status derives from the declared
acceptance evaluation, matching the alpha-search adapter contract.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from nirnay.research.experiments.schema import (
    ExperimentError,
    content_hash,
    diagnostic_acceptance_metrics,
    evaluate_acceptance_criteria,
    make_attempt,
)
from nirnay.research.experiments.store import ExperimentRegistry
from nirnay.research.multiple_testing import holm_adjust

CLAIM_BOUNDARY = "research_screening_only_not_alpha_certification"


def generate_configs(spec: Mapping[str, Sequence[Any]]) -> list[dict[str, Any]]:
    """Enumerate the Cartesian product of a declared parameter grid."""
    if not isinstance(spec, Mapping) or not spec:
        raise ExperimentError("parameter specification must be a non-empty object")
    keys = sorted(spec)
    for key in keys:
        axis = spec[key]
        if not isinstance(key, str) or not key:
            raise ExperimentError("parameter names must be non-empty strings")
        if isinstance(axis, (str, bytes)) or not isinstance(axis, Sequence) or not len(axis):
            raise ExperimentError("each search axis must be a non-empty sequence")
    return [
        dict(zip(keys, values, strict=True))
        for values in itertools.product(*(spec[key] for key in keys))
    ]


def _declared_configs(registered: dict[str, Any]) -> list[dict[str, Any]]:
    configs = registered["search_space"].get("configs")
    if not isinstance(configs, list) or not configs:
        raise ExperimentError("registered search space has no declared configurations")
    for config in configs:
        if not isinstance(config, dict):
            raise ExperimentError("declared configurations must be objects")
    return configs


def _validate_outcome(outcome: Any) -> None:
    if not isinstance(outcome, dict):
        raise ExperimentError("an evaluator must return an outcome object")
    try:
        content_hash(outcome)
    except ExperimentError as exc:
        raise ExperimentError(f"evaluator returned a non-canonical outcome: {exc}") from exc


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExperimentError(f"{field} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ExperimentError(f"{field} must be a finite number")
    return number


def _probability(value: Any, field: str) -> float:
    number = _finite_number(value, field)
    if number < 0.0 or number > 1.0:
        raise ExperimentError(f"{field} must be a probability between zero and one")
    return number


def _validate_validation_outcome(outcome: Any) -> dict[str, Any]:
    _validate_outcome(outcome)
    if any(isinstance(key, str) and key.startswith("holdout_") for key in outcome):
        raise ExperimentError("validation outcomes must not contain holdout keys")
    for field in ("validation_net_mean", "validation_p_value", "validation_return_series"):
        if field not in outcome:
            raise ExperimentError(f"validation outcome requires {field}")
    series_raw = outcome["validation_return_series"]
    if not isinstance(series_raw, (list, tuple)) or not series_raw:
        raise ExperimentError("validation_return_series must be a non-empty sequence")
    series = [
        _finite_number(value, "validation_return_series") for value in series_raw
    ]
    normalized = dict(outcome)
    normalized["validation_net_mean"] = _finite_number(
        outcome["validation_net_mean"], "validation_net_mean"
    )
    normalized["validation_p_value"] = _probability(
        outcome["validation_p_value"], "validation_p_value"
    )
    normalized["validation_return_series"] = series
    return normalized


def _validate_holdout_outcome(outcome: Any) -> dict[str, Any]:
    _validate_outcome(outcome)
    for field in ("holdout_net_mean", "holdout_sharpe", "holdout_p_value"):
        if field not in outcome:
            raise ExperimentError(f"holdout outcome requires {field}")
    normalized = dict(outcome)
    normalized["holdout_net_mean"] = _finite_number(
        outcome["holdout_net_mean"], "holdout_net_mean"
    )
    normalized["holdout_sharpe"] = _finite_number(
        outcome["holdout_sharpe"], "holdout_sharpe"
    )
    normalized["holdout_p_value"] = _probability(
        outcome["holdout_p_value"], "holdout_p_value"
    )
    if "holdout_observations" in outcome:
        observations = outcome["holdout_observations"]
        if type(observations) is not int or observations < 0:
            raise ExperimentError("holdout_observations must be a non-negative integer")
    return normalized


def build_grid_report(
    configs: Sequence[dict[str, Any]],
    attempts: Sequence[dict[str, Any]],
    *,
    search_space_sha256: str,
    diagnostics: dict[str, Any] | None = None,
    holdout_outcome: dict[str, Any] | None = None,
    selected_config: dict[str, Any] | None = None,
    passes_minimum: bool = False,
) -> dict[str, Any]:
    """Build a claim-limited report whose digest is recomputable."""
    scores: list[dict[str, Any]] = []
    selected_holm_p = None
    selected_net_mean = None
    for attempt in attempts:
        outcome = attempt["outcome"]
        selected = bool(outcome.get("selected", False))
        evaluated = selected and holdout_outcome is not None
        if selected:
            selected_holm_p = outcome.get("validation_holm_p")
            selected_net_mean = outcome.get("validation_net_mean", 0.0)
        scores.append(
            {
                "config": attempt["config"],
                "validation_net_mean": outcome.get("validation_net_mean", 0.0),
                "validation_holm_p": outcome.get("validation_holm_p"),
                "selected": selected,
                "holdout_net_mean": holdout_outcome["holdout_net_mean"]
                if evaluated and holdout_outcome is not None
                else None,
                "holdout_sharpe": holdout_outcome["holdout_sharpe"]
                if evaluated and holdout_outcome is not None
                else None,
                "holdout_observations": outcome.get("holdout_observations")
                if evaluated
                else None,
                "holdout_evaluation": "evaluated" if evaluated else "not_evaluated",
            }
        )
    report: dict[str, Any] = {
        "schema_version": 1,
        "method": "deterministic_grid_search",
        "status": "positive_holdout_screen_passed_not_alpha_certified"
        if passes_minimum
        else "rejected_or_unproven",
        "warning": "Research screening only; not alpha certification or permission to trade.",
        "claim_boundary": CLAIM_BOUNDARY,
        "search_space_sha256": search_space_sha256,
        "expected_trials": len(configs),
        "candidate_family_size": len(attempts),
        "candidate_scores": scores,
        "selected": selected_config,
        "selected_validation_net_mean": selected_net_mean,
        "selected_validation_holm_p": selected_holm_p,
        "untouched_holdout_net_mean": holdout_outcome["holdout_net_mean"]
        if holdout_outcome is not None
        else None,
        "untouched_holdout_sharpe": holdout_outcome["holdout_sharpe"]
        if holdout_outcome is not None
        else None,
        "untouched_holdout_p_value_approx": holdout_outcome["holdout_p_value"]
        if holdout_outcome is not None
        else None,
        "passes_minimum_net_expectancy": bool(passes_minimum),
        "multiple_testing_diagnostics": diagnostics if diagnostics is not None else {},
        "uses_final_holdout": False,
    }
    report["report_sha256"] = content_hash(report)
    return report


def _diagnostics(
    matrix: list[list[float]],
    selected_series: list[float],
) -> dict[str, Any]:
    from nirnay.research.validation import cscv_pbo, deflated_sharpe_ratio

    try:
        pbo: dict[str, Any] = cscv_pbo(matrix, blocks=6)
    except (TypeError, ValueError) as exc:
        pbo = {
            "status": "not_computable",
            "reason": str(exc),
            "uses_final_holdout": False,
        }
    try:
        dsr: dict[str, Any] = deflated_sharpe_ratio(selected_series, trials=len(matrix))
    except (TypeError, ValueError) as exc:
        dsr = {
            "status": "not_computable",
            "reason": str(exc),
            "trials": len(matrix),
            "uses_final_holdout": False,
        }
    return {
        "cscv_pbo": pbo,
        "deflated_sharpe_validation_only": dsr,
        "diagnostic_policy": "research-only; not a standalone deployment gate",
        "uses_final_holdout": False,
    }


def grid_search(
    spec: Mapping[str, Sequence[Any]],
    evaluate: Callable[[dict[str, Any]], dict[str, Any]],
    registry: ExperimentRegistry,
    experiment_id: str,
    *,
    evaluate_holdout: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Any]:
    """Evaluate a registered grid and append the acceptance-gated result.

    Registration, declared-criteria and membership checks happen before any
    evaluator is called. Selection uses validation outcomes only; the sealed
    holdout authority is consumed immediately before ``evaluate_holdout``
    runs on the selected configuration.
    """
    from nirnay.research.experiments.search_adapter import (
        _acceptance_criteria,
        assert_registered_for_search,
    )

    row = assert_registered_for_search(registry, experiment_id)
    registered = row.body
    criteria = _acceptance_criteria(registered)
    declared = _declared_configs(registered)
    declared_digests = {content_hash(config) for config in declared}
    configs = generate_configs(spec)
    expected = registered["search_space"]["expected_trials"]
    if len(configs) != expected:
        raise ExperimentError("generated configuration count differs from expected_trials")
    unknown = [config for config in configs if content_hash(config) not in declared_digests]
    if unknown:
        raise ExperimentError("grid contains a configuration outside the registered search space")
    if evaluate_holdout is None:
        raise ExperimentError("grid_search requires an evaluate_holdout evaluator")
    outcomes = [_validate_validation_outcome(evaluate(config)) for config in configs]
    if len(outcomes) != expected:
        raise ExperimentError("attempted configuration count differs from expected_trials")
    adjusted = holm_adjust([outcome["validation_p_value"] for outcome in outcomes])
    selected_index = min(
        range(len(configs)),
        key=lambda index: (
            -outcomes[index]["validation_net_mean"],
            content_hash(configs[index]),
        ),
    )
    for index, outcome in enumerate(outcomes):
        outcome["validation_holm_p"] = adjusted[index]
        outcome["selected"] = index == selected_index
    attempts = [
        make_attempt(config, outcomes[index]) for index, config in enumerate(configs)
    ]
    matrix = [outcome["validation_return_series"] for outcome in outcomes]
    diagnostics = _diagnostics(matrix, outcomes[selected_index]["validation_return_series"])
    diagnostics["grid_coverage"] = {
        "attempted": len(attempts),
        "expected": expected,
        "uses_final_holdout": False,
    }
    claim = registry.consume_holdout_evaluation(experiment_id)
    if claim.holdout_key != registered["holdout_key"]:
        raise ExperimentError("holdout evaluation claim differs from registration")
    holdout_outcome = _validate_holdout_outcome(evaluate_holdout(configs[selected_index]))
    selected_outcome = dict(outcomes[selected_index])
    selected_outcome.update(holdout_outcome)
    attempts[selected_index] = make_attempt(
        configs[selected_index], selected_outcome
    )
    cscv_pbo_value, dsr_probability = diagnostic_acceptance_metrics(diagnostics)
    evaluation = evaluate_acceptance_criteria(
        criteria,
        holdout_net_mean=holdout_outcome["holdout_net_mean"],
        holdout_sharpe=holdout_outcome["holdout_sharpe"],
        holdout_p_value=holdout_outcome["holdout_p_value"],
        validation_holm_p=adjusted[selected_index],
        cscv_pbo=cscv_pbo_value,
        deflated_sharpe_probability=dsr_probability,
    )
    passes_minimum = bool(
        holdout_outcome["holdout_net_mean"] > float(criteria["minimum_holdout_net_mean"])
    )
    report = build_grid_report(
        configs,
        attempts,
        search_space_sha256=registered["search_space"]["search_space_sha256"],
        diagnostics=diagnostics,
        holdout_outcome=holdout_outcome,
        selected_config=configs[selected_index],
        passes_minimum=passes_minimum,
    )
    status = "completed" if evaluation["passed"] else "rejected"
    terminal = {
        **registered,
        "status": status,
        "attempted_configs": attempts,
        "result": {
            "status": report["status"],
            "report_sha256": report["report_sha256"],
            "passes_minimum_net_expectancy": passes_minimum,
            "acceptance_evaluation": evaluation,
        },
        "validation": {
            "dataset_point_in_time": registered["dataset_point_in_time"],
            "holdout_used_for_selection": False,
            "diagnostics_use_final_holdout": False,
            "acceptance_criteria_sha256": evaluation["criteria_sha256"],
            "holdout_evaluation": "consumed_one_time",
            "claim_boundary": CLAIM_BOUNDARY,
        },
        "results": report,
        "diagnostics": diagnostics,
    }
    receipt = registry.append_result(terminal)
    return report, receipt
