"""Registered cross-sectional search over declared panel configurations.

Selection runs through the same grid-search contract as the bounded
alpha search: declared configurations only, validation-only selection,
diagnostics on validation series, one-time sealed-holdout consumption
immediately before the selected configuration is evaluated on the
holdout segment, and terminal status from the declared acceptance
evaluation. Declared configurations must form the full Cartesian grid
over their parameter axes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from nirnay.research.experiments.parameter_search import grid_search
from nirnay.research.experiments.schema import ExperimentError
from nirnay.research.experiments.store import ExperimentRegistry


def _declared_one_way_bps(registered: dict[str, Any]) -> float:
    from nirnay.research.experiments.search_adapter import _declared_costs

    return _declared_costs(registered, None).one_way_bps


def _full_weights(
    panel: Mapping[str, Sequence[float]],
    config: Mapping[str, Any],
    *,
    default_mode: str,
    panel_size: int,
) -> list[dict[str, float]]:
    from nirnay.research.strategies.cross_sectional import xs_weights
    from nirnay.research.strategies.registry import (
        get_strategy_spec,
        validate_strategy_params,
    )

    spec = get_strategy_spec("cross_sectional_momentum.v1")
    params = {
        "lookback": config.get("lookback"),
        "budget": config.get("budget", 1.0),
        "mode": config.get("mode", default_mode),
    }
    validate_strategy_params(spec, params)
    weights = xs_weights(
        panel,
        lookback=params["lookback"],
        budget=params["budget"],
        mode=params["mode"],
    )
    padding = panel_size - len(weights)
    if padding < 0:
        raise ValueError("panel size changed during cross-sectional scoring")
    return [{} for _ in range(padding)] + weights


def _period_bounds(registered: dict[str, Any], field: str) -> tuple[int, int]:
    period = registered[field]
    if set(period) != {"start_index", "end_index"}:
        raise ExperimentError(f"registered {field} must use return-bar indices")
    return int(period["start_index"]), int(period["end_index"])


def run_registered_xs_search(
    registry: ExperimentRegistry,
    experiment_id: str,
    panel: Mapping[str, Sequence[float]],
    *,
    mode: str = "long_top",
) -> tuple[dict[str, Any], Any]:
    """Run a registered cross-sectional search over an explicit panel."""
    from nirnay.research.experiments.search_adapter import (
        assert_registered_for_search,
    )

    row = assert_registered_for_search(registry, experiment_id)
    registered = row.body
    if mode not in {"long_top", "dollar_neutral"}:
        raise ExperimentError(f"unknown cross-sectional mode: {mode!r}")
    configs = registered["search_space"].get("configs")
    if not isinstance(configs, list) or not configs:
        raise ExperimentError("registered search space has no declared configurations")
    for config in configs:
        if not isinstance(config, dict):
            raise ExperimentError("declared configurations must be objects")
    axes: dict[str, list[Any]] = {}
    for key in sorted({name for config in configs for name in config}):
        values = sorted({config[key] for config in configs}, key=repr)
        axes[key] = values
    if "lookback" not in axes:
        raise ExperimentError("declared configurations must declare lookback values")
    spec = {key: axes[key] for key in ("lookback", "budget", "mode") if key in axes}
    one_way_bps = _declared_one_way_bps(registered)
    validation_start, validation_end = _period_bounds(registered, "validation_period")
    holdout_start, holdout_end = _period_bounds(registered, "holdout_period")
    periods_per_year = float(registered["periods_per_year"])
    panel_size = len(next(iter(panel.values()))) if panel else 0

    def evaluate(config: dict[str, Any]) -> dict[str, Any]:
        from nirnay.research.alpha_search import _score
        from nirnay.research.strategies.cross_sectional import (
            segment_net_returns,
        )

        weights = _full_weights(
            panel, config, default_mode=mode, panel_size=panel_size
        )
        returns = segment_net_returns(
            panel,
            weights,
            validation_start,
            validation_end,
            one_way_bps=one_way_bps,
        )
        mean, _sharpe, p_value = _score(returns, periods_per_year)
        return {
            "validation_net_mean": mean,
            "validation_p_value": p_value,
            "validation_return_series": returns,
        }

    def evaluate_holdout(config: dict[str, Any]) -> dict[str, Any]:
        from nirnay.research.alpha_search import _score
        from nirnay.research.strategies.cross_sectional import (
            segment_net_returns,
        )

        weights = _full_weights(
            panel, config, default_mode=mode, panel_size=panel_size
        )
        returns = segment_net_returns(
            panel,
            weights,
            holdout_start,
            holdout_end,
            one_way_bps=one_way_bps,
        )
        mean, sharpe, p_value = _score(returns, periods_per_year)
        return {
            "holdout_net_mean": mean,
            "holdout_sharpe": sharpe,
            "holdout_p_value": p_value,
            "holdout_observations": len(returns),
        }

    return grid_search(
        spec,
        evaluate,
        registry,
        experiment_id,
        evaluate_holdout=evaluate_holdout,
    )
