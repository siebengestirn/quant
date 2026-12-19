"""Portfolio integration: returns to constrained weights to paper targets."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nirnay.research.paper import DailyBar, PaperConfig, run_daily_paper
from nirnay.research.portfolio import (
    estimate_and_optimize,
    paper_targets_from_weight_history,
)

D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)


def _returns() -> dict[str, list[float]]:
    calm: list[float] = []
    wild: list[float] = []
    for index in range(30):
        calm.append(0.001 if index % 2 == 0 else 0.0)
        wild.append(0.01 if index % 2 == 0 else -0.008)
    return {"calm": calm, "wild": wild}


def test_estimate_and_optimize_prefers_calm_asset_within_gross_budget():
    weights = estimate_and_optimize(_returns())
    assert set(weights) == {"calm", "wild"}
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-8)
    assert all(0.0 <= value <= 1.0 for value in weights.values())
    assert weights["calm"] > weights["wild"]


def test_turnover_limit_keeps_weights_near_prior():
    result = estimate_and_optimize(
        _returns(),
        prior_weights={"calm": 1.0, "wild": 0.0},
        turnover_limit=0.1,
    )
    turnover = abs(result["calm"] - 1.0) + abs(result["wild"] - 0.0)
    assert turnover <= 0.1 + 1e-9
    assert result["calm"] >= 0.95 - 1e-9


def test_paper_targets_feed_daily_paper_runner():
    weights = estimate_and_optimize(_returns())
    targets = paper_targets_from_weight_history({D1: weights})
    converted = targets[D1]
    assert all(isinstance(value, Decimal) for value in converted.values())
    assert sum(converted.values(), Decimal("0")) <= Decimal("1")
    rows = [
        DailyBar(
            instrument_id=name,
            trade_date=day,
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=1_000_000,
        )
        for day in (D1, D2)
        for name in ("calm", "wild")
    ]
    result = run_daily_paper(
        rows,
        targets,
        config=PaperConfig(
            starting_cash=Decimal("10000"),
            fee_bps=Decimal("0"),
            spread_bps=Decimal("0"),
            impact_bps=Decimal("0"),
        ),
        run_id="paper-integration",
    )
    assert result.positions
    assert all(quantity > 0 for _name, quantity in result.positions)


def test_paper_target_conversion_repairs_overweight_and_rejects_negative():
    repaired = paper_targets_from_weight_history({D1: {"a": 0.8, "b": 0.8}})[D1]
    assert sum(repaired.values(), Decimal("0")) <= Decimal("1")
    assert repaired["a"] == pytest.approx(0.5)
    with pytest.raises(ValueError, match="non-negative"):
        paper_targets_from_weight_history({D1: {"a": -0.1}})


def test_integration_input_falsifiers():
    with pytest.raises(ValueError, match="equal lengths"):
        estimate_and_optimize({"a": [0.01, 0.02, 0.03], "b": [0.01, 0.02]})
    with pytest.raises(ValueError, match="at least three"):
        estimate_and_optimize({"a": [0.01, 0.02]})
    with pytest.raises(ValueError, match="prior_weights"):
        estimate_and_optimize(
            _returns(), prior_weights={"calm": 1.0}, turnover_limit=0.1
        )
    with pytest.raises(ValueError, match="finite"):
        estimate_and_optimize({"a": [0.01, float("nan"), 0.02]})
