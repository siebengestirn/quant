#!/usr/bin/env python3
"""Fail-closed binding of verified capture artifacts to research evidence.

A declared hash is not evidence. SHA-256 proves integrity, not origin: a
matching digest only shows that bytes are identical to a previously stored
artifact. No production REAL_DATA_RESEARCH artifact exists in this release,
and temporary test trust roots cannot grant production status. Real research
admission therefore requires byte-backed manifests under the governed trust
root, the weakest parent classification, and an approval verifier that fails
closed when no external approval system is available. Verification capability
is an import-time secret: artifacts cannot assert it by construction, and no
caller may override the governed production root.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import secrets
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
_provenance = importlib.import_module("data_provenance")

ROOT = Path(__file__).resolve().parent.parent
PRODUCTION_TRUST_ROOT = ROOT / "reference-data" / "capture-trust"
_VERIFIER_TOKEN = secrets.token_hex(16)

UNKNOWN = _provenance.UNKNOWN
MANDATORY_PROVENANCE_FIELDS = _provenance.MANDATORY_PROVENANCE_FIELDS
DataClassification = _provenance.DataClassification
REAL_SOURCE_CLASSES = _provenance.REAL_SOURCE_CLASSES
is_sha256_hex = _provenance.is_sha256_hex
weakest_classification = _provenance.weakest_classification

KNOWN_CLASSIFICATIONS = frozenset(item.value for item in DataClassification)
ALLOWED_SOURCE_HOSTS = frozenset(
    {
        "api.upstox.com",
        "api-sandbox.upstox.com",
        "api.fyers.in",
        "public.fyers.in",
        "www.nseindia.in",
        "nseindia.com",
    }
)
_PATH_FIELDS = ("raw_path", "decoded_path")
_DIGEST_FIELDS = ("raw_sha256", "decoded_sha256")
_INTEGER_FIELDS = ("http_status", "content_length")
_NON_STRING_FIELDS = (
    _DIGEST_FIELDS
    + _INTEGER_FIELDS
    + (
        "parent_artifact_digests",
        "request_parameters",
    )
)
_STRING_FIELDS = tuple(
    key for key in MANDATORY_PROVENANCE_FIELDS if key not in _NON_STRING_FIELDS
)
_LINEAGE_KEYS = frozenset(
    {
        "corporate_action_digest",
        "feature_version_digest",
        "instrument_registry_digest",
    }
)


@dataclass(frozen=True)
class _CapturedFields:
    """Capture fields that must be observed, never inferred."""

    artifact_id: str
    classification: str
    provider_or_exchange: str
    source_url: str
    capture_timestamp_utc: str
    provider_updated_timestamp: str
    market_date: str
    request_parameters: Any
    http_status: int
    content_type: str
    content_length: int
    etag: str


@dataclass(frozen=True)
class VerifiedArtifact(_CapturedFields):
    """One capture artifact backed by actual bytes and a manifest digest."""

    last_modified: str
    raw_sha256: str
    decoded_sha256: str
    schema_version: str
    fetcher_commit: str
    transformation_version: str
    parent_artifact_digests: tuple[str, ...]
    parent_classifications: tuple[str, ...]
    licensing_and_retention_status: str
    manifest_digest: str
    verification_token: str = ""
    trust_root: str = ""
    verification_status: str = "VERIFIED"


@dataclass(frozen=True)
class BoundDatasetEvidence:
    """Evidence recomputed from the data actually presented for analysis."""

    dataset_digest: str
    universe_digest: str
    calendar_digest: str
    source_artifact_id: str
    source_artifact_digest: str
    parent_artifact_ids: tuple[str, ...]
    parent_classifications: tuple[str, ...]
    effective_classification: str
    lineage_digests: tuple[tuple[str, str], ...]
    trust_root_is_production: bool
    verification_tokens: tuple[str, ...]
    verification_status: str


def is_production_trust_root(
    path: Path | None, root: Path = PRODUCTION_TRUST_ROOT
) -> bool:
    """Return True when a path is the governed root or lies beneath it."""
    if path is None:
        return False
    try:
        candidate = Path(path).resolve()
        base = Path(root).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return candidate == base or candidate.is_relative_to(base)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse a JSON object that declares the same key more than once."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate manifest key: {key}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    """Refuse NaN and Infinity, which are not canonical JSON values."""
    raise ValueError(f"non-finite JSON constant: {value}")


def _strict_manifest(data: bytes) -> dict[str, Any]:
    """Parse one canonical JSON object with no duplicate or non-finite data."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("manifest is not UTF-8 JSON") from exc
    record = json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_non_finite,
    )
    if not isinstance(record, dict):
        raise ValueError("manifest must be a JSON object")
    return record


