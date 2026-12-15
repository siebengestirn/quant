"""Legacy return-history integration retained for existing research callers.

This module estimates expected returns from historical returns and therefore
must not be used as the registered-strategy signal path. Use
``signal_portfolio.build_signal_portfolio`` for receipt-bound strategy alpha.
The legacy shrinkage/EWMA and Decimal conversion behavior remains unchanged.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal

from nirnay.research.portfolio.mean_variance import (
    estimate_covariance,
    estimate_expected_returns,
    minimum_variance,
)


def _aligned_matrix(
    returns_by_instrument: Mapping[str, Sequence[float]],
) -> tuple[list[str], list[list[float]]]:
    if (
        not isinstance(returns_by_instrument, Mapping)
        or not returns_by_instrument
    ):
        raise ValueError("returns_by_instrument must be a non-empty mapping")
    instruments = sorted(returns_by_instrument)
    rows: list[list[float]] = []
    length: int | None = None
    for instrument_id in instruments:
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise ValueError("instrument ids must be non-empty strings")
        series = returns_by_instrument[instrument_id]
        if isinstance(series, (str, bytes)) or not isinstance(series, Sequence):
            raise ValueError(f"returns for {instrument_id} must be a sequence")
        values: list[float] = []
        for value in series:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"returns for {instrument_id} must be numeric")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"returns for {instrument_id} must be finite")
            values.append(number)
        if length is None:
            length = len(values)
        elif len(values) != length:
            raise ValueError("return series must have equal lengths")
        rows.append(values)
    if length is None or length < 3:
        raise ValueError(
            "return series must contain at least three observations"
        )
    matrix = [
        [rows[col][row] for col in range(len(rows))] for row in range(length)
    ]
    return instruments, matrix


def estimate_and_optimize(
    returns_by_instrument: Mapping[str, Sequence[float]],
    *,
    prior_weights: Mapping[str, float] | None = None,
    max_volatility: float | None = None,
    turnover_limit: float | None = None,
    shrinkage: float = 0.1,
    halflife: float | None = None,
) -> dict[str, float]:
    """Legacy: estimate both moments from returns and optimize their weights."""
    instruments, matrix = _aligned_matrix(returns_by_instrument)
    expected = estimate_expected_returns(matrix, halflife=halflife)
    covariance = estimate_covariance(matrix, shrinkage=shrinkage)
    prior: list[float] | None = None
    if prior_weights is not None:
        if set(prior_weights) != set(instruments):
            raise ValueError(
                "prior_weights must cover exactly the return instruments"
            )
        prior = [float(prior_weights[name]) for name in instruments]
    result = minimum_variance(
        expected,
        covariance,
        max_volatility=max_volatility,
        prior_weights=prior,
        turnover_limit=turnover_limit,
    )
    return {
        instrument_id: float(result.weights[index])
        for index, instrument_id in enumerate(instruments)
    }


def paper_targets_from_weight_history(
    history: Mapping[date, Mapping[str, float]],
) -> dict[date, dict[str, Decimal]]:
    """Legacy: convert historical optimizer weights to Decimal paper targets."""
    if not isinstance(history, Mapping):
        raise ValueError("weight history must be a mapping")
    targets: dict[date, dict[str, Decimal]] = {}
    for decision_date, weights in history.items():
        if isinstance(decision_date, datetime) or not isinstance(
            decision_date, date
        ):
            raise ValueError("weight history dates must be calendar dates")
        if not isinstance(weights, Mapping) or not weights:
            raise ValueError("each weight entry must be a non-empty mapping")
        converted: dict[str, Decimal] = {}
        for instrument_id, value in weights.items():
            if not isinstance(instrument_id, str) or not instrument_id.strip():
                raise ValueError("instrument ids must be non-empty strings")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("weights must be finite numbers")
            number = float(value)
            if not math.isfinite(number) or number < 0:
                raise ValueError(
                    "long-only paper weights must be finite and non-negative"
                )
            converted[instrument_id] = Decimal(str(number))
        total = sum(converted.values(), Decimal("0"))
        if total > Decimal("1"):
            converted = {
                instrument_id: weight / total
                for instrument_id, weight in sorted(converted.items())
            }
            excess = sum(converted.values(), Decimal("0")) - Decimal("1")
            if excess > 0:
                largest = max(
                    sorted(converted), key=lambda name: converted[name]
                )
                converted[largest] -= excess
        targets[decision_date] = converted
    return targets


legacy_estimate_and_optimize = estimate_and_optimize
legacy_paper_targets_from_weight_history = paper_targets_from_weight_history
