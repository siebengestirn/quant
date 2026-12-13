"""Pure cross-sectional momentum panel scoring and portfolio returns.

Scores are trailing rates of change computed causally per instrument.
Weights are decided at bar ``t`` and applied to the return ending at bar
``t + 1``. The default ``long_top`` mode is the long-only NP-01-aligned
construction; ``dollar_neutral`` delegates ranking to ``factor_weights``.
No module here registers experiments or claims alpha.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from nirnay.research.features._common import FeatureBatch
from nirnay.research.features.technical import roc
from nirnay.research.strategies.factor import factor_weights


def _validate_panel(panel: Mapping[str, Sequence[float]]) -> dict[str, list[float]]:
    if not isinstance(panel, Mapping) or len(panel) < 2:
        raise ValueError("panel must map at least two instruments")
    cleaned: dict[str, list[float]] = {}
    length: int | None = None
    for instrument_id, values in panel.items():
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise ValueError("panel instrument ids must be non-empty strings")
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise ValueError(f"panel series for {instrument_id} must be a sequence")
        row: list[float] = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"panel series for {instrument_id} must be numeric")
            number = float(value)
            if not math.isfinite(number) or number <= 0:
                raise ValueError(f"panel series for {instrument_id} must be positive and finite")
            row.append(number)
        if length is None:
            length = len(row)
        elif len(row) != length:
            raise ValueError("panel series must have equal lengths")
        cleaned[instrument_id] = row
    if length is None or length < 3:
        raise ValueError("panel series must contain at least three values")
    return cleaned


def _validate_budget(budget: float) -> float:
    if isinstance(budget, bool) or not isinstance(budget, (int, float)):
        raise ValueError("budget must be a real number")
    value = float(budget)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("budget must be positive and finite")
    return value


def xs_scores(
    panel: Mapping[str, Sequence[float]],
    *,
    lookback: int,
) -> list[dict[str, float]]:
    """Return trailing-ROC scores aligned to bars ``lookback .. n-1``."""
    if type(lookback) is not int or lookback < 2:
        raise ValueError("lookback must be an integer >= 2")
    cleaned = _validate_panel(panel)
    per_instrument = {
        instrument_id: roc(values, lookback)
        for instrument_id, values in cleaned.items()
    }
    size = len(next(iter(cleaned.values())))
    if size <= lookback:
        raise ValueError("panel series must be longer than lookback")
    scores: list[dict[str, float]] = []
    for index in range(lookback, size):
        row: dict[str, float] = {}
        for instrument_id in sorted(cleaned):
            value = per_instrument[instrument_id][index]
            if value is None:
                raise ValueError("warm-up ROC leaked into aligned scores")
            row[instrument_id] = value
        scores.append(row)
    return scores


def xs_weights(
    panel: Mapping[str, Sequence[float]],
    *,
    lookback: int,
    budget: float = 1.0,
    mode: str = "long_top",
) -> list[dict[str, float]]:
    """Return per-bar target weights aligned with :func:`xs_scores`."""
    if mode not in {"long_top", "dollar_neutral"}:
        raise ValueError(f"unknown cross-sectional mode: {mode!r}")
    gross = _validate_budget(budget)
    scores = xs_scores(panel, lookback=lookback)
    weights: list[dict[str, float]] = []
    for row in scores:
        if mode == "dollar_neutral":
            weights.append(factor_weights(row, budget=gross))
            continue
        ordered = sorted(row, key=lambda instrument_id: (-row[instrument_id], instrument_id))
        half = max(1, len(ordered) // 2)
        selected = set(ordered[:half])
        weights.append(
            {
                instrument_id: (gross / half if instrument_id in selected else 0.0)
                for instrument_id in sorted(row)
            }
        )
    return weights


def segment_net_returns(
    panel: Mapping[str, Sequence[float]],
    weights_by_index: Sequence[Mapping[str, float]],
    start: int,
    stop: int,
    *,
    one_way_bps: float,
) -> list[float]:
    """Return net portfolio returns for return-end bars ``[start, stop)``.

    ``weights_by_index[t]`` is decided at bar ``t`` and earns the return
    ending at ``t + 1``. The segment starts flat and liquidates at the end,
    mirroring the single-instrument screen's entry/exit turnover policy.
    """
    cleaned = _validate_panel(panel)
    size = len(next(iter(cleaned.values())))
    if type(start) is not int or type(stop) is not int or not (1 <= start < stop <= size):
        raise ValueError("segment must satisfy 1 <= start < stop <= panel length")
    if len(weights_by_index) != size:
        raise ValueError("weights_by_index must align with the full panel length")
    if isinstance(one_way_bps, bool) or not isinstance(one_way_bps, (int, float)):
        raise ValueError("one_way_bps must be a real number")
    cost_rate = float(one_way_bps)
    if not math.isfinite(cost_rate) or cost_rate < 0:
        raise ValueError("one_way_bps must be finite and non-negative")
    cost_rate /= 10_000.0
    instruments = sorted(cleaned)
    normalized_weights: list[dict[str, float]] = []
    for weights in weights_by_index:
        if not isinstance(weights, Mapping):
            raise ValueError("each weights entry must be an object")
        row: dict[str, float] = {}
        for instrument_id, value in weights.items():
            if instrument_id not in cleaned:
                raise ValueError(f"weights reference unknown instrument: {instrument_id}")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("weights must be finite numbers")
            weight = float(value)
            if not math.isfinite(weight):
                raise ValueError("weights must be finite numbers")
            row[instrument_id] = weight
        normalized_weights.append(row)
    results: list[float] = []
    previous: dict[str, float] = {instrument_id: 0.0 for instrument_id in instruments}
    for end_bar in range(start, stop):
        decided = normalized_weights[end_bar - 1]
        current = {
            instrument_id: decided.get(instrument_id, 0.0) for instrument_id in instruments
        }
        gross_return = sum(
            current[instrument_id]
            * (cleaned[instrument_id][end_bar] / cleaned[instrument_id][end_bar - 1] - 1.0)
            for instrument_id in instruments
        )
        turnover = sum(
            abs(current[instrument_id] - previous[instrument_id])
            for instrument_id in instruments
        )
        results.append(gross_return - turnover * cost_rate)
        previous = current
    if results:
        liquidation = sum(abs(value) for value in previous.values())
        results[-1] -= liquidation * cost_rate
    return results


def panel_from_batches(
    batches: Mapping[str, FeatureBatch],
    feature: str,
) -> dict[str, list[float]]:
    """Align one named feature across instrument batches, strictly."""
    if not isinstance(batches, Mapping) or len(batches) < 2:
        raise ValueError("batches must map at least two instruments")
    if not isinstance(feature, str) or not feature.strip():
        raise ValueError("feature must be a non-empty string")
    panel: dict[str, list[float]] = {}
    expected_timestamps: tuple[int, ...] | None = None
    for instrument_id, batch in batches.items():
        if not isinstance(batch, FeatureBatch):
            raise ValueError("batches must be FeatureBatch instances")
        timestamps = tuple(row.timestamp_ns for row in batch.rows)
        if expected_timestamps is None:
            expected_timestamps = timestamps
        elif timestamps != expected_timestamps:
            raise ValueError("feature batches must share identical timestamps")
        values: list[float] = []
        for row in batch.rows:
            if feature not in row.values:
                raise ValueError(f"feature {feature!r} missing for {instrument_id}")
            value = row.values[feature]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"feature {feature!r} for {instrument_id} must be numeric")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"feature {feature!r} for {instrument_id} must be finite")
            values.append(number)
        panel[instrument_id] = values
    return panel
