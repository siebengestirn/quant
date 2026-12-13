"""Versioned strategy registry metadata for research families.

A spec binds a strategy id and family to its kind, long-only capability,
declared parameter names and the code paths whose digest becomes the
experiment ``strategy_code_hash``. Registration-time parameter validation
adopts the bounded alpha-search rules (for example non-negative
thresholds); the pure signal functions keep their own historical checks.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class StrategySpec:
    """Declared identity of one versioned strategy."""

    strategy_id: str
    family: str
    version: str
    kind: str
    long_only: bool | None
    param_names: tuple[str, ...]
    code_paths: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical JSON-shaped spec mapping."""
        return {
            "strategy_id": self.strategy_id,
            "family": self.family,
            "version": self.version,
            "kind": self.kind,
            "long_only": self.long_only,
            "param_names": list(self.param_names),
            "code_paths": list(self.code_paths),
        }


_MOMENTUM_PATH = "python/src/nirnay/research/strategies/momentum.py"
_MEAN_REVERSION_PATH = "python/src/nirnay/research/strategies/mean_reversion.py"
_INIT_PATH = "python/src/nirnay/research/strategies/__init__.py"
_FACTOR_PATH = "python/src/nirnay/research/strategies/factor.py"
_PAIR_PATH = "python/src/nirnay/research/strategies/statistical_arbitrage.py"
_CROSS_SECTIONAL_PATH = "python/src/nirnay/research/strategies/cross_sectional.py"

STRATEGY_SPECS: tuple[StrategySpec, ...] = (
    StrategySpec(
        strategy_id="momentum.v1",
        family="momentum",
        version="v1",
        kind="time_series",
        long_only=True,
        param_names=("lookback", "threshold_bps"),
        code_paths=(_MOMENTUM_PATH,),
    ),
    StrategySpec(
        strategy_id="mean_reversion.v1",
        family="mean_reversion",
        version="v1",
        kind="time_series",
        long_only=True,
        param_names=("lookback", "threshold_bps"),
        code_paths=(_MEAN_REVERSION_PATH,),
    ),
    StrategySpec(
        strategy_id="ema_cross.v1",
        family="ema_cross",
        version="v1",
        kind="time_series",
        long_only=True,
        param_names=("lookback", "threshold_bps", "fast", "slow"),
        code_paths=(_INIT_PATH,),
    ),
    StrategySpec(
        strategy_id="factor_weights.v1",
        family="factor_weights",
        version="v1",
        kind="cross_sectional",
        long_only=False,
        param_names=("budget",),
        code_paths=(_FACTOR_PATH,),
    ),
    StrategySpec(
        strategy_id="pair_spread.v1",
        family="pair_spread",
        version="v1",
        kind="pair",
        long_only=None,
        param_names=("window", "entry_z", "exit_z", "quantity"),
        code_paths=(_PAIR_PATH,),
    ),
    StrategySpec(
        strategy_id="cross_sectional_momentum.v1",
        family="cross_sectional_momentum",
        version="v1",
        kind="cross_sectional",
        long_only=None,
        param_names=("lookback", "budget", "mode"),
        code_paths=(_CROSS_SECTIONAL_PATH,),
    ),
    StrategySpec(
        strategy_id="fixture.ema-cross.v2",
        family="ema_cross",
        version="v2",
        kind="streaming",
        long_only=True,
        param_names=("fast", "slow", "quantity", "min_observations", "aggressive_limit_bps"),
        code_paths=(_INIT_PATH,),
    ),
)


def validate_strategy_specs(
    specs: tuple[StrategySpec, ...] = STRATEGY_SPECS,
) -> None:
    """Refuse duplicate ids or family/kind pairs and unsafe code paths."""
    if not specs:
        raise ValueError("strategy registry must not be empty")
    ids: set[str] = set()
    family_kinds: set[tuple[str, str]] = set()
    for spec in specs:
        if not isinstance(spec, StrategySpec):
            raise ValueError("strategy specs must be StrategySpec instances")
        if not spec.strategy_id.strip() or not spec.family.strip() or not spec.version.strip():
            raise ValueError("strategy spec identity must be non-empty")
        if spec.strategy_id in ids:
            raise ValueError(f"duplicate strategy_id: {spec.strategy_id}")
        key = (spec.family, spec.kind)
        if key in family_kinds:
            raise ValueError(f"duplicate strategy family/kind: {spec.family}/{spec.kind}")
        ids.add(spec.strategy_id)
        family_kinds.add(key)
        if not spec.code_paths:
            raise ValueError(f"strategy spec {spec.strategy_id} declares no code paths")
        for path in spec.code_paths:
            if not path.strip() or path.startswith("/") or ".." in Path(path).parts:
                raise ValueError(f"strategy spec {spec.strategy_id} has unsafe code path")
        if len(set(spec.param_names)) != len(spec.param_names):
            raise ValueError(f"strategy spec {spec.strategy_id} repeats a parameter")


