"""Strategy registry metadata and signal equivalence tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from nirnay.research.alpha_search import AlphaConfig, _signals
from nirnay.research.strategies import signals_for_family
from nirnay.research.strategies.registry import (
    STRATEGY_SPECS,
    get_strategy_spec,
    strategy_digest_for,
    validate_strategy_params,
    validate_strategy_specs,
)


def _series() -> list[float]:
    values: list[float] = []
    current = 100.0
    for index in range(40):
        current += ((index * 7) % 5) - 2.0
        values.append(current)
    return values


def test_registered_specs_validate_and_resolve():
    validate_strategy_specs()
    ids = {spec.strategy_id for spec in STRATEGY_SPECS}
    assert {
        "momentum.v1",
        "mean_reversion.v1",
        "ema_cross.v1",
        "factor_weights.v1",
        "pair_spread.v1",
        "fixture.ema-cross.v2",
    } <= ids
    assert get_strategy_spec("momentum.v1").family == "momentum"
    assert get_strategy_spec("momentum").strategy_id == "momentum.v1"
    assert get_strategy_spec("fixture.ema-cross.v2").kind == "streaming"
    with pytest.raises(ValueError, match="ambiguous strategy family"):
        get_strategy_spec("ema_cross")
    with pytest.raises(ValueError, match="unknown strategy"):
        get_strategy_spec("nope.v1")
    duplicate = STRATEGY_SPECS[0]
    with pytest.raises(ValueError, match="duplicate strategy_id"):
        validate_strategy_specs((duplicate, duplicate))


def test_strategy_params_enforce_declared_rules():
    momentum = get_strategy_spec("momentum.v1")
    validate_strategy_params(momentum, {"lookback": 5, "threshold_bps": 0.0})
    for broken in (
        {"lookback": 5},
        {"lookback": 5, "threshold_bps": 0.0, "extra": 1},
        {"lookback": True, "threshold_bps": 0.0},
        {"lookback": 1, "threshold_bps": 0.0},
        {"lookback": 5, "threshold_bps": -1.0},
    ):
        with pytest.raises(ValueError):
            validate_strategy_params(momentum, broken)
    ema = get_strategy_spec("ema_cross.v1")
    validate_strategy_params(
        ema, {"lookback": 10, "threshold_bps": 0.0, "fast": 3, "slow": 10}
    )
    with pytest.raises(ValueError, match="slow must exceed fast"):
        validate_strategy_params(
            ema, {"lookback": 10, "threshold_bps": 0.0, "fast": 10, "slow": 10}
        )
    pair = get_strategy_spec("pair_spread.v1")
    with pytest.raises(ValueError, match="below entry_z"):
        validate_strategy_params(
            pair, {"window": 20, "entry_z": 1.0, "exit_z": 1.0, "quantity": 1}
        )
    factor = get_strategy_spec("factor_weights.v1")
    with pytest.raises(ValueError, match="budget must be positive"):
        validate_strategy_params(factor, {"budget": 0.0})


def test_strategy_digest_binds_declared_code_paths(tmp_path: Path):
    spec = get_strategy_spec("momentum.v1")
    target = tmp_path / spec.code_paths[0]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("synthetic strategy code v1\n", encoding="utf-8")
    first = strategy_digest_for(spec, root=tmp_path)
    assert first == strategy_digest_for(spec, root=tmp_path)
    target.write_text("synthetic strategy code v2\n", encoding="utf-8")
    assert strategy_digest_for(spec, root=tmp_path) != first
    renamed = replace(spec, strategy_id="momentum.v9")
    assert renamed.strategy_id == "momentum.v9"


def test_signals_for_family_matches_alpha_search_and_is_causal():
    series = _series()
    momentum_config = AlphaConfig("momentum", lookback=5, threshold_bps=10.0)
    assert signals_for_family(
        series, "momentum", lookback=5, threshold_bps=10.0
    ) == _signals(series, momentum_config)
    reversion_config = AlphaConfig("mean_reversion", lookback=5, threshold_bps=50.0)
    assert signals_for_family(
        series, "mean_reversion", lookback=5, threshold_bps=50.0
    ) == _signals(series, reversion_config)
    ema_config = AlphaConfig("ema_cross", lookback=10, fast=3, slow=10)
    public_ema = signals_for_family(series, "ema_cross", fast=3, slow=10)
    assert public_ema == _signals(series, ema_config)
    extended = series + [1000.0]
    assert signals_for_family(extended, "ema_cross", fast=3, slow=10)[:-1] == public_ema
    assert signals_for_family(
        extended, "momentum", lookback=5, threshold_bps=10.0
    )[:-1] == _signals(series, momentum_config)
    with pytest.raises(ValueError, match="unknown signal family"):
        signals_for_family(series, "unknown_family")
