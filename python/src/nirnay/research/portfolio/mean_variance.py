from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import linprog, minimize

FloatArray = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class OptimizationResult:
    weights: FloatArray
    expected_return: float
    volatility: float
    sharpe_ratio: float
    objective_value: float
    iterations: int


def _inputs(
    expected_returns: Sequence[float],
    covariance: Sequence[Sequence[float]],
    lower_bounds: float | Sequence[float],
    upper_bounds: float | Sequence[float],
) -> tuple[FloatArray, FloatArray, FloatArray]:
    mu = np.asarray(expected_returns, dtype=np.float64)
    sigma = np.asarray(covariance, dtype=np.float64)
    if mu.ndim != 1 or mu.size == 0:
        raise ValueError("expected_returns must be a non-empty vector")
    n = mu.size
    if sigma.shape != (n, n):
        raise ValueError("covariance shape must match expected_returns")
    if not np.all(np.isfinite(mu)) or not np.all(np.isfinite(sigma)):
        raise ValueError("inputs must be finite")
    if not np.allclose(sigma, sigma.T, rtol=0.0, atol=1e-10):
        raise ValueError("covariance must be symmetric")
    eigenvalues = np.linalg.eigvalsh(sigma)
    if float(eigenvalues.min()) < -1e-9:
        raise ValueError("covariance must be positive semidefinite")
    lower = np.broadcast_to(
        np.asarray(lower_bounds, dtype=np.float64), (n,)
    ).copy()
    upper = np.broadcast_to(
        np.asarray(upper_bounds, dtype=np.float64), (n,)
    ).copy()
    if not np.all(np.isfinite(lower)) or not np.all(np.isfinite(upper)):
        raise ValueError("bounds must be finite")
    if np.any(lower < 0.0) or np.any(upper > 1.0) or np.any(lower > upper):
        raise ValueError(
            "long-only bounds must satisfy 0 <= lower <= upper <= 1"
        )
    if float(lower.sum()) > 1.0 + 1e-12 or float(upper.sum()) < 1.0 - 1e-12:
        raise ValueError("bounds cannot satisfy the fully-invested constraint")
    return mu, sigma, np.vstack((lower, upper))


def _start(bounds: FloatArray) -> FloatArray:
    lower, upper = bounds
    residual = 1.0 - float(lower.sum())
    capacity = upper - lower
    total_capacity = float(capacity.sum())
    if residual <= 1e-14:
        return lower.copy()
    if total_capacity <= 0.0:
        raise ValueError("no feasible allocation exists")
    return lower + capacity * (residual / total_capacity)


def _result(
    weights: FloatArray,
    mu: FloatArray,
    sigma: FloatArray,
    risk_free_rate: float,
    objective_value: float,
    iterations: int,
) -> OptimizationResult:
    variance = float(weights @ sigma @ weights)
    if variance < -1e-10:
        raise ArithmeticError("optimized portfolio has negative variance")
    volatility = float(np.sqrt(max(variance, 0.0)))
    expected_return = float(weights @ mu)
    sharpe = (
        (expected_return - risk_free_rate) / volatility
        if volatility > 0.0
        else float("nan")
    )
    frozen = np.asarray(weights, dtype=np.float64).copy()
    frozen.setflags(write=False)
    return OptimizationResult(
        frozen, expected_return, volatility, sharpe, objective_value, iterations
    )


def _returns_matrix(returns: Sequence[Sequence[float]]) -> FloatArray:
    matrix = np.asarray(returns, dtype=np.float64)
    if matrix.ndim != 2 or matrix.shape[0] < 2 or matrix.shape[1] == 0:
        raise ValueError("returns must be a matrix with at least two rows")
    if not np.all(np.isfinite(matrix)):
        raise ValueError("returns must be finite")
    return matrix


def estimate_expected_returns(
    returns: Sequence[Sequence[float]],
    halflife: float | None = None,
) -> FloatArray:
    matrix = _returns_matrix(returns)
    if halflife is None:
        return np.mean(matrix, axis=0)
    if not np.isfinite(halflife) or halflife <= 0.0:
        raise ValueError("halflife must be positive and finite")
    periods = np.arange(matrix.shape[0] - 1, -1, -1, dtype=np.float64)
    weights = np.power(0.5, periods / halflife)
    weights /= weights.sum()
    return np.average(matrix, axis=0, weights=weights)


