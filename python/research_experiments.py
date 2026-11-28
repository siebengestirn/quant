#!/usr/bin/env python3
"""Fail-closed experiment registration sinks for offline research.

Registration is opt-in: sinks never derive their own path and never claim
live qualification. Every sink checks a record's classification against
verified evidence before accepting it; real-source records additionally
require byte-backed artifacts, a production trust root and verifiable human
approval. There is no public low-level registry writer.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
_provenance = importlib.import_module("data_provenance")
_provenance_research = importlib.import_module("research_provenance")
_git = importlib.import_module("research_git")

ExperimentAuthorization = _provenance.ExperimentAuthorization
REAL_SOURCE_CLASSES = _provenance.REAL_SOURCE_CLASSES
configuration_digest = _provenance.configuration_digest
fail_closed_approval = _provenance.fail_closed_approval
admission_errors = _provenance_research.admission_errors
BoundDatasetEvidence = _provenance_research.BoundDatasetEvidence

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


def classification_value(value: Any) -> str:
    """Return the plain string value of a classification (enum or str)."""
    return getattr(value, "value", value)


def _validate_admission(
    record: dict,
    *,
    evidence: Any,
    authorization: ExperimentAuthorization,
    approval_verifier: Any,
) -> None:
    """Apply the one authoritative admission check before accepting a record.

    ``admission_errors`` is called for every record, including synthetic ones.
    A real record needs an empty error list; a synthetic record is refused when
    it contradicts a real authorization or carries evidence that would itself
    admit a real record.
    """
    errors = admission_errors(
        record=record,
        evidence=evidence,
        authorization=authorization,
        approval_verifier=approval_verifier,
    )
    experiment_class = classification_value(
        record.get("experiment_classification", "SYNTHETIC_OR_UNVERIFIED")
    )
    if experiment_class == "REAL_DATA_RESEARCH":
        if errors:
            raise ValueError(
                "REAL_DATA_RESEARCH record refused: " + "; ".join(errors)
            )
        return
    if (
        classification_value(authorization.classification)
        in REAL_SOURCE_CLASSES
    ):
        raise ValueError(
            "real-data authorization cannot register a "
            "SYNTHETIC_OR_UNVERIFIED record"
        )
    candidate = dict(record)
    candidate["experiment_classification"] = "REAL_DATA_RESEARCH"
    if not admission_errors(
        record=candidate,
        evidence=evidence,
        authorization=authorization,
        approval_verifier=approval_verifier,
    ):
        raise ValueError(
            "SYNTHETIC_OR_UNVERIFIED record has admissible real evidence"
        )


def _append_registry_entry(
    path: Path, record: dict, *, authorization: ExperimentAuthorization
) -> str:
    """Append one authorized entry to the explicit registry FILE.

    Private: callers must go through a sink, which validates admission first.
    """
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
    classification = classification_value(authorization.classification)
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
        _validate_admission(
            record,
            evidence=None,
            authorization=_SYNTHETIC_AUTHORIZATION,
            approval_verifier=fail_closed_approval,
        )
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
        _validate_admission(
            record,
            evidence=None,
            authorization=_SYNTHETIC_AUTHORIZATION,
            approval_verifier=fail_closed_approval,
        )
        self._records.append(dict(record))
        return f"IN_MEMORY_{len(self._records)}"

    def records(self) -> tuple[dict, ...]:
        """Return an immutable snapshot of the copied records."""
        return tuple(dict(item) for item in self._records)


class FileExperimentSink:
    """Explicit, authorized append-only JSONL registry sink."""

    def __init__(
        self,
        path: Path,
        authorization: ExperimentAuthorization,
        *,
        evidence: Any = None,
        approval_verifier: Any = fail_closed_approval,
    ) -> None:
        """Bind the sink to one registry file, authorization and evidence."""
        self.path = Path(path)
        self.authorization = authorization
        self.evidence = evidence
        self.approval_verifier = approval_verifier

    def bind_evidence(
        self, evidence: Any, approval_verifier: Any = None
    ) -> None:
        """Attach verified evidence and, for tests, an approval verifier."""
        self.evidence = evidence
        if approval_verifier is not None:
            self.approval_verifier = approval_verifier

    def append(self, record: dict) -> str:
        """Validate admission before any persistent write."""
        _validate_admission(
            record,
            evidence=self.evidence,
            authorization=self.authorization,
            approval_verifier=self.approval_verifier,
        )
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
    if not classifications:
        aggregate = "NONE"
    elif all(item == "REAL_DATA_RESEARCH" for item in classifications):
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
    """Build one fully attributed, digestible experiment record.

    When the dataset carries bound evidence, the evidence's recomputed digests
    replace every declared digest string, including lineage digests.
    """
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
        "data_classification": data_classification,
        "experiment_classification": experiment_classification,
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
