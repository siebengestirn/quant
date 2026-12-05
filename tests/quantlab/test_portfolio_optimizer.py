from __future__ import annotations

import numpy as np
import pytest

from nirnay.research.quantlab.portfolio import max_sharpe, minimum_variance


def test_minimum_variance_respects_budget_and_bounds() -> None:
    result = minimum_variance(
        [0.08, 0.12, 0.10],
        [[0.04, 0.01, 0.0], [0.01, 0.09, 0.015], [0.0, 0.015, 0.025]],
        upper_bounds=0.7,
    )
    assert result.weights.sum() == pytest.approx(1.0, abs=1e-8)
    assert np.all(result.weights >= -1e-9)
    assert np.all(result.weights <= 0.7 + 1e-8)
    assert result.volatility > 0.0
    assert not result.weights.flags.writeable


def test_max_sharpe_respects_concentration_limits() -> None:
    result = max_sharpe(
        [0.07, 0.14, 0.11],
        [[0.03, 0.006, 0.002], [0.006, 0.10, 0.02], [0.002, 0.02, 0.04]],
        risk_free_rate=0.035,
        upper_bounds=[0.65, 0.65, 0.65],
    )
    assert float(result.weights.sum()) == pytest.approx(1.0, abs=1e-8)
    assert np.all(result.weights <= 0.65 + 1e-8)
    assert result.volatility > 0.0


def test_optimizer_rejects_bad_covariance_and_infeasible_bounds() -> None:
    with pytest.raises(ValueError, match="positive semidefinite"):
        minimum_variance([0.1, 0.2], [[1.0, 2.0], [2.0, 1.0]])
    with pytest.raises(ValueError, match="fully-invested"):
        minimum_variance([0.1, 0.2], np.eye(2), lower_bounds=0.6)
    with pytest.raises(ValueError, match="symmetric"):
        max_sharpe([0.1, 0.2], [[1.0, 0.0], [0.2, 1.0]], 0.0)
