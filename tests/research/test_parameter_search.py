"""Registered grid-search tests: accounting, registration and falsifiers."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from nirnay.research.alpha_search import AlphaCosts
from nirnay.research.experiments import (
    ExperimentError,
    ExperimentRegistry,
    build_acceptance_criteria,
    build_search_space,
    calendar_binding,
    content_hash,
    holdout_key,
)
from nirnay.research.experiments.parameter_search import (
    generate_configs,
    grid_search,
)
from nirnay.research.experiments.reproducibility import assert_report_hash

DATASET_ID = "fixture:grid-search"
DATASET_VERSION = DATASET_ID + ":" + "b" * 16


def _configs(count: int = 4) -> list[dict]:
    return [
        {"family": "momentum", "lookback": value, "threshold_bps": 0.0}
        for value in range(3, 3 + count)
    ]


def _registered(count: int = 4) -> dict:
    configs = _configs(count)
    validation = {"start_index": 253, "end_index": 336}
    holdout = {"start_index": 337, "end_index": 420}
    costs = asdict(AlphaCosts())
    lineage = {
        "data_sha256": "a" * 64,
        "input_sha256": "b" * 64,
        "code_digest": "c" * 64,
        "config_digest": "d" * 64,
        "source_event_hashes": ["e" * 64],
        "source_frame_hashes": ["f" * 64],
        "listing_source_hashes": ["1" * 64],
        "corporate_action_source_hashes": [],
    }
    return {
        "experiment_id": "GRID-0001",
        "hypothesis": "Declared grid screen; not an alpha assertion.",
        "economic_rationale": "Trend persistence is hypothesized but not established.",
        "dataset_ref": "fixture:nse-cash",
        "dataset_manifest_sha256": "9" * 64,
        "dataset_point_in_time": True,
        "code_revision": "test-revision",
        "config": {},
        "status": "registered",
        "registered_at_utc": "2026-11-12T00:00:00Z",
        "falsification_rule": "Reject unless every declared config has an outcome.",
        "dataset_id": DATASET_ID,
        "dataset_origin": "SYNTHETIC",
        "dataset_version": DATASET_VERSION,
        "dataset_lineage": lineage,
        "universe_id": "fixture-universe",
        "feature_version": "features.v1",
        "strategy_code_hash": "7" * 64,
        "search_space": build_search_space(
            "momentum", configs, train_period={"start_index": 1, "end_index": 252}
        ),
        "attempted_configs": [],
        "validation_period": validation,
        "holdout_period": holdout,
        "holdout_key": holdout_key(
            DATASET_VERSION, "fixture-universe", "features.v1", validation, holdout
        ),
        "cost_model": {"assumptions": costs, "cost_model_sha256": content_hash(costs)},
        "execution_assumptions": {
            "execution_latency_model": "not_modelled",
            "queue_model": "not_modelled",
        },
        "bar_kind": "minute",
        "bar_interval_ns": 60_000_000_000,
        "bar_timezone": "UTC",
        "bar_anchor": "bar_close",
        "timestamp_semantics": "bar_close",
        **calendar_binding("synthetic:fixed-1m-v1"),
        "session_definition": "Synthetic continuous one-minute bars; no exchange session",
        "annualization_basis": "synthetic_declared",
        "periods_per_year": 525_600.0,
        "point_in_time_basis": "chronological_only",
        "acceptance_criteria": build_acceptance_criteria(
            require_statistical_significance=False
        ),
    }


def _spec() -> dict:
    return {"family": ["momentum"], "lookback": [3, 4, 5, 6], "threshold_bps": [0.0]}


def _evaluate(config: dict) -> dict:
    lookback = config["lookback"]
    series = [0.001 * (((index + lookback) % 3) - 1) for index in range(24)]
    return {
        "validation_net_mean": float(lookback) / 100.0,
        "validation_p_value": 0.01,
        "validation_return_series": series,
        "status": "screened",
    }


def _holdout_evaluate(config: dict) -> dict:
    return {
        "holdout_net_mean": -0.001,
        "holdout_sharpe": 0.5,
        "holdout_p_value": 0.5,
        "holdout_observations": 10,
    }


def test_generate_configs_is_deterministic_and_refuses_empty_axes():
    first = generate_configs({"b": [1, 2], "a": ["x", "y"]})
    assert first == [{"a": "x", "b": 1}, {"a": "x", "b": 2}, {"a": "y", "b": 1}, {"a": "y", "b": 2}]
    with pytest.raises(ExperimentError, match="non-empty sequence"):
        generate_configs({"a": []})


@pytest.mark.market_shaped_fixture
def test_grid_search_persists_all_attempts_including_losers(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    report, receipt = grid_search(
        _spec(), _evaluate, registry, "GRID-0001", evaluate_holdout=_holdout_evaluate
    )
    assert receipt.status == "rejected"
    assert report["candidate_family_size"] == 4
    assert_report_hash(report)
    stored = registry.record("GRID-0001")
    attempts = stored.body["attempted_configs"]
    assert len(attempts) == 4
    assert {attempt["outcome"]["validation_net_mean"] for attempt in attempts} == {
        0.03,
        0.04,
        0.05,
        0.06,
    }
    assert stored.body["validation"]["claim_boundary"] == (
        "research_screening_only_not_alpha_certification"
    )
    assert registry.verify_integrity()["record_count"] == 2


def test_unregistered_search_refuses_before_evaluation(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    calls: list[dict] = []
    with pytest.raises(ExperimentError, match="not registered"):
        grid_search(_spec(), calls.append, registry, "GRID-9999")
    assert calls == []


@pytest.mark.market_shaped_fixture
def test_out_of_space_config_is_refused_before_evaluation(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    spec = _spec()
    spec["lookback"] = [3, 4, 5, 999]
    calls: list[dict] = []
    with pytest.raises(ExperimentError, match="outside the registered search space"):
        grid_search(spec, calls.append, registry, "GRID-0001")
    assert calls == []


@pytest.mark.market_shaped_fixture
def test_count_mismatch_is_refused_before_evaluation(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    spec = _spec()
    spec["lookback"] = [3, 4, 5]
    calls: list[dict] = []
    with pytest.raises(ExperimentError, match="expected_trials"):
        grid_search(spec, calls.append, registry, "GRID-0001")
    assert calls == []


@pytest.mark.market_shaped_fixture
def test_nonfinite_evaluator_outcome_is_refused(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())

    def bad_evaluate(config: dict) -> dict:
        return {"validation_net_mean": float("nan")}

    with pytest.raises(ExperimentError, match="non-canonical outcome"):
        grid_search(
            _spec(),
            bad_evaluate,
            registry,
            "GRID-0001",
            evaluate_holdout=_holdout_evaluate,
        )
    assert registry.record("GRID-0001").status == "registered"


@pytest.fixture
def _grid_calendar(monkeypatch):
    monkeypatch.setitem(
        globals(),
        "calendar_binding",
        lambda calendar_id: {
            "calendar_id": calendar_id,
            "calendar_source": "checked_in_fixture",
            "calendar_timezone": "UTC",
            "calendar_sha256": "a" * 64,
        },
    )


def test_grid_search_enforces_criteria_and_consumes_holdout_once(tmp_path, _grid_calendar):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered())
    holdout_calls: list[dict] = []

    def holdout(config: dict) -> dict:
        holdout_calls.append(config)
        return {
            "holdout_net_mean": 0.002,
            "holdout_sharpe": 1.0,
            "holdout_p_value": 0.01,
            "holdout_observations": 10,
        }

    report, receipt = grid_search(
        _spec(), _evaluate, registry, "GRID-0001", evaluate_holdout=holdout
    )
    assert receipt.status == "completed"
    assert len(holdout_calls) == 1
    assert holdout_calls[0]["lookback"] == 6
    stored = registry.record("GRID-0001")
    assert stored.body["result"]["acceptance_evaluation"]["passed"] is True
    selected = [
        attempt for attempt in stored.body["attempted_configs"]
        if attempt["outcome"]["selected"]
    ]
    assert len(selected) == 1
    assert selected[0]["outcome"]["holdout_net_mean"] == 0.002
    assert report["selected"]["lookback"] == 6
    assert registry.holdout_evaluation(stored.body["holdout_key"]) is not None
    with pytest.raises(ExperimentError, match="already terminal"):
        grid_search(
            _spec(), _evaluate, registry, "GRID-0001", evaluate_holdout=holdout
        )


def test_grid_search_refuses_without_criteria_or_holdout_evaluator(
    tmp_path, _grid_calendar
):
    calls: list[dict] = []

    def evaluate(config: dict) -> dict:
        calls.append(config)
        return _evaluate(config)

    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    record.pop("acceptance_criteria")
    registry.register(record)
    with pytest.raises(ExperimentError, match="acceptance_criteria are required"):
        grid_search(
            _spec(), evaluate, registry, "GRID-0001", evaluate_holdout=_holdout_evaluate
        )
    assert calls == []
    assert registry.holdout_evaluation(record["holdout_key"]) is None

    second = ExperimentRegistry(tmp_path / "second.sqlite3")
    second_record = _registered()
    second.register(second_record)
    with pytest.raises(ExperimentError, match="requires an evaluate_holdout"):
        grid_search(_spec(), evaluate, second, "GRID-0001")
    assert calls == []
    assert second.holdout_evaluation(second_record["holdout_key"]) is None


def test_grid_search_rejects_holdout_keys_in_validation(tmp_path, _grid_calendar):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    registry.register(record)

    def leaking_evaluate(config: dict) -> dict:
        outcome = _evaluate(config)
        outcome["holdout_net_mean"] = 1.0
        return outcome

    with pytest.raises(ExperimentError, match="holdout keys"):
        grid_search(
            _spec(),
            leaking_evaluate,
            registry,
            "GRID-0001",
            evaluate_holdout=_holdout_evaluate,
        )
    assert registry.record("GRID-0001").status == "registered"
    assert registry.holdout_evaluation(record["holdout_key"]) is None


def test_grid_search_impossible_sharpe_criterion_rejects(tmp_path, _grid_calendar):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    record["acceptance_criteria"] = build_acceptance_criteria(
        minimum_holdout_sharpe=999.0,
        require_statistical_significance=False,
    )
    registry.register(record)
    _, receipt = grid_search(
        _spec(),
        _evaluate,
        registry,
        "GRID-0001",
        evaluate_holdout=lambda config: {
            "holdout_net_mean": 0.002,
            "holdout_sharpe": 1.0,
            "holdout_p_value": 0.01,
        },
    )
    assert receipt.status == "rejected"
    evaluation = registry.record("GRID-0001").body["result"]["acceptance_evaluation"]
    assert evaluation["passed"] is False
    assert evaluation["checks"]["holdout_sharpe"] is False
    assert registry.verify_integrity()["record_count"] == 2
