"""Adapter that lets a parameter search run only after registration.

The registered record is the authority: its cost model, bar cadence, declared
annualisation, declared family and holdout geometry are checked against the
generated report before any terminal record is appended. No report is emitted
for an unregistered experiment, and no CLI argument can replace a declared
periods_per_year value.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import fields
from typing import Any

from nirnay.research.alpha_search import (
    AlphaConfig,
    AlphaCosts,
    Bar,
    search_alpha,
)
from nirnay.research.experiments.cadence import validate_bar_cadence
from nirnay.research.experiments.holdout import assert_holdout_key
from nirnay.research.experiments.schema import (
    ExperimentError,
    HoldoutReuseError,
    Receipt,
    content_hash,
    diagnostic_acceptance_metrics,
    evaluate_acceptance_criteria,
    make_attempt,
    validate_acceptance_criteria,
    validate_registered_experiment,
)
from nirnay.research.experiments.store import ExperimentRegistry, StoredRecord


def assert_registered_for_search(registry: ExperimentRegistry, experiment_id: str) -> StoredRecord:
    """Refuse searches without a prior, still-open registered record."""
    if not isinstance(experiment_id, str) or not experiment_id.strip():
        raise ExperimentError("experiment_id is required for alpha-search")
    row = registry.record(experiment_id)
    if row is None:
        raise ExperimentError(f"experiment {experiment_id} is not registered")
    if row.status != "registered":
        raise ExperimentError(f"experiment {experiment_id} is already terminal")
    validate_registered_experiment(row.body)
    assert_holdout_key(row.body)
    consumed = registry.holdout_evaluation(row.holdout_key)
    if consumed is not None:
        raise HoldoutReuseError(
            f"holdout already evaluated by {consumed.experiment_id}; "
            "sealed holdout evaluation is one-time"
        )
    return row


def _declared_costs(body: dict[str, Any], override: AlphaCosts | None) -> AlphaCosts:
    assumptions = body["cost_model"]["assumptions"]
    allowed = {field.name for field in fields(AlphaCosts)}
    unknown = set(assumptions) - allowed
    if unknown:
        raise ExperimentError(f"unsupported cost assumptions: {', '.join(sorted(unknown))}")
    declared = AlphaCosts(**assumptions)
    if override is not None and override != declared:
        raise ExperimentError("cost override differs from registered cost_model assumptions")
    return declared


def _acceptance_criteria(body: dict[str, Any]) -> dict[str, Any]:
    criteria = body.get("acceptance_criteria")
    if criteria is None:
        raise ExperimentError("registered acceptance_criteria are required for alpha search")
    validate_acceptance_criteria(criteria)
    return criteria


def _search_threshold_kwargs(body: dict[str, Any], search_kwargs: dict[str, Any]) -> dict[str, Any]:
    criteria = _acceptance_criteria(body)
    allowed = {"minimum_net_expectancy", "require_statistical_significance"}
    unknown = sorted(set(search_kwargs) - allowed)
    if unknown:
        raise ExperimentError(
            "search geometry, splits and candidate family are fixed by registration; "
            f"unsupported override: {', '.join(unknown)}"
        )
    if "minimum_net_expectancy" in search_kwargs:
        supplied = search_kwargs["minimum_net_expectancy"]
        if (
            isinstance(supplied, bool)
            or not isinstance(supplied, (int, float))
            or not math.isfinite(float(supplied))
            or float(supplied) != float(criteria["minimum_holdout_net_mean"])
        ):
            raise ExperimentError(
                "minimum_net_expectancy conflicts with registered acceptance_criteria"
            )
    if "require_statistical_significance" in search_kwargs:
        supplied = search_kwargs["require_statistical_significance"]
        if type(supplied) is not bool or supplied != criteria["require_statistical_significance"]:
            raise ExperimentError(
                "require_statistical_significance conflicts with registered acceptance_criteria"
            )
    return criteria


def _declared_family(body: dict[str, Any]) -> tuple[AlphaConfig, ...] | None:
    configs = body["search_space"].get("candidate_configs")
    if configs is None:
        return None
    if not isinstance(configs, list) or not configs:
        raise ExperimentError("candidate_configs must be a non-empty list")
    family = tuple(AlphaConfig(**config) for config in configs)
    if len(family) != len(body["search_space"]["configs"]):
        raise ExperimentError("candidate_configs differ from the declared configuration list")
    return family


def _bars_digest(bars: Sequence[Bar]) -> str:
    encoded = "\n".join(f"{bar.timestamp_ns},{float(bar.close):.17g}" for bar in bars).encode()
    return hashlib.sha256(encoded).hexdigest()


def build_terminal_record(registered: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Freeze a search report into a new terminal record (never an in-place edit)."""
    attempts = []
    selected = report["selected"]
    for score in report["candidate_scores"]:
        config = dict(score["config"])
        is_selected = config == selected
        evaluated = is_selected and score.get("holdout_evaluation", "evaluated") == "evaluated"
        outcome = {
            "validation_net_mean": score["validation_net_mean"],
            "validation_holm_p": score["validation_holm_p"],
            "holdout_net_mean": score["holdout_net_mean"] if evaluated else None,
            "holdout_sharpe": score.get("holdout_sharpe") if evaluated else None,
            "holdout_observations": score.get("holdout_observations") if evaluated else None,
            "holdout_evaluation": "evaluated" if evaluated else "not_evaluated",
            "selected": is_selected,
        }
        attempts.append(make_attempt(config, outcome))
    if len(attempts) != registered["search_space"]["expected_trials"]:
        raise ExperimentError(
            "attempted configuration count differs from the registered search space"
        )
    if report.get("candidate_family_size") != len(attempts):
        raise ExperimentError("report trial count differs from persisted attempts")
    criteria = _acceptance_criteria(registered)
    cscv_pbo, dsr_probability = diagnostic_acceptance_metrics(
        report.get("multiple_testing_diagnostics")
    )
    evaluation = evaluate_acceptance_criteria(
        criteria,
        holdout_net_mean=report.get("untouched_holdout_net_mean"),
        holdout_sharpe=report.get("untouched_holdout_sharpe"),
        holdout_p_value=report.get("untouched_holdout_p_value_approx"),
        validation_holm_p=report.get("selected_validation_holm_p"),
        cscv_pbo=cscv_pbo,
        deflated_sharpe_probability=dsr_probability,
    )
    status = "completed" if evaluation["passed"] else "rejected"
    validation = {
        "dataset_point_in_time": registered["dataset_point_in_time"],
        "holdout_used_for_selection": False,
        "diagnostics_use_final_holdout": False,
        "acceptance_criteria_sha256": evaluation["criteria_sha256"],
        "holdout_evaluation": "consumed_one_time",
        "claim_boundary": "research_screening_only_not_alpha_certification",
    }
    result = {
        "status": report["status"],
        "report_sha256": report["report_sha256"],
        "passes_minimum_net_expectancy": report["passes_minimum_net_expectancy"],
        "acceptance_evaluation": evaluation,
    }
    return {
        **registered,
        "status": status,
        "attempted_configs": attempts,
        "result": result,
        "validation": validation,
        "results": report,
        "diagnostics": report["multiple_testing_diagnostics"],
    }