def get_strategy_spec(strategy_id_or_family: str) -> StrategySpec:
    """Resolve a spec by exact id, or by unique family, failing closed."""
    validate_strategy_specs()
    for spec in STRATEGY_SPECS:
        if spec.strategy_id == strategy_id_or_family:
            return spec
    by_family = [spec for spec in STRATEGY_SPECS if spec.family == strategy_id_or_family]
    if len(by_family) == 1:
        return by_family[0]
    if len(by_family) > 1:
        ids = ", ".join(spec.strategy_id for spec in by_family)
        raise ValueError(
            f"ambiguous strategy family {strategy_id_or_family!r}: {ids}; use a strategy_id"
        )
    raise ValueError(f"unknown strategy: {strategy_id_or_family!r}")


def strategy_specs_as_dicts() -> list[dict[str, Any]]:
    """Return all registered specs as canonical mappings sorted by id."""
    validate_strategy_specs()
    return [spec.as_dict() for spec in sorted(STRATEGY_SPECS, key=lambda s: s.strategy_id)]


def _require_int(params: Mapping[str, Any], name: str, *, minimum: int) -> int:
    value = params[name]
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _require_number(params: Mapping[str, Any], name: str) -> float:
    value = params[name]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def validate_strategy_params(spec: StrategySpec, params: Mapping[str, Any]) -> None:
    """Require exactly the declared parameters with registry-level rules."""
    if not isinstance(spec, StrategySpec):
        raise ValueError("spec must be a StrategySpec")
    if not isinstance(params, Mapping):
        raise ValueError("strategy params must be an object")
    declared = set(spec.param_names)
    supplied = set(params)
    if supplied != declared:
        missing = sorted(declared - supplied)
        unknown = sorted(supplied - declared)
        details = []
        if missing:
            details.append(f"missing {', '.join(missing)}")
        if unknown:
            details.append(f"unknown {', '.join(unknown)}")
        raise ValueError(f"strategy params for {spec.strategy_id} are invalid: {'; '.join(details)}")
    if "lookback" in params:
        _require_int(params, "lookback", minimum=2)
    if "window" in params:
        _require_int(params, "window", minimum=2)
    if "threshold_bps" in params and _require_number(params, "threshold_bps") < 0:
        raise ValueError("threshold_bps must be non-negative")
    if "aggressive_limit_bps" in params and _require_number(params, "aggressive_limit_bps") < 0:
        raise ValueError("aggressive_limit_bps must be non-negative")
    fast = _require_int(params, "fast", minimum=2) if "fast" in params else None
    slow = _require_int(params, "slow", minimum=2) if "slow" in params else None
    if fast is not None and slow is not None and slow <= fast:
        raise ValueError("slow must exceed fast")
    if "quantity" in params:
        _require_int(params, "quantity", minimum=1)
    if "budget" in params and _require_number(params, "budget") <= 0:
        raise ValueError("budget must be positive")
    if "mode" in params and params["mode"] not in {"long_top", "dollar_neutral"}:
        raise ValueError("mode must be long_top or dollar_neutral")
    if "entry_z" in params:
        entry_z = _require_number(params, "entry_z")
        if entry_z <= 0:
            raise ValueError("entry_z must be positive")
        if "exit_z" in params:
            exit_z = _require_number(params, "exit_z")
            if exit_z < 0 or exit_z >= entry_z:
                raise ValueError("exit_z must be non-negative and below entry_z")
    if "min_observations" in params and params["min_observations"] is not None:
        _require_int(params, "min_observations", minimum=2)


def strategy_digest_for(
    spec: StrategySpec,
    *,
    root: str | Path | None = None,
) -> str:
    """Digest the spec's declared code paths under ``root``."""
    if not isinstance(spec, StrategySpec):
        raise ValueError("spec must be a StrategySpec")
    from nirnay.research.experiments.reproducibility import environment_digest

    base = Path(root) if root is not None else Path(__file__).resolve().parents[5]
    return environment_digest(list(spec.code_paths), root=base)