def estimate_covariance(
    returns: Sequence[Sequence[float]],
    shrinkage: float = 0.1,
) -> FloatArray:
    matrix = _returns_matrix(returns)
    if not np.isfinite(shrinkage) or not 0.0 <= shrinkage <= 1.0:
        raise ValueError("shrinkage must be finite and within [0, 1]")
    sample = np.cov(matrix, rowvar=False, ddof=1)
    sample = np.atleast_2d(np.asarray(sample, dtype=np.float64))
    sample = 0.5 * (sample + sample.T)
    shrunk = (1.0 - shrinkage) * sample + shrinkage * np.diag(np.diag(sample))
    eigenvalues, eigenvectors = np.linalg.eigh(shrunk)
    floor = float(eigenvalues.max()) * 1e-10 if eigenvalues.size else 0.0
    clipped = np.maximum(eigenvalues, max(floor, 0.0))
    rebuilt = (eigenvectors * clipped) @ eigenvectors.T
    return 0.5 * (rebuilt + rebuilt.T)


def minimum_variance(
    expected_returns: Sequence[float],
    covariance: Sequence[Sequence[float]],
    lower_bounds: float | Sequence[float] = 0.0,
    upper_bounds: float | Sequence[float] = 1.0,
    target_return: float | None = None,
    max_volatility: float | None = None,
    prior_weights: Sequence[float] | None = None,
    turnover_limit: float | None = None,
    max_iterations: int = 2000,
    tolerance: float = 1e-10,
) -> OptimizationResult:
    mu, sigma, bounds = _inputs(
        expected_returns, covariance, lower_bounds, upper_bounds
    )
    if type(max_iterations) is not int or max_iterations <= 0:
        raise ValueError("max_iterations must be a positive integer")
    if not np.isfinite(tolerance) or tolerance <= 0.0:
        raise ValueError("tolerance must be positive and finite")
    constraints: list[dict[str, object]] = [
        {"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}
    ]
    if target_return is not None:
        if not np.isfinite(target_return):
            raise ValueError("target_return must be finite")
        constraints.append(
            {"type": "ineq", "fun": lambda w: float(w @ mu - target_return)}
        )
    if max_volatility is not None:
        if not np.isfinite(max_volatility) or max_volatility <= 0.0:
            raise ValueError("max_volatility must be positive and finite")
        variance_cap = float(max_volatility) ** 2
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w: float(variance_cap - w @ sigma @ w),
            }
        )
    if turnover_limit is not None:
        if prior_weights is None:
            raise ValueError("turnover_limit requires prior_weights")
        if not np.isfinite(turnover_limit) or turnover_limit < 0.0:
            raise ValueError("turnover_limit must be finite and nonnegative")
        prior = np.asarray(prior_weights, dtype=np.float64)
        if prior.shape != mu.shape or not np.all(np.isfinite(prior)):
            raise ValueError("prior_weights must be finite and match assets")
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w: float(
                    turnover_limit - np.sum(np.abs(w - prior))
                ),
            }
        )
    result = minimize(
        fun=lambda w: float(w @ sigma @ w),
        x0=_start(bounds),
        method="SLSQP",
        bounds=list(zip(bounds[0], bounds[1], strict=True)),
        constraints=constraints,
        options={"maxiter": max_iterations, "ftol": tolerance, "disp": False},
    )
    if (
        not result.success
        or result.x is None
        or not np.all(np.isfinite(result.x))
    ):
        raise RuntimeError(
            f"minimum-variance optimization failed: {result.message}"
        )
    weights = np.asarray(result.x, dtype=np.float64)
    if abs(float(weights.sum()) - 1.0) > 1e-7:
        raise ArithmeticError(
            "optimizer violated the fully-invested constraint"
        )
    return _result(weights, mu, sigma, 0.0, float(result.fun), int(result.nit))


