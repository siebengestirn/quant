"""Versioned feature-family registry metadata.

The registry declares which feature versions exist, which outputs each
version produces and which declared-configuration parameters it accepts.
It deliberately does not import the compute modules: metadata stays a
pure, cycle-free lookup layer, while ``feature_digest_for`` binds a spec
and a declared configuration into the digest an experiment should record
as its ``feature_digest``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from nirnay.research._canonical import content_hash


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """Declared identity of one versioned feature family."""

    feature_version: str
    family: str
    output_names: tuple[str, ...]
    param_names: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical JSON-shaped spec mapping."""
        return {
            "feature_version": self.feature_version,
            "family": self.family,
            "output_names": list(self.output_names),
            "param_names": list(self.param_names),
        }


FEATURE_SPECS: tuple[FeatureSpec, ...] = (
    FeatureSpec(
        feature_version="statistical.v1",
        family="statistical",
        output_names=("autocorrelation", "skew", "excess_kurtosis"),
        param_names=("window", "lag"),
    ),
    FeatureSpec(
        feature_version="technical.v1",
        family="technical",
        output_names=("sma", "ema_fast", "ema_slow", "ema_spread", "roc", "zscore"),
        param_names=("window", "fast", "slow"),
    ),
    FeatureSpec(
        feature_version="volatility.v1",
        family="volatility",
        output_names=("realized_vol", "parkinson_range", "vol_ratio"),
        param_names=("window", "short_window", "long_window"),
    ),
)


def validate_feature_specs(specs: tuple[FeatureSpec, ...] = FEATURE_SPECS) -> None:
    """Refuse duplicate versions, families or output claims in a registry."""
    if not specs:
        raise ValueError("feature registry must not be empty")
    versions: set[str] = set()
    families: set[str] = set()
    outputs: set[str] = set()
    for spec in specs:
        if not isinstance(spec, FeatureSpec):
            raise ValueError("feature specs must be FeatureSpec instances")
        if not spec.feature_version.strip() or not spec.family.strip():
            raise ValueError("feature spec identity must be non-empty")
        if spec.feature_version in versions:
            raise ValueError(f"duplicate feature_version: {spec.feature_version}")
        if spec.family in families:
            raise ValueError(f"duplicate feature family: {spec.family}")
        versions.add(spec.feature_version)
        families.add(spec.family)
        if not spec.output_names:
            raise ValueError(f"feature spec {spec.feature_version} declares no outputs")
        if len(set(spec.output_names)) != len(spec.output_names):
            raise ValueError(f"feature spec {spec.feature_version} repeats an output")
        if len(set(spec.param_names)) != len(spec.param_names):
            raise ValueError(f"feature spec {spec.feature_version} repeats a parameter")
        claimed = outputs & set(spec.output_names)
        if claimed:
            raise ValueError(
                f"feature outputs claimed by multiple specs: {', '.join(sorted(claimed))}"
            )
        outputs.update(spec.output_names)


def get_feature_spec(feature_version: str) -> FeatureSpec:
    """Return the registered spec for one version or fail closed."""
    validate_feature_specs()
    for spec in FEATURE_SPECS:
        if spec.feature_version == feature_version:
            return spec
    raise ValueError(f"unknown feature_version: {feature_version!r}")


def feature_specs_as_dicts() -> list[dict[str, Any]]:
    """Return all registered specs as canonical mappings sorted by version."""
    validate_feature_specs()
    return [spec.as_dict() for spec in sorted(FEATURE_SPECS, key=lambda s: s.feature_version)]


def spec_digest(spec: FeatureSpec) -> str:
    """Return the content digest binding one spec's declared shape."""
    if not isinstance(spec, FeatureSpec):
        raise ValueError("spec must be a FeatureSpec")
    return content_hash(spec.as_dict())


def feature_digest_for(
    feature_version: str,
    declared_config: Mapping[str, Any] | None = None,
) -> str:
    """Bind a registered spec and declared configuration into one digest."""
    spec = get_feature_spec(feature_version)
    config = {} if declared_config is None else dict(declared_config)
    if not all(isinstance(key, str) for key in config):
        raise ValueError("declared_config keys must be strings")
    return content_hash({"spec": spec.as_dict(), "declared_config": config})
