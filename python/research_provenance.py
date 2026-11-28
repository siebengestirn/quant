#!/usr/bin/env python3
"""Offline provenance verification and a future external attestation library.

This module is OFFLINE verification only. It cannot grant REAL_DATA_RESEARCH;
production admission is external and unavailable in this build.

A declared hash is not evidence. SHA-256 proves integrity, not origin: a
matching digest only shows that bytes are identical to a previously stored
artifact. Production REAL_DATA_RESEARCH admission runs in a separate external
verifier service; this module holds no token, trust root or approval capability
an in-process caller could present. ``verify_capture_artifact`` and
``bind_dataset_evidence`` build unsigned, offline drafts. The HMAC helpers below
are for a future service that holds its key in the environment, never in the
repository. ``verify_transformation_chain`` proves that the analysed bytes came
from the captured raw bytes through a deterministic normalisation.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
_provenance = importlib.import_module("data_provenance")

ROOT = Path(__file__).resolve().parent.parent
PRODUCTION_TRUST_ROOT = ROOT / "reference-data" / "capture-trust"
ATTESTATION_KEY_ENV = "QUANT_RESEARCH_ATTESTATION_KEY"
_ATTESTATION_DECISION = "ADMIT_REAL_DATA_RESEARCH"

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
        "api-t1.fyers.in",
    }
)
_CREDENTIAL_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "app_id",
        "key",
        "secret",
        "password",
        "auth",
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


def load_attestation_key() -> bytes | None:
    """Read a 64-hex HMAC key from the environment; fail closed otherwise."""
    value = os.environ.get(ATTESTATION_KEY_ENV, "")
    if not is_sha256_hex(value):
        return None
    return bytes.fromhex(value)


def _attestation_key(key: bytes) -> bytes:
    """Require the 32 raw bytes produced by ``load_attestation_key``."""
    if isinstance(key, bytes) and len(key) == 32:
        return key
    raise ValueError("attestation key must be 32 bytes from the environment")


def _canonical_bytes(payload: Any) -> bytes:
    """Serialize one payload as strict canonical UTF-8 JSON bytes."""
    try:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("payload is not canonical JSON") from exc


def sign_attestation(payload: Any, key: bytes) -> str:
    """Sign canonical JSON with HMAC-SHA256 using an environment-held key."""
    return hmac.new(
        _attestation_key(key), _canonical_bytes(payload), hashlib.sha256
    ).hexdigest()


def verify_attestation(payload: Any, signature: str, key: bytes | None) -> bool:
    """Verify one signature in constant time; a missing key cannot verify."""
    if key is None:
        return False
    if not isinstance(signature, str) or not is_sha256_hex(signature):
        return False
    try:
        expected = sign_attestation(payload, key)
    except ValueError:
        return False
    return hmac.compare_digest(expected, signature.lower())


def _payload_digest(payload: Any) -> str:
    """Return the canonical SHA-256 digest binding an attestation to data."""
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def verify_transformation_chain(
    raw_bytes: bytes,
    canonical_bytes: bytes,
    normalise: Callable[[bytes], bytes],
    canonical_digest: Callable[[bytes], str],
    expected_digest: str,
) -> str:
    """Recompute a digest through the declared raw-to-canonical transform.

    The supplied normalisation must reproduce the analysed canonical bytes
    from the captured raw bytes before their digest can match the expectation.
    Unrelated raw bytes therefore cannot inherit a dataset's digest.
    """
    if not isinstance(raw_bytes, bytes) or not isinstance(
        canonical_bytes, bytes
    ):
        raise ValueError("raw_bytes and canonical_bytes must be bytes")
    transformed = normalise(raw_bytes)
    if not isinstance(transformed, bytes):
        raise ValueError("normalise must return bytes")
    if transformed != canonical_bytes:
        raise ValueError(
            "transformation chain mismatch: normalised raw bytes do not "
            "match canonical bytes"
        )
    computed = canonical_digest(canonical_bytes)
    if not is_sha256_hex(computed):
        raise ValueError("canonical digest is not a SHA-256 hex digest")
    if computed != expected_digest:
        raise ValueError(
            f"transformation chain digest mismatch: computed {computed}, "
            f"expected {expected_digest}"
        )
    return computed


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
    trust_root: str = ""


@dataclass(frozen=True)
class BoundDatasetEvidence:
    """Unsigned offline draft recomputed from the data presented for analysis.

    No field in this draft is an admission capability. The
    ``transformation_verified`` flag reports raw-to-canonical lineage only;
    trust-root paths and manifest digests are facts for an external verifier,
    not flags that promote a record here.
    """

    dataset_digest: str
    universe_digest: str
    calendar_digest: str
    source_artifact_id: str
    source_artifact_digest: str
    parent_artifact_ids: tuple[str, ...]
    parent_classifications: tuple[str, ...]
    effective_classification: str
    lineage_digests: tuple[tuple[str, str], ...]
    trust_roots: tuple[str, ...]
    manifest_digests: tuple[str, ...]
    transformation_verified: bool = False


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
    """Require HTTPS, an allowlisted host and a credential-free query."""
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise ValueError(f"source_url must use HTTPS: {value!r}")
    if parts.hostname not in ALLOWED_SOURCE_HOSTS:
        raise ValueError(
            f"source_url host is not allowlisted: {parts.hostname!r}"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError("source_url must not contain credentials")
    if parts.fragment:
        raise ValueError("source_url must not contain a fragment")
    if parts.query:
        for pair in parts.query.split("&"):
            key = unquote_plus(pair.split("=", maxsplit=1)[0]).strip().lower()
            if not key:
                raise ValueError("source_url query contains an empty key")
            if key in _CREDENTIAL_QUERY_KEYS:
                raise ValueError(
                    f"source_url query contains a credential-like key: {key!r}"
                )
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
    normalise: Callable[[bytes], bytes] | None = None,
    raw_bytes: bytes | None = None,
) -> BoundDatasetEvidence:
    """Build an unsigned draft binding analysed data to verified artifacts.

    An optional deterministic ``normalise`` checks raw-to-canonical lineage;
    a failed chain only marks the draft unverified. The result carries no
    admission status: an external verifier must re-check the manifests, trust
    roots and signed attestation.
    """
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
    transformation_verified = False
    if normalise is not None:
        if not isinstance(raw_bytes, bytes):
            raise ValueError("raw_bytes is required when normalise is supplied")

        def _chain_digest(value: bytes) -> str:
            """Digest canonical bytes with the caller's digest function."""
            return canonical_digest(json.loads(value))

        try:
            verify_transformation_chain(
                raw_bytes,
                _canonical_bytes(history),
                normalise,
                _chain_digest,
                dataset_digest,
            )
        except ValueError:
            transformation_verified = False
        else:
            transformation_verified = True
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
        trust_roots=tuple(artifact.trust_root for artifact in artifacts),
        manifest_digests=tuple(
            artifact.manifest_digest for artifact in artifacts
        ),
        transformation_verified=transformation_verified,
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