def constrained_mean_variance(
    expected_returns: Sequence[float],
    covariance: Sequence[Sequence[float]],
    *,
    upper_bounds: float | Sequence[float],
    sectors: Sequence[str],
    sector_limits: Mapping[str, float],
    previous_weights: Sequence[float],
    turnover_limit: float,
    max_volatility: float,
    risk_aversion: float = 1.0,
    max_iterations: int = 2000,
    tolerance: float = 1e-10,
) -> OptimizationResult:
    """Maximize supplied alpha less variance under hard long-only limits.

    A deterministic linear program supplies a feasible start. Auxiliary
    absolute-trade variables make turnover smooth for SLSQP, and all final
    constraints are checked without relaxation.
    """
    mu, sigma, bounds = _inputs(expected_returns, covariance, 0.0, upper_bounds)
    size = mu.size
    if (
        isinstance(sectors, (str, bytes))
        or not isinstance(sectors, Sequence)
        or len(sectors) != size
    ):
        raise ValueError("sectors must supply one sector per asset")
    if any(not isinstance(name, str) or not name.strip() for name in sectors):
        raise ValueError("sectors must contain non-empty strings")
    if not isinstance(sector_limits, Mapping) or set(sector_limits) != set(
        sectors
    ):
        raise ValueError(
            "sector_limits must cover exactly the declared sectors"
        )
    caps: dict[str, float] = {}
    for name, value in sector_limits.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                "sector limits must be finite numbers within [0, 1]"
            )
        cap = float(value)
        if not np.isfinite(cap) or not 0.0 <= cap <= 1.0:
            raise ValueError(
                "sector limits must be finite numbers within [0, 1]"
            )
        caps[name] = cap
    previous = np.asarray(previous_weights, dtype=np.float64)
    if (
        previous.shape != mu.shape
        or not np.all(np.isfinite(previous))
        or np.any(previous < 0.0)
        or float(previous.sum()) > 1.0 + 1e-10
    ):
        raise ValueError(
            "previous_weights must be finite, long-only and sum to at most 1"
        )
    if (
        isinstance(turnover_limit, bool)
        or not isinstance(turnover_limit, (int, float))
        or not np.isfinite(turnover_limit)
        or not 0.0 <= float(turnover_limit) <= 2.0
    ):
        raise ValueError("turnover_limit must be finite and within [0, 2]")
    if (
        isinstance(max_volatility, bool)
        or not isinstance(max_volatility, (int, float))
        or not np.isfinite(max_volatility)
        or float(max_volatility) <= 0.0
    ):
        raise ValueError("max_volatility must be positive and finite")
    if (
        isinstance(risk_aversion, bool)
        or not isinstance(risk_aversion, (int, float))
        or not np.isfinite(risk_aversion)
        or float(risk_aversion) <= 0.0
    ):
        raise ValueError("risk_aversion must be positive and finite")
    if type(max_iterations) is not int or max_iterations <= 0:
        raise ValueError("max_iterations must be a positive integer")
    if (
        isinstance(tolerance, bool)
        or not isinstance(tolerance, (int, float))
        or not np.isfinite(tolerance)
        or float(tolerance) <= 0.0
    ):
        raise ValueError("tolerance must be positive and finite")
    turnover_cap = float(turnover_limit)
    variance_cap = float(max_volatility) ** 2
    if not np.isfinite(variance_cap):
        raise ValueError("max_volatility squared must be finite")
    aversion = float(risk_aversion)
    feasibility = max(1e-8, float(tolerance) * 100.0)
    previous_total = float(previous.sum())
    if turnover_cap < abs(1.0 - previous_total) - feasibility:
        raise ValueError(
            "turnover_limit cannot reach a fully-invested portfolio"
        )
    sector_names = sorted(caps)
    membership = np.asarray(
        [
            [1.0 if sector == name else 0.0 for sector in sectors]
            for name in sector_names
        ],
        dtype=np.float64,
    )
    sector_caps = np.asarray(
        [caps[name] for name in sector_names], dtype=np.float64
    )

    def objective_value(weights: FloatArray) -> float:
        return float(aversion * weights @ sigma @ weights - weights @ mu)

    if turnover_cap == 0.0:
        weights = previous.copy()
        violations = [
            abs(previous_total - 1.0) > feasibility,
            bool(np.any(weights > bounds[1] + feasibility)),
            float(weights @ sigma @ weights) > variance_cap + feasibility,
            bool(np.any(membership @ weights > sector_caps + feasibility)),
        ]
        if any(violations):
            raise ValueError(
                "zero turnover is infeasible for the supplied limits"
            )
        return _result(weights, mu, sigma, 0.0, objective_value(weights), 0)

    identity = np.eye(size, dtype=np.float64)
    zeros = np.zeros((size, size), dtype=np.float64)
    trade_rows = np.vstack(
        (
            np.hstack((identity, -identity)),
            np.hstack((-identity, -identity)),
        )
    )
    trade_limits = np.concatenate((previous, -previous))
    sector_rows = np.hstack((membership, np.zeros_like(membership)))
    turnover_row = np.concatenate((np.zeros(size), np.ones(size)))
    a_ub = np.vstack((sector_rows, turnover_row, trade_rows))
    b_ub = np.concatenate((sector_caps, [turnover_cap], trade_limits))
    a_eq = np.concatenate((np.ones(size), np.zeros(size)))[None, :]
    variable_bounds = [
        (float(lower), float(upper))
        for lower, upper in zip(bounds[0], bounds[1], strict=True)
    ] + [(0.0, 1.0) for _ in range(size)]
    linear = linprog(
        np.zeros(2 * size, dtype=np.float64),
        A_ub=a_ub,
        b_ub=b_ub,
        A_eq=a_eq,
        b_eq=np.ones(1, dtype=np.float64),
        bounds=variable_bounds,
        method="highs",
    )
    if (
        not linear.success
        or linear.x is None
        or not np.all(np.isfinite(linear.x))
    ):
        raise ValueError(
            "constraints are infeasible for a fully-invested portfolio"
        )

    def objective(variables: FloatArray) -> float:
        return objective_value(variables[:size])

    def objective_jacobian(variables: FloatArray) -> FloatArray:
        weights = variables[:size]
        return np.concatenate((2.0 * aversion * sigma @ weights - mu, zeros[0]))

    constraints: list[dict[str, object]] = [
        {
            "type": "eq",
            "fun": lambda x: float(a_eq[0] @ x - 1.0),
            "jac": lambda x: a_eq[0],
        },
        {
            "type": "ineq",
            "fun": lambda x: float(variance_cap - x[:size] @ sigma @ x[:size]),
            "jac": lambda x: np.concatenate(
                (-2.0 * sigma @ x[:size], np.zeros(size))
            ),
        },
        {
            "type": "ineq",
            "fun": lambda x: float(turnover_cap - turnover_row @ x),
            "jac": lambda x: -turnover_row,
        },
        {
            "type": "ineq",
            "fun": lambda x: b_ub - a_ub @ x,
            "jac": lambda x: -a_ub,
        },
    ]
    result = minimize(
        fun=objective,
        jac=objective_jacobian,
        x0=np.asarray(linear.x, dtype=np.float64),
        method="SLSQP",
        bounds=variable_bounds,
        constraints=constraints,
        options={
            "maxiter": max_iterations,
            "ftol": float(tolerance),
            "disp": False,
        },
    )
    if (
        not result.success
        or result.x is None
        or not np.all(np.isfinite(result.x))
    ):
        raise RuntimeError(
            f"constrained mean-variance optimization failed: {result.message}"
        )
    weights = np.asarray(result.x[:size], dtype=np.float64)
    violations = [
        abs(float(weights.sum()) - 1.0) > feasibility,
        bool(np.any(weights < bounds[0] - feasibility)),
        bool(np.any(weights > bounds[1] + feasibility)),
        float(weights @ sigma @ weights) > variance_cap + feasibility,
        float(np.sum(np.abs(weights - previous))) > turnover_cap + feasibility,
        bool(np.any(membership @ weights > sector_caps + feasibility)),
    ]
    if any(violations) or not np.isfinite(result.fun):
        raise ArithmeticError(
            "optimizer returned a constraint violation; no relaxation applied"
        )
    return _result(
        weights, mu, sigma, 0.0, objective_value(weights), int(result.nit)
    )