def run_registered_search(
    registry: ExperimentRegistry,
    experiment_id: str,
    bars: Sequence[Bar],
    *,
    costs: AlphaCosts | None = None,
    periods_per_year: float | None = None,
    **search_kwargs: Any,
) -> tuple[dict[str, Any], Receipt]:
    """Run a bounded search only for a registered experiment and append the result.

    The registered cost model, acceptance criteria, candidate family, split
    geometry and ``periods_per_year`` are authoritative. Caller-supplied values
    may only assert equality with registration. The one-time holdout evaluation
    authority is consumed immediately before the bounded search computes the
    holdout segment, so a failed or interrupted evaluation cannot be retried
    against the same sealed holdout.
    """
    row = assert_registered_for_search(registry, experiment_id)
    body = row.body
    validate_bar_cadence(body, [bar.timestamp_ns for bar in bars])
    declared_periods = body["periods_per_year"]
    if periods_per_year is not None:
        if isinstance(periods_per_year, bool) or not isinstance(periods_per_year, (int, float)):
            raise ExperimentError("periods_per_year must be a positive finite number")
        if float(periods_per_year) != float(declared_periods):
            raise ExperimentError(
                "periods_per_year conflicts with the registered annualization basis"
            )
    expected_input = body["search_space"].get("dataset_sha256")
    if expected_input is not None and expected_input != _bars_digest(bars):
        raise ExperimentError(
            "alpha-search input digest differs from the registered dataset digest"
        )
    criteria = _search_threshold_kwargs(body, search_kwargs)
    declared_costs = _declared_costs(body, costs)
    declared_validation = body["validation_period"]
    declared_holdout = body["holdout_period"]
    if set(declared_validation) != {"start_index", "end_index"} or set(declared_holdout) != {
        "start_index",
        "end_index",
    }:
        raise ExperimentError("registered periods must use return-bar indices")
    validation_start = int(declared_validation["start_index"])
    validation_end = int(declared_validation["end_index"])
    holdout_start = int(declared_holdout["start_index"])
    holdout_end = int(declared_holdout["end_index"])
    observations = len(bars)
    expected_train_end = int(observations * 0.6)
    expected_validation_end = expected_train_end + int(observations * 0.2)
    if (
        validation_start != expected_train_end + 1
        or validation_end != expected_validation_end
        or holdout_start != expected_validation_end + 1
        or holdout_end != observations
    ):
        raise ExperimentError("registered split geometry differs from bounded search geometry")
    if (
        expected_train_end - 1 < 100
        or expected_validation_end - (expected_train_end + 1) < 30
        or observations - (expected_validation_end + 1) < 30
    ):
        raise ExperimentError("registered split sizes fall below bounded search minimums")
    evaluation_claim = registry.consume_holdout_evaluation(experiment_id)
    if evaluation_claim.holdout_key != body["holdout_key"]:
        raise ExperimentError("holdout evaluation claim differs from registration")
    report = search_alpha(
        bars,
        costs=declared_costs,
        candidates=_declared_family(body),
        periods_per_year=declared_periods,
        train_fraction=0.6,
        validation_fraction=0.2,
        minimum_net_expectancy=float(criteria["minimum_holdout_net_mean"]),
        require_statistical_significance=False,
    )
    if report["periods_per_year_for_sharpe_annualisation"] != declared_periods:
        raise ExperimentError("report annualisation differs from the registered declaration")
    splits_raw = report["splits"]
    if not isinstance(splits_raw, dict):
        raise ExperimentError("search report splits must be an object")
    splits: dict[str, Any] = splits_raw
    reported_validation: Sequence[Any] = splits[
        "validation_return_end_bar_indices_inclusive"
    ]
    reported_holdout: Sequence[Any] = splits[
        "untouched_holdout_return_end_bar_indices_inclusive"
    ]
    if reported_validation[0] != validation_start or reported_holdout[1] != holdout_end - 1:
        raise ExperimentError("generated report split geometry differs from the registration")
    terminal = build_terminal_record(body, report)
    receipt = registry.append_result(terminal)
    return report, receipt

def report_content_digest(report: dict[str, Any]) -> str:
    """Return the canonical digest of a report for external comparison."""
    body = {key: value for key, value in report.items() if key != "report_sha256"}
    return content_hash(body)
