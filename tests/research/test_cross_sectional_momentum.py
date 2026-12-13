"""Cross-sectional momentum panel scoring and weights tests."""

from __future__ import annotations

import pytest

from nirnay.research.features._common import (
    FeatureBatch,
    FeatureRow,
    make_batch,
)
from nirnay.research.strategies.cross_sectional import (
    panel_from_batches,
    segment_net_returns,
    xs_scores,
    xs_weights,
)
from nirnay.research.strategies.registry import (
    get_strategy_spec,
    validate_strategy_params,
)


def _panel() -> dict[str, list[float]]:
    return {
        "inst-a": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
        "inst-b": [100.0, 102.0, 104.0, 106.0, 108.0, 110.0],
        "inst-c": [100.0, 99.0, 98.0, 97.0, 96.0, 95.0],
        "inst-d": [100.0, 100.5, 101.0, 101.5, 102.0, 102.5],
    }


def test_xs_scores_are_aligned_and_causal():
    panel = _panel()
    scores = xs_scores(panel, lookback=2)
    assert len(scores) == 4
    assert scores[0]["inst-b"] == pytest.approx(104.0 / 100.0 - 1.0)
    extended = {name: values + [1000.0] for name, values in panel.items()}
    extended_scores = xs_scores(extended, lookback=2)
    assert extended_scores[: len(scores)] == scores
    truncated_scores = xs_scores(
        {name: values[:4] for name, values in panel.items()}, lookback=2
    )
    assert truncated_scores == scores[:2]


def test_long_top_weights_are_deterministic_and_long_only():
    weights = xs_weights(_panel(), lookback=2, budget=1.0, mode="long_top")
    first = weights[0]
    assert first["inst-b"] == pytest.approx(0.5)
    assert first["inst-a"] == pytest.approx(0.5)
    assert first["inst-c"] == 0.0
    assert first["inst-d"] == 0.0
    assert sum(first.values()) == pytest.approx(1.0)
    assert all(value >= 0 for value in first.values())


def test_dollar_neutral_weights_use_factor_budget():
    weights = xs_weights(_panel(), lookback=2, budget=2.0, mode="dollar_neutral")
    first = weights[0]
    assert sum(first.values()) == pytest.approx(0.0, abs=1e-9)
    assert sum(abs(value) for value in first.values()) == pytest.approx(2.0)
    assert first["inst-c"] < 0
    assert first["inst-b"] > 0


def test_segment_net_returns_apply_costs_at_entry_and_exit():
    panel = {
        "inst-a": [100.0, 110.0, 121.0, 133.1],
        "inst-b": [100.0, 100.0, 100.0, 100.0],
    }
    weights = [
        {"inst-a": 1.0, "inst-b": 0.0},
        {"inst-a": 1.0, "inst-b": 0.0},
        {"inst-a": 1.0, "inst-b": 0.0},
        {"inst-a": 1.0, "inst-b": 0.0},
    ]
    free = segment_net_returns(panel, weights, 1, 4, one_way_bps=0.0)
    assert free[0] == pytest.approx(0.10)
    assert free[1] == pytest.approx(0.10)
    assert free[2] == pytest.approx(0.10)
    costly = segment_net_returns(panel, weights, 1, 4, one_way_bps=100.0)
    assert costly[0] == pytest.approx(0.10 - 0.01)
    assert costly[1] == pytest.approx(0.10)
    assert costly[2] == pytest.approx(0.10 - 0.01)


def test_panel_from_batches_aligns_strictly():
    def batch(values: list[float]) -> FeatureBatch:
        rows = [
            FeatureRow(timestamp_ns=1000 + index, values={"roc": value})
            for index, value in enumerate(values)
        ]
        return make_batch("technical.v1", rows, family="technical")

    panel = panel_from_batches(
        {"inst-a": batch([0.1, 0.2]), "inst-b": batch([0.3, 0.4])}, "roc"
    )
    assert panel == {"inst-a": [0.1, 0.2], "inst-b": [0.3, 0.4]}
    shifted = make_batch(
        "technical.v1",
        [FeatureRow(timestamp_ns=2000, values={"roc": 0.5})],
        family="technical",
    )
    with pytest.raises(ValueError, match="identical timestamps"):
        panel_from_batches({"inst-a": batch([0.1]), "inst-b": shifted}, "roc")
    with pytest.raises(ValueError, match="missing"):
        panel_from_batches({"inst-a": batch([0.1]), "inst-b": batch([0.2])}, "zscore")


def test_cross_sectional_falsifiers_and_registry_spec():
    panel = _panel()
    with pytest.raises(ValueError, match="lookback"):
        xs_scores(panel, lookback=1)
    with pytest.raises(ValueError, match="equal lengths"):
        xs_scores({"a": [1.0, 2.0, 3.0], "b": [1.0, 2.0]}, lookback=2)
    with pytest.raises(ValueError, match="positive"):
        xs_scores({"a": [1.0, 2.0, 3.0], "b": [1.0, 0.0, 3.0]}, lookback=2)
    with pytest.raises(ValueError, match="unknown cross-sectional mode"):
        xs_weights(panel, lookback=2, mode="market_neutral")
    with pytest.raises(ValueError, match="budget"):
        xs_weights(panel, lookback=2, budget=0.0)
    with pytest.raises(ValueError, match="unknown instrument"):
        segment_net_returns(
            panel,
            [{"inst-z": 1.0}] * 6,
            1,
            3,
            one_way_bps=0.0,
        )
    spec = get_strategy_spec("cross_sectional_momentum.v1")
    validate_strategy_params(
        spec, {"lookback": 20, "budget": 1.0, "mode": "long_top"}
    )
    with pytest.raises(ValueError, match="mode must be"):
        validate_strategy_params(
            spec, {"lookback": 20, "budget": 1.0, "mode": "shorts"}
        )
