from __future__ import annotations

import numpy as np
import pytest

from nirnay.research.portfolio import (
    constrained_mean_variance,
    estimate_covariance,
    estimate_expected_returns,
    max_sharpe,
    minimum_variance,
)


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


def test_estimate_covariance_shrinkage_and_psd_floor():
    returns = np.array(
        [
            [0.01, 0.02],
            [-0.02, -0.04],
            [0.03, 0.06],
            [0.0, 0.0],
            [0.02, 0.04],
        ]
    )
    shrunk = estimate_covariance(returns, shrinkage=0.25)
    assert np.allclose(shrunk, shrunk.T)
    assert float(np.linalg.eigvalsh(shrunk).min()) >= -1e-12
    sample = np.cov(returns, rowvar=False, ddof=1)
    expected = 0.75 * sample + 0.25 * np.diag(np.diag(sample))
    floor = float(np.linalg.eigvalsh(expected).max()) * 1e-10
    values, vectors = np.linalg.eigh(expected)
    rebuilt = (vectors * np.maximum(values, floor)) @ vectors.T
    rebuilt = 0.5 * (rebuilt + rebuilt.T)
    assert np.allclose(shrunk, rebuilt)
    diagonal = estimate_covariance(returns, shrinkage=1.0)
    assert np.allclose(diagonal, np.diag(np.diag(sample)))


def test_estimate_expected_returns_sample_and_ewma():
    returns = [[0.0], [0.0], [0.0], [0.04]]
    assert estimate_expected_returns(returns) == pytest.approx([0.01])
    weights = np.power(0.5, np.array([3.0, 2.0, 1.0, 0.0]))
    expected = float(np.average([0.0, 0.0, 0.0, 0.04], weights=weights))
    ewma = estimate_expected_returns(returns, halflife=1.0)
    assert ewma[0] == pytest.approx(expected)
    assert ewma[0] > 0.01


def test_estimators_reject_bad_inputs():
    with pytest.raises(ValueError, match="at least two rows"):
        estimate_covariance([[0.01, 0.02]])
    with pytest.raises(ValueError, match="finite"):
        estimate_expected_returns([[0.01], [float("nan")]])
    with pytest.raises(ValueError, match="shrinkage"):
        estimate_covariance([[0.01], [-0.01]], shrinkage=1.5)
    with pytest.raises(ValueError, match="halflife"):
        estimate_expected_returns([[0.01], [-0.01]], halflife=0.0)


def test_minimum_variance_respects_volatility_cap():
    mu = [0.20, 0.05]
    sigma = [[0.01, 0.0], [0.0, 0.09]]
    unconstrained = minimum_variance(mu, sigma, target_return=0.15)
    capped = minimum_variance(
        mu, sigma, target_return=0.15, max_volatility=0.16
    )
    assert capped.volatility <= 0.16 + 1e-9
    assert capped.volatility <= unconstrained.volatility + 1e-9
    with pytest.raises(RuntimeError, match="optimization failed"):
        minimum_variance(mu, sigma, target_return=0.19, max_volatility=0.05)


def test_minimum_variance_respects_turnover_limit():
    mu = [0.20, 0.05]
    sigma = [[0.01, 0.0], [0.0, 0.09]]
    result = minimum_variance(
        mu,
        sigma,
        prior_weights=[1.0, 0.0],
        turnover_limit=0.2,
    )
    turnover = float(np.sum(np.abs(result.weights - np.array([1.0, 0.0]))))
    assert turnover <= 0.2 + 1e-9
    assert result.weights[0] >= 0.9 - 1e-9


def test_minimum_variance_constraints_validate_inputs():
    mu = [0.20, 0.05]
    sigma = [[0.01, 0.0], [0.0, 0.09]]
    with pytest.raises(ValueError, match="prior_weights"):
        minimum_variance(mu, sigma, turnover_limit=0.2)
    with pytest.raises(ValueError, match="turnover_limit"):
        minimum_variance(
            mu, sigma, prior_weights=[1.0, 0.0], turnover_limit=-0.1
        )
    with pytest.raises(ValueError, match="max_volatility"):
        minimum_variance(mu, sigma, max_volatility=0.0)


def test_constrained_optimizer_zero_turnover_is_exact_and_fail_closed():
    result = constrained_mean_variance(
        [0.2, 0.0],
        [[0.01, 0.0], [0.0, 0.02]],
        upper_bounds=1.0,
        sectors=["first", "second"],
        sector_limits={"first": 1.0, "second": 1.0},
        previous_weights=[0.5, 0.5],
        turnover_limit=0.0,
        max_volatility=1.0,
    )
    assert result.weights == pytest.approx([0.5, 0.5])
    assert result.iterations == 0
    with pytest.raises(ValueError, match="zero turnover is infeasible"):
        constrained_mean_variance(
            [0.2, 0.0],
            [[0.01, 0.0], [0.0, 0.02]],
            upper_bounds=[0.4, 1.0],
            sectors=["first", "second"],
            sector_limits={"first": 1.0, "second": 1.0},
            previous_weights=[0.5, 0.5],
            turnover_limit=0.0,
            max_volatility=1.0,
        )
