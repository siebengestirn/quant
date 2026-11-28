#!/usr/bin/env python3
"""Fail-closed experiment registration sinks for offline synthetic research.

Registration is opt-in: sinks never derive their own path and never claim
live qualification. Production REAL_DATA_RESEARCH admission runs in a separate
external verifier service; no sink in this process can accept such a record,
and no evidence or approval callback can be injected to change that. There is
no public low-level registry writer.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from enum import EnumType
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
_provenance = importlib.import_module("data_provenance")
_provenance_research = importlib.import_module("research_provenance")
_git = importlib.import_module("research_git")

ExperimentAuthorization = _provenance.ExperimentAuthorization
REAL_SOURCE_CLASSES = _provenance.REAL_SOURCE_CLASSES
configuration_digest = _provenance.configuration_digest
admission_errors = _provenance_research.admission_errors
BoundDatasetEvidence = _provenance_research.BoundDatasetEvidence

PRODUCTION_ADMISSION_ERROR = (
    "production admission requires an external verifier service and is not "
    "available in this process"
)
SEED = 20261125
TRIALS = 8
_LINEAGE_KEYS = (
    "corporate_action_digest",
    "feature_version_digest",
    "instrument_registry_digest",
)
_SYNTHETIC_AUTHORIZATION = ExperimentAuthorization(
    classification="SIMULATED_MARKET_DATA",
    approved_by="fail-closed",
    reason="analysis-only sink has no real-data authorization",
    approval_reference="NONE",
)
_ALLOWED_EXPERIMENT_CLASSIFICATIONS = frozenset(
    {"SYNTHETIC_OR_UNVERIFIED", "REAL_DATA_RESEARCH"}
)


def _exact_classification(value: Any) -> str:
    """Return a classification only from an exact str or a str-valued Enum.

    A subclass of str can carry a misleading ``value`` attribute while its
    serialized content differs. Only the exact string types accepted here are
    safe to compare and to persist.
    """
    value_type = type(value)
    if value_type is str:
        return value
    if isinstance(value_type, EnumType):
        member_type = type(value.value)
        if member_type is str:
            return value.value
    raise ValueError("classification must be an exact str or str-valued Enum")


def classification_value(value: Any) -> str:
    """Return the plain string value of a classification (enum or str)."""
    return _exact_classification(value)


def _validate_admission(
    record: dict, *, authorization: ExperimentAuthorization
) -> None:
    """Apply the one admission check before accepting a record.

    A real record is refused unconditionally: no local evidence, verifier or
    trust declaration can substitute for the external service. Synthetic
    records are still checked against a real authorization and against any
    offline evidence that would look admissible.
    """
    if not isinstance(record, dict):
        raise ValueError("record must be a dict")
    experiment_class = _exact_classification(
        dict.get(record, "experiment_classification", "SYNTHETIC_OR_UNVERIFIED")
    )
    if experiment_class == "REAL_DATA_RESEARCH":
        raise ValueError(PRODUCTION_ADMISSION_ERROR)
    if (
        _exact_classification(authorization.classification)
        in REAL_SOURCE_CLASSES
    ):
        raise ValueError(
            "real-data authorization cannot register a "
            "SYNTHETIC_OR_UNVERIFIED record"
        )
    candidate = dict(record)
    candidate["experiment_classification"] = "REAL_DATA_RESEARCH"
    if not admission_errors(
        record=candidate, evidence=None, authorization=authorization
    ):
        raise ValueError(
            "SYNTHETIC_OR_UNVERIFIED record has admissible real evidence"
        )


def _append_registry_entry(
    path: Path, record: dict, *, authorization: ExperimentAuthorization
) -> str:
    """Append one authorized entry to the explicit registry FILE.

    Private: callers must go through a sink, which validates admission first.
    Python privacy is not an enforced boundary, so this writer repeats the
    admission check before any I/O.
    """
    # Fail closed before mkdir or file creation: no in-process caller can
    # persist a real-classified record or silently upgrade its classification.
    if not isinstance(record, dict):
        raise ValueError(PRODUCTION_ADMISSION_ERROR)
    if dict.__contains__(record, "experiment_classification"):
        raw_class = dict.get(record, "experiment_classification")
        raw_class_type = type(raw_class)
        if raw_class_type is not str:
            raise ValueError(PRODUCTION_ADMISSION_ERROR)
        experiment_class = _exact_classification(raw_class)
        if (
            experiment_class not in _ALLOWED_EXPERIMENT_CLASSIFICATIONS
            or experiment_class == "REAL_DATA_RESEARCH"
        ):
            raise ValueError(PRODUCTION_ADMISSION_ERROR)
    authorization_class = _exact_classification(authorization.classification)
    if authorization_class in REAL_SOURCE_CLASSES:
        raise ValueError(PRODUCTION_ADMISSION_ERROR)
    identifier = uuid.uuid4().hex
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = dict(record)
    entry["id"] = identifier
    entry["registered_at_utc"] = datetime.now(UTC).isoformat()
    entry["random_seed"] = SEED
    entry["trial_count"] = TRIALS
    if not entry.get("code_commit"):
        entry["code_commit"] = _git.head_commit(
            Path(__file__).resolve().parent.parent
        )
    classification = authorization_class
    entry["authorization_classification"] = classification
    entry["authorization_approved_by"] = authorization.approved_by
    entry["authorization_reason"] = authorization.reason
    entry["approved_by"] = authorization.approved_by
    entry["reason"] = authorization.reason
    entry["authorization"] = {
        "classification": classification,
        "approved_by": authorization.approved_by,
        "reason": authorization.reason,
        "approval_reference": getattr(
            authorization, "approval_reference", "UNKNOWN"
        ),
    }
    line = json.dumps(entry, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return identifier


class ExperimentSink(Protocol):
    """Destination for experiment records; never derives its own path."""

    def append(self, record: dict) -> str:
        """Accept one record and return a registration outcome."""
        ...

    def records(self) -> tuple[dict, ...]:
        """Return an immutable snapshot of the records accepted so far."""
        ...


class NullExperimentSink:
    """Default sink: validates records without performing any I/O."""

    def append(self, record: dict) -> str:
        """Discard the record; registration is opt-in."""
        _validate_admission(record, authorization=_SYNTHETIC_AUTHORIZATION)
        return "NOT_REGISTERED"

    def records(self) -> tuple[dict, ...]:
        """Report the always-empty immutable snapshot of a null sink."""
        return ()


class InMemoryExperimentSink:
    """Non-persistent sink for tests and offline inspection."""

    def __init__(self) -> None:
        """Start with an empty record list."""
        self._records: list[dict] = []

    def append(self, record: dict) -> str:
        """Copy an admitted record into memory and return a local outcome."""
        _validate_admission(record, authorization=_SYNTHETIC_AUTHORIZATION)
        self._records.append(dict(record))
        return f"IN_MEMORY_{len(self._records)}"

    def records(self) -> tuple[dict, ...]:
        """Return an immutable snapshot of the copied records."""
        return tuple(dict(item) for item in self._records)


class FileExperimentSink:
    """Explicit, authorized append-only JSONL registry sink."""

    def __init__(
        self, path: Path, authorization: ExperimentAuthorization
    ) -> None:
        """Bind the sink to one registry file and one authorization."""
        self.path = Path(path)
        self.authorization = authorization

    def append(self, record: dict) -> str:
        """Validate admission before any persistent write."""
        _validate_admission(record, authorization=self.authorization)
        return _append_registry_entry(
            self.path, record, authorization=self.authorization
        )

    def records(self) -> tuple[dict, ...]:
        """Return the immutable snapshot of already persisted entries."""
        if not self.path.is_file():
            return ()
        return tuple(
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )


def experiment_configuration(record: dict) -> dict:
    """Stable, digestible subset of an experiment record."""
    keys = (
        "strategy",
        "dataset_digest",
        "universe_digest",
        "calendar_digest",
        "source_artifact_digest",
        "corporate_action_digest",
        "feature_version_digest",
        "instrument_registry_digest",
        "code_commit",
        "data_classification",
        "experiment_classification",
        "random_seed",
        "trial_count",
        "holdout_status",
    )
    return {key: record.get(key, "UNKNOWN") for key in keys}


def registration_summary(
    sink: ExperimentSink, classifications: list[str]
) -> dict:
    """Audit summary for the sink and the records it was asked to accept."""
    values = [_exact_classification(item) for item in classifications]
    if not values:
        aggregate = "NONE"
    elif all(item == "REAL_DATA_RESEARCH" for item in values):
        aggregate = "REAL_DATA_RESEARCH"
    else:
        aggregate = "SYNTHETIC_OR_UNVERIFIED"
    return {
        "sink": type(sink).__name__,
        "classification": aggregate,
        "records": len(classifications),
    }


def experiment_record(
    name: str,
    dataset: Any,
    stats: dict,
    data_classification: str,
    experiment_classification: str,
) -> dict:
    """Build one fully attributed, digestible synthetic research record.

    An unsigned evidence draft may supply recomputed digests, but it cannot
    make the record admissible as real research in this process.
    """
    data_class = _exact_classification(data_classification)
    experiment_class = _exact_classification(experiment_classification)
    if experiment_class == "REAL_DATA_RESEARCH":
        raise ValueError(PRODUCTION_ADMISSION_ERROR)
    provenance = None if dataset is None else dataset.provenance
    evidence = getattr(dataset, "evidence", None)
    bound = isinstance(evidence, BoundDatasetEvidence)
    record: dict = {
        "strategy": name,
        "dataset": "cache/history" if dataset is None else dataset.source,
        "dataset_digest": (
            evidence.dataset_digest
            if bound
            else ("" if dataset is None else dataset.dataset_digest)
        ),
        "universe_digest": (
            evidence.universe_digest
            if bound
            else ("" if dataset is None else dataset.universe_digest)
        ),
        "calendar_digest": (
            evidence.calendar_digest
            if bound
            else ("" if dataset is None else dataset.calendar_digest)
        ),
        "source_artifact_digest": (
            evidence.source_artifact_digest
            if bound
            else (
                "" if provenance is None else provenance.source_artifact_digest
            )
        ),
        "code_commit": ("UNKNOWN" if dataset is None else dataset.code_version),
        "random_seed": SEED,
        "trial_count": TRIALS,
        "mean_ic": stats["mean_ic"],
        "ic_observations": stats["observations"],
        "holdout_status": "SEALED_NOT_EVALUATED",
        "status": "INCONCLUSIVE",
        "data_classification": data_class,
        "experiment_classification": experiment_class,
    }
    lineage = dict(evidence.lineage_digests) if bound else {}
    for key in _LINEAGE_KEYS:
        if bound:
            if key in lineage:
                record[key] = lineage[key]
        else:
            record[key] = (
                "UNKNOWN" if provenance is None else getattr(provenance, key)
            )
    record["configuration_digest"] = configuration_digest(
        experiment_configuration(record)
    )
    return record