def _attestation_binding_errors(
    record: Mapping[str, Any],
    evidence: BoundDatasetEvidence | None,
    reference: Any,
    attestation: Mapping[str, Any],
) -> list[str]:
    """Check that a verified attestation binds this exact submission."""
    try:
        record_digest = _payload_digest(record)
    except ValueError:
        record_digest = UNKNOWN
    bound_reference = reference if isinstance(reference, str) else UNKNOWN
    expected = {
        "decision": _ATTESTATION_DECISION,
        "approval_reference": bound_reference,
        "record_digest": record_digest,
        "dataset_digest": (
            evidence.dataset_digest if evidence is not None else UNKNOWN
        ),
        "source_artifact_digest": (
            evidence.source_artifact_digest if evidence is not None else UNKNOWN
        ),
    }
    return [
        f"external attestation {field} mismatch"
        for field, value in expected.items()
        if attestation.get(field) != value
    ]


def offline_admission_draft_errors(
    *,
    record: Mapping[str, Any],
    evidence: BoundDatasetEvidence | None,
    authorization: Any,
    attestation: Mapping[str, Any] | None = None,
    signature: str | None = None,
) -> list[str]:
    """Collect offline draft defects for a future external verifier.

    An empty result is NOT admission: this module cannot grant
    REAL_DATA_RESEARCH and no sink or analysis path uses this helper to admit
    a record. No boolean verifier or declared trust flag is accepted; a key is
    read only from the environment and is absent in this process. The
    attestation binds an external decision to the exact record and evidence.
    """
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
    key = load_attestation_key()
    if key is None:
        errors.append("external attestation key is unavailable")
    elif attestation is None or signature is None:
        errors.append("external attestation signature is missing")
    elif not verify_attestation(attestation, signature, key):
        errors.append("external attestation signature is invalid")
    else:
        errors.extend(
            _attestation_binding_errors(
                record, evidence, reference, attestation
            )
        )
    return sorted(errors)


def admission_errors(**kwargs: Any) -> list[str]:
    """Backwards-compatible alias; an empty result is NOT admission.

    Use ``offline_admission_draft_errors`` directly. This alias exists only for
    callers that still check draft defects under the older name and grants no
    in-process REAL_DATA_RESEARCH capability.
    """
    return offline_admission_draft_errors(**kwargs)
