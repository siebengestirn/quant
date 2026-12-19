"""Bind frozen walk-forward calibration artifacts to admitted forecast panels.

The training series is deterministically re-derived from the verified panel:
each causal cross-sectional score at bar ``t`` is paired with that instrument's
return ending at ``t + 1`` in time-major order. A calibration artifact is
accepted only after complete source-data recomputation and report verification.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from nirnay.research.experiments.schema import content_hash
from nirnay.research.features.admitted import VerifiedFeaturePanel
from nirnay.research.strategies.cross_sectional import xs_scores
from nirnay.research.walk_forward import verify_walk_forward_calibration

_ALIGNMENT = "xs_score_t_to_forward_return_t_plus_1_time_major_v1"


def calibration_training_series(
    panel: VerifiedFeaturePanel, *, lookback: int
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """Derive causal scores and next-bar returns only from a verified panel."""
    if not isinstance(panel, VerifiedFeaturePanel):
        raise ValueError("calibration requires a VerifiedFeaturePanel")
    panel.verify()
    score_rows = xs_scores(panel.as_mapping(), lookback=lookback)
    if len(score_rows) < 2:
        raise ValueError("calibration requires score and forward-return rows")
    instruments = panel.instruments
    scores: list[float] = []
    returns: list[float] = []
    for score_index in range(len(score_rows) - 1):
        panel_index = lookback + score_index
        for instrument_index, name in enumerate(instruments):
            scores.append(float(score_rows[score_index][name]))
            start = panel.values[instrument_index][panel_index]
            end = panel.values[instrument_index][panel_index + 1]
            returns.append(end / start - 1.0)
    return tuple(scores), tuple(returns)


def calibration_source_lineage(
    panel: VerifiedFeaturePanel, *, lookback: int
) -> dict[str, Any]:
    """Return the mandatory dataset, feature and alignment lineage block."""
    if not isinstance(panel, VerifiedFeaturePanel):
        raise ValueError("calibration requires a VerifiedFeaturePanel")
    return {
        "dataset_snapshot_sha256": panel.snapshot_digest(),
        "verified_panel_sha256": panel.digest(),
        "dataset_version": panel.source_snapshot.dataset_version,
        "feature_digest": panel.feature_digest,
        "score_lookback": lookback,
        "alignment": _ALIGNMENT,
    }


@dataclass(frozen=True, slots=True)
class WalkForwardAlphaCalibration:
    """One independently verified, frozen walk-forward model window."""

    _report: Mapping[str, Any]
    window_index: int
    _source_lineage: Mapping[str, Any]
    _panel: VerifiedFeaturePanel
    lookback: int

    def __post_init__(self) -> None:
        if type(self.window_index) is not int or self.window_index < 0:
            raise ValueError("calibration window_index must be non-negative")
        if type(self.lookback) is not int or self.lookback < 2:
            raise ValueError("calibration lookback must be an integer >= 2")
        scores, returns = calibration_training_series(
            self._panel, lookback=self.lookback
        )
        verify_walk_forward_calibration(
            self._report,
            expected_report_sha256=self._report["report_sha256"],
            scores=scores,
            forward_returns=returns,
        )
        required = calibration_source_lineage(
            self._panel, lookback=self.lookback
        )
        for name, value in required.items():
            if self._source_lineage.get(name) != value:
                raise ValueError(f"calibration lineage {name} mismatch")
        windows = self._report.get("windows")
        if not isinstance(windows, list) or self.window_index >= len(windows):
            raise ValueError("calibration window_index is outside the report")
        if content_hash(self._source_lineage) != content_hash(
            self._report["input_lineage"]["source"]
        ):
            raise ValueError("calibration source lineage digest mismatch")

    @classmethod
    def create(
        cls,
        *,
        panel: VerifiedFeaturePanel,
        lookback: int,
        report: Mapping[str, Any],
        expected_report_sha256: str,
        window_index: int,
    ) -> WalkForwardAlphaCalibration:
        """Recompute and verify one frozen model from admitted panel history."""
        if not isinstance(report, Mapping):
            raise ValueError("calibration report must be a mapping")
        scores, returns = calibration_training_series(panel, lookback=lookback)
        verify_walk_forward_calibration(
            report,
            expected_report_sha256=expected_report_sha256,
            scores=scores,
            forward_returns=returns,
        )
        required = calibration_source_lineage(panel, lookback=lookback)
        source = report.get("input_lineage", {}).get("source")
        if not isinstance(source, Mapping):
            raise ValueError("calibration source lineage is missing")
        for name, value in required.items():
            if source.get(name) != value:
                raise ValueError(f"calibration lineage {name} mismatch")
        return cls(
            _report=copy.deepcopy(report),
            window_index=window_index,
            _source_lineage=copy.deepcopy(source),
            _panel=panel,
            lookback=lookback,
        )

    @property
    def source_snapshot_digest(self) -> str:
        """Return the admitted snapshot digest pinned during calibration."""
        return self._source_lineage["dataset_snapshot_sha256"]

    @property
    def verified_panel_digest(self) -> str:
        """Return the verified panel digest pinned during calibration."""
        return self._source_lineage["verified_panel_sha256"]

    @property
    def window(self) -> Mapping[str, Any]:
        """Return the immutable frozen report window."""
        return self._report["windows"][self.window_index]

    @property
    def model(self) -> Mapping[str, Any]:
        """Return the frozen affine calibration parameters."""
        return self.window["model"]

    def expected_alpha(self, scores: tuple[float, ...]) -> tuple[float, ...]:
        """Apply frozen parameters without fitting on forecast observations."""
        model = self.model
        return tuple(
            model["intercept"] + model["slope"] * score for score in scores
        )

    def uncertainty(
        self, instruments: tuple[str, ...], scores: tuple[float, ...]
    ) -> dict[str, dict[str, float]]:
        """Return per-instrument frozen prediction uncertainty."""
        if len(instruments) != len(scores):
            raise ValueError("calibration scores must match instruments")
        model = self.model
        count = model["training_observations"]
        centered = model["score_centered_sum_squares"]
        residual_variance = model["residual_standard_error"] ** 2
        result = {}
        for name, score in zip(instruments, scores, strict=True):
            prediction = model["intercept"] + model["slope"] * score
            leverage = (
                1.0 / count + (score - model["score_mean"]) ** 2 / centered
            )
            result[name] = {
                "expected_forward_return": prediction,
                "mean_standard_error": (residual_variance * leverage) ** 0.5,
                "prediction_standard_error": (
                    residual_variance * (1.0 + leverage)
                )
                ** 0.5,
            }
        return result

    def receipt_fields(self) -> dict[str, Any]:
        """Return the complete model, training and report binding receipt."""
        window = self.window
        return {
            "calibration_id": self._report["calibration_id"],
            "method": self._report["method"],
            "report_sha256": self._report["report_sha256"],
            "final_receipt_sha256": self._report["final_receipt_sha256"],
            "window_index": self.window_index,
            "split": dict(window["split"]),
            "model": dict(self.model),
            "model_sha256": window["model_sha256"],
            "train_lineage": dict(window["train_lineage"]),
            "source_lineage": dict(self._source_lineage),
            "uses_final_holdout": self._report["uses_final_holdout"],
            "status": "frozen_training_only_calibration",
        }
