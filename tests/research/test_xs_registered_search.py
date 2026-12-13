"""Registered cross-sectional search tests over abstract panels."""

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
    run_registered_xs_search,
)

DATASET_ID = "fixture:xs-panel"
DATASET_VERSION = DATASET_ID + ":" + "b" * 16


@pytest.fixture
def _xs_calendar(monkeypatch):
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


def _configs() -> list[dict]:
    return [
        {"lookback": 5, "budget": 1.0, "mode": "long_top"},
        {"lookback": 10, "budget": 1.0, "mode": "long_top"},
    ]


def _registered(*, net_floor: float = 0.0) -> dict:
    configs = _configs()
    validation = {"start_index": 61, "end_index": 90}
    holdout = {"start_index": 91, "end_index": 120}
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
        "experiment_id": "XS-0001",
        "hypothesis": "Cross-sectional momentum persists; not an alpha assertion.",
        "economic_rationale": "Trend persistence across instruments is hypothesized.",
        "dataset_ref": "fixture:xs-panel",
        "dataset_manifest_sha256": "9" * 64,
        "dataset_point_in_time": True,
        "code_revision": "test-revision",
        "config": {},
        "status": "registered",
        "registered_at_utc": "2026-11-12T00:00:00Z",
        "falsification_rule": "Reject unless sealed-holdout net mean is positive.",
        "dataset_id": DATASET_ID,
        "dataset_origin": "SYNTHETIC",
        "dataset_version": DATASET_VERSION,
        "dataset_lineage": lineage,
        "universe_id": "fixture-universe",
        "feature_version": "technical.v1",
        "strategy_code_hash": "7" * 64,
        "search_space": build_search_space(
            "cross_sectional_momentum",
            configs,
            train_period={"start_index": 1, "end_index": 60},
        ),
        "attempted_configs": [],
        "validation_period": validation,
        "holdout_period": holdout,
        "holdout_key": holdout_key(
            DATASET_VERSION, "fixture-universe", "technical.v1", validation, holdout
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
            minimum_holdout_net_mean=net_floor,
            require_statistical_significance=False,
        ),
    }


def _panel() -> dict[str, list[float]]:
    panel: dict[str, list[float]] = {}
    for name, factor in (
        ("inst-a", 1.01),
        ("inst-b", 0.995),
        ("inst-c", 1.0005),
        ("inst-d", 1.002),
    ):
        values: list[float] = []
        current = 100.0
        for _index in range(120):
            values.append(current)
            current *= factor
        panel[name] = values
    return panel


def test_registered_xs_search_completes_and_consumes_holdout(tmp_path, _xs_calendar):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    registry.register(record)
    report, receipt = run_registered_xs_search(registry, "XS-0001", _panel())
    assert receipt.status == "completed"
    assert report["candidate_family_size"] == 2
    stored = registry.record("XS-0001")
    assert stored.body["result"]["acceptance_evaluation"]["passed"] is True
    selected = [
        attempt
        for attempt in stored.body["attempted_configs"]
        if attempt["outcome"]["selected"]
    ]
    assert len(selected) == 1
    assert registry.holdout_evaluation(record["holdout_key"]) is not None
    with pytest.raises(ExperimentError, match="already terminal"):
        run_registered_xs_search(registry, "XS-0001", _panel())


def test_registered_xs_search_impossible_expectancy_rejects(tmp_path, _xs_calendar):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    registry.register(_registered(net_floor=999.0))
    _, receipt = run_registered_xs_search(registry, "XS-0001", _panel())
    assert receipt.status == "rejected"
    evaluation = registry.record("XS-0001").body["result"]["acceptance_evaluation"]
    assert evaluation["checks"]["holdout_net_mean"] is False
    assert registry.verify_integrity()["record_count"] == 2


def test_registered_xs_search_bad_panel_fails_before_consumption(
    tmp_path, _xs_calendar
):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite3")
    record = _registered()
    registry.register(record)
    panel = _panel()
    panel["inst-a"] = panel["inst-a"][:-1]
    with pytest.raises(ValueError, match="equal lengths"):
        run_registered_xs_search(registry, "XS-0001", panel)
    assert registry.holdout_evaluation(record["holdout_key"]) is None
    assert registry.record("XS-0001").status == "registered"
    with pytest.raises(ExperimentError, match="unknown cross-sectional mode"):
        run_registered_xs_search(registry, "XS-0001", _panel(), mode="shorts")
    assert registry.holdout_evaluation(record["holdout_key"]) is None