def _required_string(record: Mapping[str, Any], key: str) -> str:
    """Return a declared string; UNKNOWN is the only unobserved value."""
    value = record[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty string or UNKNOWN")
    return value


def _required_integer(record: Mapping[str, Any], key: str) -> int:
    """Return a genuine non-negative JSON integer, never a bool or string."""
    value = record[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{key} must be a non-negative integer")
    return value


def _validated_source_url(value: str) -> str:
    """Require HTTPS, an allowlisted host, and no credentials/query/fragment."""
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise ValueError(f"source_url must use HTTPS: {value!r}")
    if parts.hostname not in ALLOWED_SOURCE_HOSTS:
        raise ValueError(
            f"source_url host is not allowlisted: {parts.hostname!r}"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError("source_url must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("source_url must not contain a query or fragment")
    return value


def _validated_digests(record: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """Return parent digests that are each 64-hex or the UNKNOWN sentinel."""
    value = record[key]
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{key} must be a list of digests")
    result = []
    for item in value:
        if item == UNKNOWN or is_sha256_hex(item):
            result.append(item)
            continue
        raise ValueError(f"invalid digest in {key}: {item!r}")
    return tuple(result)


def _validated_parent_classes(record: Mapping[str, Any]) -> tuple[str, ...]:
    """Return parent classifications from the known vocabulary or UNKNOWN."""
    value = record["parent_classifications"]
    if not isinstance(value, (list, tuple)):
        raise ValueError("parent_classifications must be a list")
    result = []
    for item in value:
        if not isinstance(item, str) or (
            item not in KNOWN_CLASSIFICATIONS and item != UNKNOWN
        ):
            raise ValueError(f"unknown parent_classification: {item!r}")
        result.append(item)
    return tuple(result)


def _contained_path(target: Path, root: Path, label: str) -> Path:
    """Resolve a path and require strict containment under a root."""
    base = root.resolve()
    resolved = target.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise ValueError(f"{label} must be strictly contained under {base}")
    return resolved


def _artifact_file(root: Path, value: Any, label: str) -> Path:
    """Resolve a relative manifest path strictly inside the artifact root."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a relative path")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or "\\" in value:
        raise ValueError(
            f"{label} must be a relative path without traversal: {value!r}"
        )
    target = _contained_path(root / relative, root, label)
    if not target.is_file():
        raise ValueError(f"{label} does not refer to a file: {value!r}")
    return target


def _verified_bytes(path: Path, expected: str, label: str) -> bytes:
    """Read actual bytes and require their SHA-256 to match the manifest."""
    payload = path.read_bytes()
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        raise ValueError(
            f"{label} sha256 mismatch: computed {actual}, manifest {expected}"
        )
    return payload


def verify_capture_artifact(
    manifest_path: Path, artifact_root: Path, trust_root: Path
) -> VerifiedArtifact:
    """Verify one manifest and its bytes; fail closed on any inconsistency."""
    resolved_root = Path(trust_root).resolve()
    manifest_file = _contained_path(
        Path(manifest_path), resolved_root, "manifest_path"
    )
    base = Path(artifact_root).resolve()
    if not base.is_dir():
        raise ValueError(f"artifact_root is not a directory: {base}")
    manifest_bytes = manifest_file.read_bytes()
    record = _strict_manifest(manifest_bytes)
    for key in MANDATORY_PROVENANCE_FIELDS:
        if key not in record:
            raise ValueError(f"missing mandatory field: {key}")
        if record[key] is None:
            raise ValueError(f"unobserved field {key} must be UNKNOWN")
    for key in _PATH_FIELDS + ("parent_classifications",):
        if key not in record or record[key] is None:
            raise ValueError(f"missing manifest field: {key}")
    classification = _required_string(record, "data_classification")
    if classification not in KNOWN_CLASSIFICATIONS:
        raise ValueError(f"unknown data_classification: {classification!r}")
    source_url = _validated_source_url(_required_string(record, "source_url"))
    for key in _STRING_FIELDS:
        _required_string(record, key)
    http_status = _required_integer(record, "http_status")
    content_length = _required_integer(record, "content_length")
    parent_digests = _validated_digests(record, "parent_artifact_digests")
    parent_classes = _validated_parent_classes(record)
    raw_path = _artifact_file(base, record["raw_path"], "raw_path")
    decoded_path = _artifact_file(base, record["decoded_path"], "decoded_path")
    raw = _verified_bytes(
        raw_path, _required_string(record, "raw_sha256"), "raw_path"
    )
    _verified_bytes(
        decoded_path, _required_string(record, "decoded_sha256"), "decoded_path"
    )
    if len(raw) != content_length:
        raise ValueError(
            f"content_length mismatch: actual {len(raw)}, "
            f"manifest {content_length}"
        )
    return VerifiedArtifact(
        artifact_id=_required_string(record, "artifact_id"),
        classification=classification,
        provider_or_exchange=_required_string(record, "provider_or_exchange"),
        source_url=source_url,
        capture_timestamp_utc=_required_string(record, "capture_timestamp_utc"),
        provider_updated_timestamp=_required_string(
            record, "provider_updated_timestamp"
        ),
        market_date=_required_string(record, "market_date"),
        request_parameters=record["request_parameters"],
        http_status=http_status,
        content_type=_required_string(record, "content_type"),
        content_length=content_length,
        etag=_required_string(record, "etag"),
        last_modified=_required_string(record, "last_modified"),
        raw_sha256=_required_string(record, "raw_sha256"),
        decoded_sha256=_required_string(record, "decoded_sha256"),
        schema_version=_required_string(record, "schema_version"),
        fetcher_commit=_required_string(record, "fetcher_commit"),
        transformation_version=_required_string(
            record, "transformation_version"
        ),
        parent_artifact_digests=parent_digests,
        parent_classifications=parent_classes,
        licensing_and_retention_status=_required_string(
            record, "licensing_and_retention_status"
        ),
        manifest_digest=hashlib.sha256(manifest_bytes).hexdigest(),
        verification_token=_VERIFIER_TOKEN,
        trust_root=str(resolved_root),
    )


def _lineage_pairs(
    lineage: Mapping[str, str] | None,
) -> tuple[tuple[str, str], ...]:
    """Validate lineage digests and store them in deterministic key order."""
    if lineage is None:
        return ()
    pairs: list[tuple[str, str]] = []
    for key, value in lineage.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"invalid lineage key: {key!r}")
        if not isinstance(value, str) or (
            value != UNKNOWN and not is_sha256_hex(value)
        ):
            raise ValueError(f"invalid lineage digest for {key}: {value!r}")
        pairs.append((key, value))
    return tuple(sorted(pairs))


def bind_dataset_evidence(
    history: Any,
    *,
    source_artifact: VerifiedArtifact,
    universe_artifact: VerifiedArtifact,
    calendar_artifact: VerifiedArtifact,
    universe_records: Any,
    calendar_records: Any,
    canonical_digest: Callable[[Any], str],
    lineage: Mapping[str, str] | None = None,
) -> BoundDatasetEvidence:
    """Bind the actual history and records to byte-verified artifacts."""
    dataset_digest = canonical_digest(history)
    universe_digest = canonical_digest(universe_records)
    calendar_digest = canonical_digest(calendar_records)
    for label, digest, artifact in (
        ("universe", universe_digest, universe_artifact),
        ("calendar", calendar_digest, calendar_artifact),
    ):
        if digest != artifact.decoded_sha256:
            raise ValueError(
                f"{label} digest does not match verified artifact: "
                f"computed {digest}, verified {artifact.decoded_sha256}"
            )
    artifacts = (source_artifact, universe_artifact, calendar_artifact)
    parent_classes = tuple(
        item
        for artifact in artifacts
        for item in artifact.parent_classifications
    )
    effective = weakest_classification(
        [artifact.classification for artifact in artifacts]
        + list(parent_classes)
    )
    production_root = str(PRODUCTION_TRUST_ROOT.resolve())
    verified = all(
        artifact.verification_status == "VERIFIED"
        and artifact.verification_token == _VERIFIER_TOKEN
        for artifact in artifacts
    )
    return BoundDatasetEvidence(
        dataset_digest=dataset_digest,
        universe_digest=universe_digest,
        calendar_digest=calendar_digest,
        source_artifact_id=source_artifact.artifact_id,
        source_artifact_digest=source_artifact.decoded_sha256,
        parent_artifact_ids=tuple(
            dict.fromkeys(artifact.artifact_id for artifact in artifacts)
        ),
        parent_classifications=parent_classes,
        effective_classification=effective,
        lineage_digests=_lineage_pairs(lineage),
        trust_root_is_production=all(
            artifact.trust_root == production_root
            and artifact.verification_token == _VERIFIER_TOKEN
            for artifact in artifacts
        ),
        verification_tokens=tuple(
            artifact.verification_token for artifact in artifacts
        ),
        verification_status="VERIFIED" if verified else "UNVERIFIED",
    )


def _value(value: Any) -> Any:
    """Normalize an enum member or plain declaration to its scalar value."""
    return getattr(value, "value", value)


def _record_lineage(record: Mapping[str, Any]) -> dict[str, str]:
    """Collect explicit or top-level lineage digests from a record."""
    lineage = {
        key: str(value)
        for key, value in record.items()
        if key in _LINEAGE_KEYS and value is not None
    }
    nested = record.get("lineage_digests", record.get("lineage"))
    if isinstance(nested, Mapping):
        lineage.update({str(key): str(value) for key, value in nested.items()})
    return lineage


def admission_errors(
    *,
    record: Mapping[str, Any],
    evidence: BoundDatasetEvidence | None,
    authorization: Any,
    approval_verifier: Callable[[str], bool],
) -> list[str]:
    """Return sorted, precise reasons a record is not admissible as real."""
    errors: list[str] = []
    experiment_class = _value(record.get("experiment_classification", UNKNOWN))
    if experiment_class != "REAL_DATA_RESEARCH":
        errors.append(
            "experiment_classification must be REAL_DATA_RESEARCH, "
            f"got {experiment_class!r}"
        )
    if evidence is None:
        errors.append("REAL_DATA_RESEARCH requires bound dataset evidence")
    else:
        if evidence.verification_status != "VERIFIED":
            errors.append(
                "evidence verification status is "
                f"{evidence.verification_status!r}, not VERIFIED"
            )
        tokens = evidence.verification_tokens
        if len(tokens) != 3 or any(
            token != _VERIFIER_TOKEN for token in tokens
        ):
            errors.append(
                "evidence verification tokens are not from the trusted verifier"
            )
        if not evidence.trust_root_is_production:
            errors.append("REAL_DATA_RESEARCH requires a production trust root")
        if evidence.effective_classification not in REAL_SOURCE_CLASSES:
            errors.append(
                "evidence classification is not a real source: "
                f"{evidence.effective_classification!r}"
            )
        expected = (
            ("dataset_digest", evidence.dataset_digest),
            ("universe_digest", evidence.universe_digest),
            ("calendar_digest", evidence.calendar_digest),
            ("source_artifact_digest", evidence.source_artifact_digest),
        )
        for key, value in expected:
            actual = record.get(key, UNKNOWN)
            if actual != value:
                errors.append(
                    f"{key} mismatch: record={actual!r}, recomputed={value!r}"
                )
        recorded = _record_lineage(record)
        verified = dict(evidence.lineage_digests)
        if recorded != verified:
            errors.append(
                f"lineage digests mismatch: record={recorded!r}, "
                f"evidence={verified!r}"
            )
    author_class = _value(getattr(authorization, "classification", UNKNOWN))
    if author_class not in REAL_SOURCE_CLASSES:
        errors.append(
            f"authorization classification is not a real source: "
            f"{author_class!r}"
        )
    reference = getattr(authorization, "approval_reference", UNKNOWN)
    if not isinstance(reference, str) or not reference.strip():
        errors.append("approval_reference must be a non-empty string")
    elif approval_verifier(reference) is not True:
        errors.append(f"approval verifier rejected reference {reference!r}")
    return sorted(errors)
