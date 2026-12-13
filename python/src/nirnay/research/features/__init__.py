"""Feature lineage and pure, causal feature computation.

The declarative lineage contract is re-exported alongside the tested entry
points for declaring a feature-generation version. The technical, volatility
and statistical modules compute deterministic research features from synthetic
bars; they claim no alpha, data rights or live readiness.
"""

from __future__ import annotations

import hashlib

from nirnay.research.features._common import (
    FeatureBatch,
    FeatureRow,
    OhlcvBar,
    batch_as_dict,
    definition_digest,
)
from nirnay.research.features.lineage import (
    FeatureLineage,
    assert_feature_lineage,
    feature_lineage_digest,
    feature_lineage_from_dict,
    validate_feature_lineage,
)
from nirnay.research.features.registry import (
    FEATURE_SPECS,
    FeatureSpec,
    feature_digest_for,
    feature_specs_as_dicts,
    get_feature_spec,
    spec_digest,
    validate_feature_specs,
)
from nirnay.research.features.statistical import compute_statistical
from nirnay.research.features.technical import compute_technical
from nirnay.research.features.volatility import compute_volatility


def feature_definition_digest(source: bytes) -> str:
    """Digest the exact bytes of a feature definition for lineage declaration."""
    if not isinstance(source, bytes) or not source:
        raise ValueError("feature definition source must be non-empty bytes")
    return hashlib.sha256(source).hexdigest()


__all__ = [
    "FEATURE_SPECS",
    "FeatureBatch",
    "FeatureLineage",
    "FeatureRow",
    "FeatureSpec",
    "OhlcvBar",
    "assert_feature_lineage",
    "batch_as_dict",
    "compute_statistical",
    "compute_technical",
    "compute_volatility",
    "definition_digest",
    "feature_definition_digest",
    "feature_digest_for",
    "feature_lineage_digest",
    "feature_specs_as_dicts",
    "get_feature_spec",
    "spec_digest",
    "validate_feature_specs",
    "feature_lineage_from_dict",
    "validate_feature_lineage",
]