def max_sharpe(
    expected_returns: Sequence[float],
    covariance: Sequence[Sequence[float]],
    risk_free_rate: float,
    lower_bounds: float | Sequence[float] = 0.0,
    upper_bounds: float | Sequence[float] = 1.0,
    max_iterations: int = 2000,
    tolerance: float = 1e-10,
) -> OptimizationResult:
    mu, sigma, bounds = _inputs(
        expected_returns, covariance, lower_bounds, upper_bounds
    )
    if not np.isfinite(risk_free_rate):
        raise ValueError("risk_free_rate must be finite")
    if type(max_iterations) is not int or max_iterations <= 0:
        raise ValueError("max_iterations must be a positive integer")
    if not np.isfinite(tolerance) or tolerance <= 0.0:
        raise ValueError("tolerance must be positive and finite")

    def objective(weights: FloatArray) -> float:
        variance = float(weights @ sigma @ weights)
        if variance <= 0.0:
            return 1e100
        return -float(weights @ mu - risk_free_rate) / float(np.sqrt(variance))

    result = minimize(
        fun=objective,
        x0=_start(bounds),
        method="SLSQP",
        bounds=list(zip(bounds[0], bounds[1], strict=True)),
        constraints=[{"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}],
        options={"maxiter": max_iterations, "ftol": tolerance, "disp": False},
    )
    if (
        not result.success
        or result.x is None
        or not np.all(np.isfinite(result.x))
    ):
        raise RuntimeError(
            f"maximum-Sharpe optimization failed: {result.message}"
        )
    weights = np.asarray(result.x, dtype=np.float64)
    if abs(float(weights.sum()) - 1.0) > 1e-7:
        raise ArithmeticError(
            "optimizer violated the fully-invested constraint"
        )
    return _result(
        weights,
        mu,
        sigma,
        float(risk_free_rate),
        float(result.fun),
        int(result.nit),
    )
