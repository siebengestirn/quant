
"""Strict signed and identity-bound dataset admission for research use.

The scalar validator checks rights, coverage, immutable release identity and
point-in-time declarations. Published admission additionally requires trusted
signature verification, exact manifest/artifact and content-addressed source
bytes, multi-instrument registry proofs, calendar and corporate-action ledger
revisions, universe membership, provider entitlements and registered feature
specifications. Missing, future-known or substituted evidence rejects the
complete release with a typed error. No provider is contacted and no right or
external source qualification is manufactured by this software boundary.
Non-revised corporate-action lineage is recomputed; revised PIT action chains
remain fail-closed pending the coordinated producer contract.

This module also owns the shared typed retention and per-dimension coverage
declarations used by the consumer-use evaluator; it performs no consumer use
evaluation itself.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import Any

from nirnay.contracts.canonical_json import strict_json_loads
from nirnay.errors import ValidationError

ADMISSION_CONTRACT_VERSION = 1





CONSUMER_OPERATIONS: tuple[str, ...] = (
    "read_release",
    "store_permitted_research_copy",
    "replay",
    "internal_analytics",
    "retain_permitted_derived_data",
)
PERMITTED = "PERMITTED"
WRITTEN_PERMISSION = "WRITTEN_PERMISSION"
POINT_IN_TIME_BASIS = "universe_and_corporate_actions"
AS_OF_BASIS = "knowledge_time"
DIGEST_ALGORITHM = "sha256"
MARKET_ORIGIN = "MARKET"
PUBLICATION_METHOD = "atomic_directory_rename"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PLACEHOLDER_RE = re.compile(
    r"\b(?:UNKNOWN|PENDING|FAILED|FAIL|BLOCKED|PROHIBITED|UNVERIFIED|"
    r"DENIED|EXPIRED|REVOKED|NO|NONE|TBD|PLACEHOLDER|UNSPECIFIED)\b",
    re.IGNORECASE,
)
SCOPE_FIELDS: tuple[str, ...] = ("provider", "product", "venue", "segment")
ISO_DURATION_RE = re.compile(r"P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?")
INTEGER_DAYS_RE = re.compile(r"[1-9]\d*")
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)



COVERAGE_DIMENSIONS: tuple[str, ...] = (
    "instrument",
    "listing_identity",
    "contract",
    "corporate_action",
    "calendar",
    "trades",
    "quotes_depth",
    "mbo",
    "sequence_continuity",
)
COVERAGE_APPLICABLE = "APPLICABLE"
COVERAGE_NOT_APPLICABLE = "NOT_APPLICABLE"
COVERAGE_DIMENSION_PASS = "PASS"
COVERAGE_DIMENSION_REJECT = "REJECT"
COVERAGE_DIMENSION_UNKNOWN = "UNKNOWN"


class DatasetAdmissionError(ValueError):
    """The admission record did not satisfy the versioned contract."""


class CoverageVerdict(StrEnum):
    """Per-dimension coverage verdict; no aggregate percentage exists."""

    PASS = COVERAGE_DIMENSION_PASS
    REJECT = COVERAGE_DIMENSION_REJECT
    UNKNOWN = COVERAGE_DIMENSION_UNKNOWN
    NOT_APPLICABLE = COVERAGE_NOT_APPLICABLE


@dataclass(frozen=True, slots=True)
class NoRetention:
    """Nothing may be retained: a zero-duration policy."""


@dataclass(frozen=True, slots=True)
class Bounded:
    """A bounded maximum retention duration in whole days."""

    days: int


@dataclass(frozen=True, slots=True)
class Indefinite:
    """An explicit, unbounded retention duration; never an absent value."""


@dataclass(frozen=True, slots=True)
class DeleteOnExpiry:
    """Unconditional purge at the retention expiry: the strongest duty."""


@dataclass(frozen=True, slots=True)
class PurgeAfter:
    """Purge after a named event rather than at an unconditional deadline."""

    event: str


@dataclass(frozen=True, slots=True)
class LegalHold:
    """Deletion is suspended under a named hold: the weakest purge duty."""

    reference: str


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """An explicit duration bound and purge duty; neither side is optional."""

    duration: NoRetention | Bounded | Indefinite
    purge: DeleteOnExpiry | PurgeAfter | LegalHold


@dataclass(frozen=True, slots=True)
class CoverageDimensionReport:
    """One dimension's declared scope, denominator and verdict."""

    dimension: str
    scope: dict[str, str]
    denominator_identity: str
    denominator_value: int
    as_of_ns: int
    numerator: int
    missing_count: int
    rejected_count: int
    gaps: tuple[str, ...]
    verdict: CoverageVerdict
    evidence_reference: str
    not_applicable_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CoverageCertificate:
    """Nine separately declared dimensions for one scope and as-of instant."""

    certificate_reference: str
    valid_until: str
    scope: dict[str, str]
    universe_id: str
    as_of_ns: int
    dimensions: tuple[CoverageDimensionReport, ...]


@dataclass(frozen=True, slots=True)
class AdmissionReceipt:
    """Scalar receipt produced only after every admission section passes."""

    contract_version: int
    dataset_id: str
    dataset_version: str
    universe_id: str
    release_id: str
    manifest_sha256: str
    data_sha256: str
    rights_record_reference: str
    coverage_certificate_reference: str
    lineage_basis: str
    as_of_ns: int
    provider_evidence_register_digest: str | None = None
    provider_evidence_entry_ids: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Return the receipt as a canonical JSON-ready mapping."""
        return {
            "contract_version": self.contract_version,
            "dataset_id": self.dataset_id,
            "dataset_version": self.dataset_version,
            "universe_id": self.universe_id,
            "release_id": self.release_id,
            "manifest_sha256": self.manifest_sha256,
            "data_sha256": self.data_sha256,
            "rights_record_reference": self.rights_record_reference,
            "coverage_certificate_reference": self.coverage_certificate_reference,
            "lineage_basis": self.lineage_basis,
            "as_of_ns": self.as_of_ns,
            "provider_evidence_register_digest": self.provider_evidence_register_digest,
            "provider_evidence_entry_ids": list(self.provider_evidence_entry_ids),
        }


def _object(value: object, field: str) -> Mapping[str, Any]:
    """Require an object at ``field`` and return it without coercion."""
    if not isinstance(value, Mapping):
        raise DatasetAdmissionError(f"{field} must be an object")
    return value


def _text(container: Mapping[str, Any], key: str, field: str) -> str:
    """Require a non-empty reference and reject denial or placeholder words."""
    value = container.get(key)
    if not isinstance(value, str) or not value.strip():
        raise DatasetAdmissionError(f"{field} is missing or empty")
    text = value.strip()
    if PLACEHOLDER_RE.search(text):
        raise DatasetAdmissionError(f"{field} carries a denial or placeholder value")
    return text


def _enum(container: Mapping[str, Any], key: str, field: str, expected: str) -> str:
    """Require an exact declared verdict and name the observed value on refusal."""
    value = container.get(key)
    if value == expected and isinstance(value, str):
        return value
    raise DatasetAdmissionError(f"{field} is {value!r}, expected {expected!r}")


def _flag(container: Mapping[str, Any], key: str, field: str, expected: bool) -> bool:
    """Require a boolean flag, refusing the truthy integers accepted by ``==``."""
    value = container.get(key)
    if type(value) is bool and value is expected:
        return value
    raise DatasetAdmissionError(f"{field} is {value!r}, expected {expected!r}")


def _positive_int(container: Mapping[str, Any], key: str, field: str) -> int:
    """Require a positive integer timestamp, count or revision."""
    value = container.get(key)
    if type(value) is not int or value <= 0:
        raise DatasetAdmissionError(f"{field} must be a positive integer")
    return value


def _nonnegative_int(container: Mapping[str, Any], key: str, field: str) -> int:
    """Require a non-negative integer count."""
    value = container.get(key)
    if type(value) is not int or value < 0:
        raise DatasetAdmissionError(f"{field} must be a non-negative integer")
    return value


def _gap_tuple(container: Mapping[str, Any], dimension: str) -> tuple[str, ...]:
    """Require named gap references; no silent interpolation of missing records."""
    value = container.get("gaps")
    if not isinstance(value, (list, tuple)) or not all(_named_policy_event(item) for item in value):
        raise DatasetAdmissionError(f"coverage dimension {dimension}.gaps is not a named list")
    return tuple(value)


def _digest(container: Mapping[str, Any], key: str, field: str) -> str:
    """Require a lowercase hex SHA-256 digest."""
    value = container.get(key)
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise DatasetAdmissionError(f"{field} must be a lowercase sha256 digest")
    return value


def _utc_date_from_ns(ns: int) -> dt.date:
    """Convert a nanosecond epoch instant to its UTC calendar date."""
    try:
        moment = EPOCH + dt.timedelta(microseconds=ns // 1_000)
    except (OverflowError, ValueError) as exc:
        raise DatasetAdmissionError("as-of instant is outside the UTC date range") from exc
    return moment.date()


def _bounded_retention(container: Mapping[str, Any], key: str, field: str) -> str:
    """Require bounded positive days or a bounded ISO-8601 date duration."""
    text = _text(container, key, field)
    if INTEGER_DAYS_RE.fullmatch(text) is not None:
        return text
    match = ISO_DURATION_RE.fullmatch(text)
    if match is not None and any(item is not None and int(item) > 0 for item in match.groups()):
        return text
    raise DatasetAdmissionError(f"{field} must be bounded ISO-8601 days or positive integer days")


def _validity_date(
    container: Mapping[str, Any],
    key: str,
    field: str,
    as_of_date: dt.date,
    *,
    required: bool = False,
) -> dt.date | None:
    """Require a validity bound that has not lapsed at the as-of date."""
    value = container.get(key)
    if value is None:
        if required:
            raise DatasetAdmissionError(f"{field} is missing")
        return None
    if not isinstance(value, str):
        raise DatasetAdmissionError(f"{field} must be an ISO date")
    try:
        bound = dt.date.fromisoformat(value)
    except ValueError as exc:
        raise DatasetAdmissionError(f"{field} is not an ISO date") from exc
    if bound < as_of_date:
        raise DatasetAdmissionError(f"{field} lapsed before the dataset as-of date")
    return bound


def _scope(value: object, field: str) -> dict[str, str]:
    """Require the four exact source-scope dimensions with named values."""
    scope = _object(value, field)
    if set(scope) != set(SCOPE_FIELDS):
        raise DatasetAdmissionError(
            f"{field} must name exactly provider, product, venue and segment"
        )
    return {name: _text(scope, name, f"{field}.{name}") for name in SCOPE_FIELDS}


def _match(left: object, right: object, label: str) -> None:
    """Require two internally related declarations to be equal."""
    if left != right:
        raise DatasetAdmissionError(f"{label} differs between admission sections")


def _validate_rights(record: Mapping[str, Any], scope: dict[str, str], as_of_date: dt.date) -> str:
    """Require a written rights record covering the exact research operations."""
    rights = _object(record.get("rights"), "rights")
    reference = _text(rights, "record_reference", "rights.record_reference")
    _enum(rights, "permission_source", "rights.permission_source", WRITTEN_PERMISSION)
    review_date = _text(rights, "review_date", "rights.review_date")
    try:
        reviewed = dt.date.fromisoformat(review_date)
    except ValueError as exc:
        raise DatasetAdmissionError("rights.review_date is not an ISO date") from exc
    if reviewed < as_of_date:
        raise DatasetAdmissionError("rights.review_date is before the dataset as-of date")
    _validity_date(rights, "valid_until", "rights.valid_until", as_of_date)
    _bounded_retention(rights, "retention_period", "rights.retention_period")
    operations = _object(rights.get("operations"), "rights.operations")
    expected = set(CONSUMER_OPERATIONS)
    if set(operations) != expected:
        missing = sorted(expected - set(operations))
        extra = sorted(set(operations) - expected)
        raise DatasetAdmissionError(
            f"rights.operations must cover the exact research set; missing={missing} extra={extra}"
        )
    for operation in CONSUMER_OPERATIONS:
        evidence = _object(operations[operation], f"rights.operations.{operation}")
        _enum(evidence, "state", f"rights.operations.{operation}.state", PERMITTED)
        cited = _text(
            evidence, "document_reference", f"rights.operations.{operation}.document_reference"
        )
        if cited != reference:
            raise DatasetAdmissionError(
                f"rights.operations.{operation} does not cite the written record"
            )
    _match(_scope(rights.get("scope"), "rights.scope"), scope, "rights scope")
    return reference


def retention_covered(requested: RetentionPolicy, granted: RetentionPolicy) -> bool:
    """Require the requested retention to be contained by the grant.

    A request is covered only when its duration is no longer than the grant's
    duration and its purge duty is no weaker than the grant's purge duty. A
    shorter duration with a weaker purge is rejected. Absence is never treated
    as either NoRetention or Indefinite: both sides must be explicit, typed
    policies. LegalHold is the weakest duty, PurgeAfter is stronger and
    DeleteOnExpiry is the strongest.
    """
    if not _duration_contained(requested.duration, granted.duration):
        return False
    return _purge_no_weaker(requested.purge, granted.purge)


def _duration_contained(requested: object, granted: object) -> bool:
    """Require a duration no longer than the grant; None is not a wildcard."""
    if isinstance(granted, Indefinite):
        return isinstance(requested, (NoRetention, Bounded, Indefinite))
    if isinstance(granted, Bounded):
        if isinstance(requested, NoRetention):
            return True
        return isinstance(requested, Bounded) and 0 < requested.days <= granted.days
    if isinstance(granted, NoRetention):
        return isinstance(requested, NoRetention)
    return False


def _purge_rank(purge: object) -> int | None:
    """Return purge-duty strength: DeleteOnExpiry > PurgeAfter > LegalHold."""
    if isinstance(purge, DeleteOnExpiry):
        return 2
    if isinstance(purge, PurgeAfter):
        return 1 if _named_policy_event(purge.event) else None
    if isinstance(purge, LegalHold):
        return 0 if _named_policy_event(purge.reference) else None
    return None


def _named_policy_event(value: object) -> bool:
    """Require a named event or hold reference with no placeholder token."""
    return isinstance(value, str) and bool(value.strip()) and PLACEHOLDER_RE.search(value) is None


def _purge_no_weaker(requested: object, granted: object) -> bool:
    """Require the requested purge duty to be as strong as or stronger than the grant."""
    requested_rank = _purge_rank(requested)
    granted_rank = _purge_rank(granted)
    return (
        requested_rank is not None and granted_rank is not None and (requested_rank >= granted_rank)
    )


def _validate_coverage(
    record: Mapping[str, Any],
    scope: dict[str, str],
    universe_id: str,
    as_of_ns: int,
    as_of_date: dt.date,
) -> str:
    """Require nine per-dimension reports bound to the same declared scope."""
    coverage = _object(record.get("coverage"), "coverage")
    certificate = _text(coverage, "certificate_reference", "coverage.certificate_reference")
    _validity_date(coverage, "valid_until", "coverage.valid_until", as_of_date, required=True)
    _match(_scope(coverage.get("scope"), "coverage.scope"), scope, "coverage scope")
    _match(coverage.get("universe_id"), universe_id, "coverage universe_id")
    _match(coverage.get("as_of_ns"), as_of_ns, "coverage as_of_ns")
    check_dimension_coverage(coverage, scope, universe_id, as_of_ns)
    return certificate


def check_dimension_coverage(
    coverage: Mapping[str, Any], scope: dict[str, str], universe_id: str, as_of_ns: int
) -> tuple[CoverageDimensionReport, ...]:
    """Validate the nine W2 coverage dimensions without an aggregate verdict.

    Each applicable dimension must declare scope, denominator identity and
    value, as-of, numerator, missing count, rejected count, gaps, verdict and
    evidence reference. N/A must state a reason. An absent or inconsistent
    denominator yields REJECT/UNKNOWN, never PASS. A single verdict or
    percentage for several dimensions is refused; a dimension missing from the
    declaration is refused.
    """
    legacy = tuple(key for key in ("verdict", "completeness", "percentage") if key in coverage)
    if legacy:
        raise DatasetAdmissionError(
            "coverage must declare nine dimensions, not an aggregate " + legacy[0]
        )
    reports_value = coverage.get("dimensions")
    if not isinstance(reports_value, (list, tuple)) or not reports_value:
        raise DatasetAdmissionError("coverage.dimensions is missing")
    reports: list[CoverageDimensionReport] = []
    for item in reports_value:
        reports.append(_coverage_dimension(item, scope, universe_id, as_of_ns))
    _validate_reports(tuple(reports), scope, universe_id, as_of_ns)
    return tuple(reports)


def validate_coverage_certificate(
    certificate: CoverageCertificate, scope: dict[str, str], universe_id: str, as_of_ns: int
) -> None:
    """Validate a typed coverage certificate bound to one scope and as-of."""
    if not isinstance(certificate, CoverageCertificate):
        raise DatasetAdmissionError("coverage certificate is not a typed certificate")
    if not _named_policy_event(certificate.certificate_reference):
        raise DatasetAdmissionError("coverage.certificate_reference is not named")
    _match(_scope(certificate.scope, "coverage.scope"), scope, "coverage scope")
    _match(certificate.universe_id, universe_id, "coverage universe_id")
    _match(certificate.as_of_ns, as_of_ns, "coverage as_of_ns")
    _validate_reports(certificate.dimensions, scope, universe_id, as_of_ns)


def _validate_reports(
    reports: tuple[CoverageDimensionReport, ...],
    scope: dict[str, str],
    universe_id: str,
    as_of_ns: int,
) -> None:
    """Check nine dimension reports without using an aggregate verdict."""
    names = tuple(report.dimension for report in reports)
    if len(set(names)) != len(names) or set(names) != set(COVERAGE_DIMENSIONS):
        raise DatasetAdmissionError(
            "coverage.dimensions must name each of the nine W2 dimensions exactly once"
        )
    for report in reports:
        if report.verdict is CoverageVerdict.NOT_APPLICABLE:
            if not _named_policy_event(report.not_applicable_reason):
                raise DatasetAdmissionError(
                    f"coverage dimension {report.dimension} has no N/A reason"
                )
            continue
        if report.verdict is not CoverageVerdict.PASS:
            raise DatasetAdmissionError(
                f"coverage dimension {report.dimension}.verdict is {report.verdict.value}"
            )
        if not _named_policy_event(report.evidence_reference):
            raise DatasetAdmissionError(
                f"coverage dimension {report.dimension} has no evidence reference"
            )
        if _scope(report.scope, f"coverage dimension {report.dimension}.scope") != scope:
            raise DatasetAdmissionError(f"coverage dimension {report.dimension} scope differs")
        if report.as_of_ns != as_of_ns:
            raise DatasetAdmissionError(f"coverage dimension {report.dimension} as_of_ns differs")
        if (
            report.denominator_value <= 0
            or report.numerator < 0
            or report.numerator > report.denominator_value
            or report.missing_count < 0
            or report.rejected_count < 0
            or report.numerator + report.missing_count + report.rejected_count
            != report.denominator_value
        ):
            raise DatasetAdmissionError(
                f"coverage dimension {report.dimension} has an inconsistent denominator"
            )


def _coverage_dimension(
    value: object, scope: dict[str, str], universe_id: str, as_of_ns: int
) -> CoverageDimensionReport:
    """Build one validated coverage-dimension report."""
    item = _object(value, "coverage dimension")
    dimension = item.get("dimension")
    if dimension not in COVERAGE_DIMENSIONS:
        raise DatasetAdmissionError(f"unknown coverage dimension: {dimension!r}")
    declared = item.get("applicability")
    if declared not in (COVERAGE_APPLICABLE, COVERAGE_NOT_APPLICABLE):
        raise DatasetAdmissionError(f"coverage dimension {dimension} has no applicability")
    if declared == COVERAGE_NOT_APPLICABLE:
        reason = _text(
            item, "not_applicable_reason", f"coverage dimension {dimension}.not_applicable_reason"
        )
        return CoverageDimensionReport(
            dimension=dimension,
            scope={},
            denominator_identity="",
            denominator_value=0,
            as_of_ns=0,
            numerator=0,
            missing_count=0,
            rejected_count=0,
            gaps=(),
            verdict=CoverageVerdict.NOT_APPLICABLE,
            evidence_reference="",
            not_applicable_reason=reason,
        )
    _match(
        _scope(item.get("scope"), f"coverage dimension {dimension}.scope"),
        scope,
        f"coverage dimension {dimension} scope",
    )
    denominator_value = _positive_int(
        item, "denominator_value", f"coverage dimension {dimension}.denominator_value"
    )
    numerator = _nonnegative_int(item, "numerator", f"coverage dimension {dimension}.numerator")
    missing = _nonnegative_int(
        item, "missing_count", f"coverage dimension {dimension}.missing_count"
    )
    rejected = _nonnegative_int(
        item, "rejected_count", f"coverage dimension {dimension}.rejected_count"
    )
    verdict_value = item.get("verdict")
    try:
        if not isinstance(verdict_value, str):
            raise DatasetAdmissionError(
                f"coverage dimension {dimension}.verdict is invalid"
            )
        verdict = CoverageVerdict(verdict_value)
    except ValueError as exc:
        raise DatasetAdmissionError(f"coverage dimension {dimension}.verdict is invalid") from exc
    if verdict is CoverageVerdict.NOT_APPLICABLE:
        raise DatasetAdmissionError(
            f"coverage dimension {dimension} is applicable but declared N/A"
        )
    gaps = _gap_tuple(item, dimension)
    dimension_scope = _scope(item.get("scope"), f"coverage dimension {dimension}.scope")
    dimension_as_of = _positive_int(item, "as_of_ns", f"coverage dimension {dimension}.as_of_ns")
    _match(dimension_as_of, as_of_ns, f"coverage dimension {dimension} as_of_ns")
    return CoverageDimensionReport(
        dimension=dimension,
        scope=dimension_scope,
        denominator_identity=_text(
            item, "denominator_identity", f"coverage dimension {dimension}.denominator_identity"
        ),
        denominator_value=denominator_value,
        as_of_ns=dimension_as_of,
        numerator=numerator,
        missing_count=missing,
        rejected_count=rejected,
        gaps=gaps,
        verdict=verdict,
        evidence_reference=_text(
            item, "evidence_reference", f"coverage dimension {dimension}.evidence_reference"
        ),
        not_applicable_reason=None,
    )


def _validate_release(
    record: Mapping[str, Any],
    dataset_id: str,
    dataset_version: str,
    manifest_sha256: str,
    data_sha256: str,
) -> str:
    """Require an immutable release identity whose digests match the dataset."""
    release = _object(record.get("release"), "release")
    release_id = _text(release, "release_id", "release.release_id")
    _flag(release, "immutable", "release.immutable", True)
    _enum(release, "digest_algorithm", "release.digest_algorithm", DIGEST_ALGORITHM)
    _enum(release, "publication_method", "release.publication_method", PUBLICATION_METHOD)
    _text(release, "publication_identity", "release.publication_identity")
    _text(release, "archive_reference", "release.archive_reference")
    _match(release.get("dataset_id"), dataset_id, "release dataset_id")
    _match(release.get("dataset_version"), dataset_version, "release dataset_version")
    _match(release.get("manifest_sha256"), manifest_sha256, "release manifest_sha256")
    _match(release.get("data_sha256"), data_sha256, "release data_sha256")
    return release_id


def _validate_lineage(
    record: Mapping[str, Any], scope: dict[str, str], universe_id: str, as_of_ns: int
) -> str:
    """Require point-in-time provenance with non-leaking as-of semantics."""
    lineage = _object(record.get("lineage"), "lineage")
    basis = _enum(lineage, "basis", "lineage.basis", POINT_IN_TIME_BASIS)
    _enum(lineage, "as_of_basis", "lineage.as_of_basis", AS_OF_BASIS)
    _match(lineage.get("as_of_ns"), as_of_ns, "lineage as_of_ns")
    _match(lineage.get("universe_id"), universe_id, "lineage universe_id")
    _match(_scope(lineage.get("source_scope"), "lineage.source_scope"), scope, "lineage scope")
    _text(lineage, "universe_version", "lineage.universe_version")
    _text(lineage, "universe_source_reference", "lineage.universe_source_reference")
    _text(
        lineage,
        "instrument_identity_source_reference",
        "lineage.instrument_identity_source_reference",
    )
    _text(lineage, "corporate_action_source_reference", "lineage.corporate_action_source_reference")
    _digest(lineage, "universe_source_sha256", "lineage.universe_source_sha256")
    _digest(
        lineage, "instrument_identity_source_sha256", "lineage.instrument_identity_source_sha256"
    )
    _digest(lineage, "corporate_action_source_sha256", "lineage.corporate_action_source_sha256")
    _positive_int(lineage, "revision", "lineage.revision")
    knowledge_ns = _positive_int(lineage, "knowledge_time_ns", "lineage.knowledge_time_ns")
    if knowledge_ns > as_of_ns:
        raise DatasetAdmissionError("lineage knowledge_time_ns is later than the as-of instant")
    return basis


def _validate_provider_evidence(
    record: Mapping[str, Any],
    ledger: object | None,
    *,
    require: bool,
    as_of_ns: int,
) -> tuple[str | None, tuple[str, ...]]:
    section = record.get("provider_evidence")
    if section is None:
        if require:
            raise DatasetAdmissionError(
                "provider_evidence section is required for qualified admission"
            )
        return None, ()
    if ledger is None:
        raise DatasetAdmissionError(
            "provider_evidence section requires a provider evidence ledger"
        )
    section = _object(section, "provider_evidence")
    if set(section) != {"register_digest", "entry_ids"}:
        raise DatasetAdmissionError(
            "provider_evidence must declare register_digest and entry_ids"
        )
    register_digest = _digest(section, "register_digest", "provider_evidence.register_digest")
    if register_digest != ledger.digest:
        raise DatasetAdmissionError("provider evidence register digest mismatch")
    raw_ids = section.get("entry_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise DatasetAdmissionError("provider_evidence.entry_ids must be a non-empty list")
    entry_ids: list[str] = []
    for item in raw_ids:
        entry_ids.append(
            _digest({"value": item}, "value", "provider_evidence.entry_ids")
        )
    known = {entry.entry_id for entry in ledger.entries}
    unknown = [entry_id for entry_id in entry_ids if entry_id not in known]
    if unknown:
        raise DatasetAdmissionError("provider_evidence references unknown entries")
    latest_qualified = {
        entry.entry_id
        for entry in ledger.as_known(_timestamp_text(as_of_ns))
        if entry.qualified()
    }
    unqualified = [entry_id for entry_id in entry_ids if entry_id not in latest_qualified]
    if unqualified:
        raise DatasetAdmissionError(
            "provider_evidence entries are not qualified latest-known evidence"
        )
    return register_digest, tuple(entry_ids)


def load_provider_evidence_ledger(path: str | Path) -> object:
    """Load a governed provider evidence register without following redirects."""
    from nirnay.data.provider_evidence import ledger_from_dict

    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise DatasetAdmissionError("provider evidence register is missing or redirected")
    try:
        document = strict_json_loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, ValidationError) as exc:
        raise DatasetAdmissionError(
            f"provider evidence register is unreadable or not valid JSON: {exc}"
        ) from exc
    try:
        return ledger_from_dict(document)
    except ValueError as exc:
        raise DatasetAdmissionError(f"provider evidence register is invalid: {exc}") from exc


def validate_dataset_admission(
    payload: object,
    *,
    provider_evidence_ledger: object | None = None,
    require_provider_evidence: bool = False,
) -> AdmissionReceipt:
    """Validate a scalar admission record; refuse every missing or denied field."""
    record = _object(payload, "admission record")
    version = record.get("contract_version")
    if type(version) is not int or version != ADMISSION_CONTRACT_VERSION:
        raise DatasetAdmissionError(
            f"admission contract_version {version!r} is not {ADMISSION_CONTRACT_VERSION}"
        )
    dataset = _object(record.get("dataset"), "dataset")
    _enum(dataset, "dataset_origin", "dataset.dataset_origin", MARKET_ORIGIN)
    dataset_id = _text(dataset, "dataset_id", "dataset.dataset_id")
    dataset_version = _text(dataset, "dataset_version", "dataset.dataset_version")
    if not dataset_version.startswith(dataset_id + ":"):
        raise DatasetAdmissionError("dataset.dataset_version must extend dataset.dataset_id")
    scope = _scope(dataset.get("source_scope"), "dataset.source_scope")
    universe_id = _text(dataset, "universe_id", "dataset.universe_id")
    as_of_ns = _positive_int(dataset, "as_of_ns", "dataset.as_of_ns")
    _enum(dataset, "as_of_basis", "dataset.as_of_basis", AS_OF_BASIS)
    manifest_sha256 = _digest(dataset, "manifest_sha256", "dataset.manifest_sha256")
    data_sha256 = _digest(dataset, "data_sha256", "dataset.data_sha256")
    as_of_date = _utc_date_from_ns(as_of_ns)
    rights_reference = _validate_rights(record, scope, as_of_date)
    certificate = _validate_coverage(record, scope, universe_id, as_of_ns, as_of_date)
    release_id = _validate_release(
        record, dataset_id, dataset_version, manifest_sha256, data_sha256
    )
    basis = _validate_lineage(record, scope, universe_id, as_of_ns)
    evidence_digest, evidence_ids = _validate_provider_evidence(
        record,
        provider_evidence_ledger,
        require=require_provider_evidence,
        as_of_ns=as_of_ns,
    )
    return AdmissionReceipt(
        contract_version=version,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        universe_id=universe_id,
        release_id=release_id,
        manifest_sha256=manifest_sha256,
        data_sha256=data_sha256,
        rights_record_reference=rights_reference,
        coverage_certificate_reference=certificate,
        lineage_basis=basis,
        as_of_ns=as_of_ns,
        provider_evidence_register_digest=evidence_digest,
        provider_evidence_entry_ids=evidence_ids,
    )


def load_admission(path: str | Path) -> object:
    """Read one local admission record without following a redirected path."""
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise DatasetAdmissionError("admission record is missing or redirected")
    try:
        return strict_json_loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, ValidationError) as exc:
        raise DatasetAdmissionError("admission record is unreadable or not valid JSON") from exc


def _capture_bytes(root: Path, digest: str) -> bytes:
    if not isinstance(digest, str) or SHA256_RE.fullmatch(digest) is None:
        raise DatasetAdmissionError("source capture digest is malformed")
    try:
        root_fd = os.open(
            root,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError as exc:
        raise DatasetAdmissionError(
            "source capture root is missing or redirected"
        ) from exc
    try:
        try:
            fd = os.open(
                f"{digest}.bin",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                dir_fd=root_fd,
            )
        except OSError as exc:
            raise DatasetAdmissionError(
                f"content-addressed source capture is missing: {digest}"
            ) from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise DatasetAdmissionError(
                    "source capture is not a safe regular file"
                )
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            payload = b"".join(chunks)
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)
    if hashlib.sha256(payload).hexdigest() != digest:
        raise DatasetAdmissionError(
            f"source capture byte digest mismatch: {digest}"
        )
    return payload


def _timestamp_ns(value: str) -> int:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise DatasetAdmissionError("evidence timestamp must be RFC 3339 UTC")
    try:
        moment = dt.datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise DatasetAdmissionError("evidence timestamp is invalid") from exc
    if moment.tzinfo is None:
        raise DatasetAdmissionError("evidence timestamp must include UTC")
    delta = moment - EPOCH
    return (
        delta.days * 86_400_000_000_000
        + delta.seconds * 1_000_000_000
        + delta.microseconds * 1_000
    )


def _timestamp_text(value: int) -> str:
    try:
        moment = EPOCH + dt.timedelta(microseconds=value // 1_000)
    except (OverflowError, ValueError) as exc:
        raise DatasetAdmissionError("knowledge timestamp is out of range") from exc
    return moment.isoformat().replace("+00:00", "Z")


def _second_text(value: int) -> str:
    return _timestamp_text(value - value % 1_000_000_000)


def _published_rows(root: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        publication = strict_json_loads((root / "manifest.json").read_bytes())
        lines = (root / "events.jsonl").read_bytes().splitlines()
        rows = [strict_json_loads(line) for line in lines]
    except (OSError, ValidationError) as exc:
        raise DatasetAdmissionError("published release cannot be decoded") from exc
    if not isinstance(publication, dict) or not isinstance(
        publication.get("dataset"), dict
    ):
        raise DatasetAdmissionError("published dataset manifest is invalid")
    if any(not isinstance(row, dict) for row in rows):
        raise DatasetAdmissionError("published dataset rows must be objects")
    return publication, rows


def _detached_declaration_digest(
    record: Mapping[str, Any], section: str, digest_field: str, capture_root: Path
) -> str:
    declaration = _object(record.get(section), section)
    digest = _digest(declaration, digest_field, f"{section}.{digest_field}")
    payload = _capture_bytes(capture_root, digest)
    try:
        decoded = strict_json_loads(payload)
    except ValidationError as exc:
        raise DatasetAdmissionError(
            f"{section} evidence document is invalid"
        ) from exc
    expected = {
        key: value for key, value in declaration.items() if key != digest_field
    }
    if decoded != expected:
        raise DatasetAdmissionError(
            f"{section} evidence document differs from the admission declaration"
        )
    return digest


@dataclass(frozen=True, slots=True)
class _SourceRequirement:
    digest: str
    role: str
    provider: str | None = None
    market_date: str | None = None


def _strict_provider_evidence(
    receipt: AdmissionReceipt,
    ledger: object,
    capture_root: Path,
    source_scope: Mapping[str, str],
) -> dict[str, list[object]]:
    if capture_root.is_symlink() or not capture_root.is_dir():
        raise DatasetAdmissionError("source capture root is missing or redirected")
    if len(receipt.provider_evidence_entry_ids) != len(
        set(receipt.provider_evidence_entry_ids)
    ):
        raise DatasetAdmissionError("duplicate provider evidence reference")
    entries = {entry.entry_id: entry for entry in ledger.entries}
    latest = {
        entry.entry_id
        for entry in ledger.as_known(_timestamp_text(receipt.as_of_ns))
        if entry.qualified()
    }
    available: dict[str, list[object]] = {}
    as_of_date = _utc_date_from_ns(receipt.as_of_ns)
    for entry_id in receipt.provider_evidence_entry_ids:
        entry = entries.get(entry_id)
        if entry is None or entry_id not in latest:
            raise DatasetAdmissionError(
                "provider evidence is not qualified at the dataset knowledge time"
            )
        if _timestamp_ns(entry.capture_timestamp_utc) > receipt.as_of_ns:
            raise DatasetAdmissionError("provider evidence is future-known")
        if dt.date.fromisoformat(entry.market_date) > as_of_date:
            raise DatasetAdmissionError(
                "provider evidence market date is future-known"
            )
        if entry.entitlement_ref != receipt.rights_record_reference:
            raise DatasetAdmissionError(
                "provider evidence entitlement differs from the written rights record"
            )
        if (
            entry.dataset_scope is None
            or dict(entry.dataset_scope) != dict(source_scope)
            or entry.evidence_role is None
        ):
            raise DatasetAdmissionError(
                "provider evidence scope or artifact role differs from the release"
            )
        if any(
            PLACEHOLDER_RE.search(value) is not None
            for value in (
                entry.provider_or_exchange,
                entry.source_url,
                entry.source_reference,
            )
        ):
            raise DatasetAdmissionError(
                "provider evidence origin carries a placeholder or denial"
            )
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", entry.fetcher_commit) is None:
            raise DatasetAdmissionError(
                "provider evidence fetcher commit is not an exact source revision"
            )
        if entry.evidence_role == "MARKET_OBSERVATION" and (
            entry.data_classification
            not in {
                "PROVIDER_API_CAPTURE",
                "PROVIDER_STREAM_CAPTURE",
                "EXCHANGE_OFFICIAL_CAPTURE",
            }
            or entry.original_bytes <= 0
            or entry.decoded_bytes <= 0
        ):
            raise DatasetAdmissionError(
                "market observation evidence is not a non-empty raw source capture"
            )
        for digest, size_field in (
            (entry.raw_sha256, entry.original_bytes),
            (entry.decoded_sha256, entry.decoded_bytes),
        ):
            payload = _capture_bytes(capture_root, digest)
            if len(payload) != size_field:
                raise DatasetAdmissionError(
                    "provider evidence byte count differs from the capture"
                )
            if entry not in available.setdefault(digest, []):
                available[digest].append(entry)
        _capture_bytes(capture_root, entry.reconciliation_report_digest)
        for parent_digest in entry.parent_artifact_digests:
            _capture_bytes(capture_root, parent_digest)
    return available


def _require_source_digests(
    required: Mapping[str, _SourceRequirement],
    available: Mapping[str, list[object]],
) -> None:
    missing: list[str] = []
    for label, requirement in required.items():
        matches = [
            entry
            for entry in available.get(requirement.digest, [])
            if entry.evidence_role == requirement.role
            and (
                requirement.provider is None
                or entry.provider_or_exchange.casefold()
                == requirement.provider.casefold()
            )
            and (
                requirement.market_date is None
                or entry.market_date == requirement.market_date
            )
        ]
        if len(matches) != 1:
            missing.append(f"{label}:{requirement.digest}")
    if missing:
        raise DatasetAdmissionError(
            "source lineage is not covered by exactly one scoped qualified "
            "provider evidence entry: " + ", ".join(sorted(missing))
        )


def _universe_records(payload: bytes) -> tuple[str, list[Mapping[str, Any]]]:
    try:
        document = strict_json_loads(payload)
    except ValidationError as exc:
        raise DatasetAdmissionError("universe source artifact is invalid") from exc
    if not isinstance(document, dict) or set(document) != {
        "universe_version",
        "records",
    }:
        raise DatasetAdmissionError("universe source envelope is invalid")
    version = document["universe_version"]
    records = document["records"]
    if not isinstance(version, str) or not version.strip():
        raise DatasetAdmissionError("universe source revision is missing")
    fields = {
        "membership_id",
        "universe_id",
        "instrument_id",
        "valid_from",
        "valid_to",
        "recorded_at_ns",
        "source_id",
        "source_sha256",
        "supersedes_membership_id",
        "status",
    }
    if not isinstance(records, list) or any(
        not isinstance(record, dict) or set(record) != fields
        for record in records
    ):
        raise DatasetAdmissionError("universe source records are invalid")
    return version, records


def _verify_universe_row(
    row: Mapping[str, Any],
    records: list[Mapping[str, Any]],
    universe_id: str,
    source_reference: str | None = None,
    knowledge_ns: int | None = None,
) -> None:
    from nirnay.research.point_in_time import (
        PITReferenceData,
        PITUniverseMembership,
    )

    event = row["event"]
    try:
        memberships = [
            PITUniverseMembership(
                membership_id=record["membership_id"],
                universe_id=record["universe_id"],
                instrument_id=record["instrument_id"],
                valid_from=dt.date.fromisoformat(record["valid_from"]),
                valid_to=(
                    None
                    if record["valid_to"] is None
                    else dt.date.fromisoformat(record["valid_to"])
                ),
                recorded_at_ns=record["recorded_at_ns"],
                source_id=record["source_id"],
                source_sha256=record["source_sha256"],
                supersedes_membership_id=record["supersedes_membership_id"],
                status=record["status"],
            )
            for record in records
        ]
        reference = PITReferenceData((), universe_memberships=memberships)
        selected = reference.resolve_membership(
            universe_id,
            row["instrument_id"],
            valid_on=dt.date.fromisoformat(row["session_date_ist"]),
            known_at_ns=(
                event["received_utc_ns"]
                if knowledge_ns is None
                else knowledge_ns
            ),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DatasetAdmissionError(
            "universe membership evidence or revision lineage is invalid"
        ) from exc
    if selected is None or selected.membership_id != row.get(
        "universe_membership_id"
    ):
        raise DatasetAdmissionError(
            "dataset row has no unique point-in-time universe membership"
        )
    if (
        selected.source_sha256 != row.get("universe_membership_source_sha256")
        or (
            source_reference is not None
            and selected.source_id != source_reference
        )
    ):
        raise DatasetAdmissionError(
            "universe membership identity, validity or source differs from the row"
        )


def _strict_feature_specs(dataset: Mapping[str, Any], rows: list[dict[str, Any]]) -> None:
    lineage = dataset.get("feature_lineage")
    if lineage is None:
        if any(row.get("feature_lineage") is not None for row in rows):
            raise DatasetAdmissionError("feature rows lack a manifest lineage")
        return
    from nirnay.research.features.registry import feature_digest_for

    if not isinstance(lineage, dict):
        raise DatasetAdmissionError("manifest feature lineage is invalid")
    try:
        expected = feature_digest_for(
            lineage["feature_version"], lineage["declared_config"]
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DatasetAdmissionError(
            "feature specification is absent from the registry"
        ) from exc
    if lineage.get("definition_sha256") != expected:
        raise DatasetAdmissionError(
            "feature specification digest differs from the registered spec"
        )
    if any(
        row.get("feature_lineage") != lineage
        or row.get("feature_lineage_sha256")
        != dataset.get("feature_lineage_sha256")
        for row in rows
    ):
        raise DatasetAdmissionError(
            "dataset rows do not share the registered feature specification"
        )


def _strict_record_shape(record: Mapping[str, Any]) -> None:
    fields = {
        "dataset": {
            "dataset_origin",
            "dataset_id",
            "dataset_version",
            "source_scope",
            "universe_id",
            "as_of_ns",
            "as_of_basis",
            "manifest_sha256",
            "data_sha256",
        },
        "rights": {
            "record_reference",
            "record_sha256",
            "permission_source",
            "review_date",
            "valid_until",
            "retention_period",
            "scope",
            "operations",
        },
        "coverage": {
            "certificate_reference",
            "certificate_sha256",
            "valid_until",
            "scope",
            "universe_id",
            "as_of_ns",
            "survivorship_completeness_independently_verified",
            "dimensions",
        },
        "release": {
            "release_id",
            "immutable",
            "digest_algorithm",
            "publication_method",
            "publication_identity",
            "archive_reference",
            "dataset_id",
            "dataset_version",
            "manifest_sha256",
            "data_sha256",
        },
        "lineage": {
            "basis",
            "as_of_basis",
            "as_of_ns",
            "universe_id",
            "source_scope",
            "universe_version",
            "universe_source_reference",
            "instrument_identity_source_reference",
            "corporate_action_source_reference",
            "universe_source_sha256",
            "instrument_identity_source_sha256",
            "corporate_action_source_sha256",
            "calendar_source_reference",
            "calendar_source_sha256",
            "calendar_revision",
            "corporate_action_revision",
            "revision",
            "knowledge_time_ns",
        },
        "provider_evidence": {"register_digest", "entry_ids"},
    }
    if set(record) != set(fields) | {"contract_version", "admission_profile"}:
        raise DatasetAdmissionError(
            "qualified admission record has missing or unknown sections"
        )
    for section, expected in fields.items():
        value = _object(record.get(section), section)
        if set(value) != expected:
            raise DatasetAdmissionError(
                f"qualified {section} has missing or unknown fields"
            )


def _strict_event_row(
    row: Mapping[str, Any],
    as_of_ns: int,
    source_scope: Mapping[str, str],
) -> tuple[dict[str, Any], int]:
    from nirnay.research.market import market_event_from_dict
    from nirnay.research.point_in_time import _utc_date

    event = row.get("event")
    if not isinstance(event, dict):
        raise DatasetAdmissionError("dataset row has no canonical event")
    restored = market_event_from_dict(event)
    if restored.as_dict() != event:
        raise DatasetAdmissionError("dataset event is not canonical")
    received = restored.received_utc_ns
    if received > as_of_ns:
        raise DatasetAdmissionError("dataset event is future-known")
    for value in (restored.source_timestamp_ns, restored.last_trade_time_ns):
        if value is not None and value > received:
            raise DatasetAdmissionError(
                "event observation time exceeds its knowledge time"
            )
    if restored.source_timestamp_ns is not None:
        observation = restored.source_timestamp_ns
        date_source = (
            restored.source_timestamp_semantics or "provider_source_timestamp"
        )
    elif restored.last_trade_time_ns is not None:
        observation = restored.last_trade_time_ns
        date_source = restored.last_trade_time_semantics or "provider_last_trade_time"
    else:
        observation = received
        date_source = "local_receive_time_fallback"
    if (
        row.get("session_date_ist") != _utc_date(observation).isoformat()
        or row.get("session_date_source") != date_source
    ):
        raise DatasetAdmissionError(
            "dataset session date differs from its observation boundary"
        )
    if (
        restored.provider == "synthetic"
        or "synthetic_fixture" in restored.quality_flags
        or restored.provider.casefold() != source_scope["provider"].casefold()
        or restored.instrument_id != row.get("instrument_id")
        or restored.venue != row.get("venue")
    ):
        raise DatasetAdmissionError(
            "event identity, origin or provider differs from the admitted row"
        )
    return event, received


def _strict_release_verification(
    root: Path,
    receipt: AdmissionReceipt,
    record: Mapping[str, Any],
    *,
    registry_revision: object,
    provider_evidence_ledger: object,
    trusted_public_keys: dict[str, str],
    raw_capture_root: Path,
) -> dict[str, Any]:
    from nirnay.data.corporate_actions import (
        ActionLedger,
        event_from_mapping,
        knowledge_time,
    )
    from nirnay.data.dataset_identity import (
        read_identity_sidecar_v2,
        registry_revision_from_dict,
    )
    from nirnay.data.exchange_calendar import parse_calendar, query_session
    from nirnay.research.experiments.reproducibility import (
        bind_published_dataset,
    )
    from nirnay.research.point_in_time import verify_published_dataset

    if not trusted_public_keys:
        raise DatasetAdmissionError(
            "qualified admission requires explicit trusted publisher keys"
        )
    verification = verify_published_dataset(
        root, trusted_public_keys=trusted_public_keys
    )
    if verification.get("cryptographic_signature_verified") is not True:
        raise DatasetAdmissionError(
            "qualified admission requires a verified dataset signature"
        )
    if verification.get("signature_schema_version") != 2:
        raise DatasetAdmissionError(
            "qualified admission requires an identity-bound signature envelope"
        )
    if record.get("admission_profile") != "strict-v2":
        raise DatasetAdmissionError("qualified admission requires strict-v2 profile")
    release = _object(record.get("release"), "release")
    if release.get("publication_identity") != verification.get("signature_key_id"):
        raise DatasetAdmissionError(
            "release publication identity differs from the verified publisher key"
        )
    publication, rows = _published_rows(root)
    dataset = publication["dataset"]
    if dataset.get("dataset_origin") != MARKET_ORIGIN:
        raise DatasetAdmissionError("a synthetic dataset cannot be admitted")
    if dataset.get("warnings"):
        raise DatasetAdmissionError(
            "qualified admission rejects dataset quality warnings"
        )
    coverage = _object(record.get("coverage"), "coverage")
    if coverage.get("survivorship_completeness_independently_verified") is not True:
        raise DatasetAdmissionError(
            "qualified admission requires independent survivorship completeness evidence"
        )
    if dataset.get("providers") != sorted({row["event"]["provider"] for row in rows}):
        raise DatasetAdmissionError("manifest providers differ from dataset rows")
    if dataset.get("created_at_utc_ns") != receipt.as_of_ns:
        raise DatasetAdmissionError(
            "admission as-of differs from the dataset knowledge boundary"
        )
    if dataset.get("universe_id") != receipt.universe_id or dataset.get(
        "universe_membership_filter_applied"
    ) is not True:
        raise DatasetAdmissionError(
            "qualified admission requires the declared PIT universe filter"
        )
    binding = bind_published_dataset(root)
    expected = {
        "dataset_id": receipt.dataset_id,
        "dataset_version": receipt.dataset_version,
        "dataset_manifest_sha256": receipt.manifest_sha256,
    }
    for name, value in expected.items():
        if binding.get(name) != value:
            raise DatasetAdmissionError(
                f"published release {name} differs from the record"
            )
    if binding["dataset_lineage"].get("data_sha256") != receipt.data_sha256:
        raise DatasetAdmissionError("published release data digest differs")

    lineage = _object(record.get("lineage"), "lineage")
    dataset_record = _object(record.get("dataset"), "dataset")
    source_scope = _scope(
        dataset_record.get("source_scope"), "dataset.source_scope"
    )
    rights = _object(record.get("rights"), "rights")
    as_of_date = _utc_date_from_ns(receipt.as_of_ns)
    if rights.get("review_date") != as_of_date.isoformat():
        raise DatasetAdmissionError(
            "qualified rights review must be known on the dataset as-of date"
        )
    _validity_date(
        rights,
        "valid_until",
        "rights.valid_until",
        as_of_date,
        required=True,
    )
    if lineage.get("knowledge_time_ns") != receipt.as_of_ns:
        raise DatasetAdmissionError(
            "qualified lineage must use one coordinated knowledge boundary"
        )
    rights_digest = _detached_declaration_digest(
        record, "rights", "record_sha256", raw_capture_root
    )
    coverage_digest = _detached_declaration_digest(
        record, "coverage", "certificate_sha256", raw_capture_root
    )
    sidecar = read_identity_sidecar_v2(
        root / "manifest.json", registry_revision
    )
    registry_digest = _digest(
        lineage,
        "instrument_identity_source_sha256",
        "lineage.instrument_identity_source_sha256",
    )
    if sidecar["registry_source_sha256"] != registry_digest:
        raise DatasetAdmissionError("registry source digest differs from lineage")
    registry_payload = _capture_bytes(raw_capture_root, registry_digest)
    try:
        source_revision = registry_revision_from_dict(
            strict_json_loads(registry_payload)
        )
    except (ValidationError, ValueError) as exc:
        raise DatasetAdmissionError("registry source bytes are invalid") from exc
    if source_revision.as_dict() != registry_revision.as_dict():
        raise DatasetAdmissionError(
            "registry revision differs from its content-addressed source"
        )

    calendar_digest = _digest(
        lineage, "calendar_source_sha256", "lineage.calendar_source_sha256"
    )
    calendar_revision = _text(
        lineage, "calendar_revision", "lineage.calendar_revision"
    )
    calendar_reference = _text(
        lineage,
        "calendar_source_reference",
        "lineage.calendar_source_reference",
    )
    if sidecar["calendar"] != {
        "captured_at": sidecar["calendar"].get("captured_at"),
        "document_digest": calendar_revision,
        "source_reference": calendar_reference,
        "source_sha256": calendar_digest,
    }:
        raise DatasetAdmissionError("calendar revision binding differs from lineage")
    try:
        calendar = parse_calendar(_capture_bytes(raw_capture_root, calendar_digest))
    except ValueError as exc:
        raise DatasetAdmissionError("calendar source artifact is invalid") from exc
    if (
        calendar.digest != calendar_revision
        or calendar.source_reference != calendar_reference
        or sidecar["calendar"].get("captured_at") != calendar.captured_at
    ):
        raise DatasetAdmissionError("calendar document revision mismatch")

    knowledge_mode = dataset.get("knowledge_mode", "LEGACY_PER_EVENT")
    coordinated_snapshot = None
    if knowledge_mode == "COORDINATED_SNAPSHOT":
        from nirnay.research.coordinated_pit import (
            SNAPSHOT_FILENAME,
            read_coordinated_snapshot,
        )

        try:
            coordinated_snapshot = read_coordinated_snapshot(
                (root / SNAPSHOT_FILENAME).read_bytes()
            )
        except (OSError, ValueError) as exc:
            raise DatasetAdmissionError(
                "coordinated snapshot artifact is invalid"
            ) from exc
        if (
            coordinated_snapshot.knowledge_utc_ns != receipt.as_of_ns
            or dataset.get("coordinated_snapshot_sha256")
            != coordinated_snapshot.digest
            or dataset.get("reference_artifact_sha256")
            != coordinated_snapshot.reference_artifact_sha256
        ):
            raise DatasetAdmissionError(
                "manifest differs from coordinated snapshot identity"
            )
    elif knowledge_mode != "LEGACY_PER_EVENT":
        raise DatasetAdmissionError("unsupported dataset knowledge mode")

    action_digest = _digest(
        lineage,
        "corporate_action_source_sha256",
        "lineage.corporate_action_source_sha256",
    )
    action_revision = _text(
        lineage,
        "corporate_action_revision",
        "lineage.corporate_action_revision",
    )
    if (
        sidecar["corporate_actions"].get("ledger_digest") != action_revision
        or sidecar["corporate_actions"].get("source_sha256") != action_digest
    ):
        raise DatasetAdmissionError("corporate-action revision binding differs")
    if coordinated_snapshot is not None:
        if sidecar["corporate_actions"] != (
            coordinated_snapshot.corporate_action_sidecar_binding()
        ):
            raise DatasetAdmissionError(
                "coordinated corporate-action sidecar binding differs"
            )
        ledger = None
    else:
        try:
            action_document = strict_json_loads(
                _capture_bytes(raw_capture_root, action_digest)
            )
            if not isinstance(action_document, dict) or set(action_document) != {
                "events"
            }:
                raise ValueError("corporate-action ledger must contain exactly events")
            raw_events = action_document["events"]
            if not isinstance(raw_events, list) or any(
                not isinstance(item, Mapping) for item in raw_events
            ):
                raise ValueError("corporate-action events must be objects")
            ledger = ActionLedger(
                [event_from_mapping(item) for item in raw_events]
            )
        except (KeyError, TypeError, ValidationError, ValueError) as exc:
            raise DatasetAdmissionError("corporate-action ledger is invalid") from exc
        if ledger.digest != action_revision or sidecar["corporate_actions"].get(
            "event_count"
        ) != len(ledger.events):
            raise DatasetAdmissionError("corporate-action ledger revision mismatch")
        if any(item.ingested_at is None for item in ledger.events):
            raise DatasetAdmissionError(
                "corporate-action evidence lacks an ingestion knowledge boundary"
            )

    available = _strict_provider_evidence(
        receipt, provider_evidence_ledger, raw_capture_root, source_scope
    )
    universe_digest = _digest(
        lineage, "universe_source_sha256", "lineage.universe_source_sha256"
    )
    universe_version, records = _universe_records(
        _capture_bytes(raw_capture_root, universe_digest)
    )
    if universe_version != lineage.get("universe_version"):
        raise DatasetAdmissionError("universe source revision differs from lineage")
    proofs = {
        (
            item["provider"],
            item["provider_instrument_id"],
            item["market_date"],
            item["known_at_utc_ns"],
            item["canonical_instrument_id"],
            item["listing_id"],
        ): item
        for item in sidecar["identity_resolution_proofs"]
    }
    used_proof_keys: set[tuple] = set()
    required: dict[str, _SourceRequirement] = {
        "registry": _SourceRequirement(registry_digest, "REGISTRY"),
        "calendar": _SourceRequirement(calendar_digest, "CALENDAR"),
        "corporate_actions": _SourceRequirement(
            action_digest, "CORPORATE_ACTION"
        ),
        "universe": _SourceRequirement(universe_digest, "UNIVERSE"),
        "rights": _SourceRequirement(rights_digest, "RIGHTS"),
        "coverage": _SourceRequirement(coverage_digest, "COVERAGE"),
    }
    seen_event_ids: set[str] = set()
    previous_row_key: tuple | None = None
    for index, row in enumerate(rows, 1):
        event, received = _strict_event_row(row, receipt.as_of_ns, source_scope)
        row_key = (
            received,
            row.get("instrument_id"),
            event["provider"],
            event["event_id"],
        )
        if previous_row_key is not None and row_key < previous_row_key:
            raise DatasetAdmissionError("dataset rows are not canonically ordered")
        previous_row_key = row_key
        if event["event_id"] in seen_event_ids:
            raise DatasetAdmissionError("duplicate canonical event identity")
        seen_event_ids.add(event["event_id"])
        for field in ("raw_sha256", "source_frame_sha256"):
            digest = event.get(field)
            if not isinstance(digest, str):
                raise DatasetAdmissionError(
                    f"row {index} lacks required capture lineage: {field}"
                )
            required[f"row-{index}-{field}"] = _SourceRequirement(
                digest,
                "MARKET_OBSERVATION",
                provider=event["provider"],
                market_date=row["session_date_ist"],
            )
        proof_knowledge_ns = (
            event.get("received_utc_ns")
            if coordinated_snapshot is None
            else coordinated_snapshot.knowledge_utc_ns
        )
        key = (
            event.get("provider"),
            event.get("provider_instrument_id"),
            row.get("session_date_ist"),
            proof_knowledge_ns,
            row.get("instrument_id"),
            row.get("listing_id"),
        )
        proof = proofs.get(key)
        if proof is None:
            raise DatasetAdmissionError(
                f"row {index} has no exact instrument resolution proof"
            )
        used_proof_keys.add(key)
        if proof["instrument_class"] != "CASH_EQUITY":
            raise DatasetAdmissionError("qualified v1 release must be cash-equity")
        if (
            proof["exchange"] != row.get("venue")
            or proof["exchange"] != source_scope["venue"]
            or proof["segment"] != source_scope["segment"]
        ):
            raise DatasetAdmissionError(
                "row venue or segment differs from identity proof or scope"
            )
        listing_records = [
            item
            for item in registry_revision.records
            if item.record_kind == "LISTING"
            and item.family_id == proof["listing_id"]
            and item.payload_digest == proof["listing_observation_digest"]
        ]
        mapping_records = [
            item
            for item in registry_revision.records
            if item.record_kind == "PROVIDER_MAPPING"
            and item.family_id
            == f"{proof['provider']}:{proof['provider_instrument_id']}"
            and item.payload_digest
            == proof["provider_mapping_observation_digest"]
        ]
        definition_records = [
            item
            for item in registry_revision.records
            if item.record_kind == "INSTRUMENT_DEFINITION"
            and item.family_id == proof["canonical_instrument_id"]
            and item.payload.get("identity_definition_digest")
            == proof["identity_definition_digest"]
        ]
        if (
            len(listing_records) != 1
            or len(mapping_records) != 1
            or len(definition_records) != 1
            or listing_records[0].source_digest
            != row.get("listing_source_sha256")
        ):
            raise DatasetAdmissionError(
                "registry observation or instrument substitution detected"
            )
        required[f"row-{index}-listing"] = _SourceRequirement(
            listing_records[0].source_digest, "REGISTRY"
        )
        required[f"row-{index}-provider-mapping"] = _SourceRequirement(
            mapping_records[0].source_digest, "REGISTRY"
        )
        required[f"row-{index}-definition"] = _SourceRequirement(
            definition_records[0].source_digest, "REGISTRY"
        )
        if query_session(
            calendar,
            row["session_date_ist"],
            proof["exchange"],
            proof["segment"],
            _second_text(proof_knowledge_ns),
        ).found is not True:
            raise DatasetAdmissionError(
                f"row {index} has no observable exchange session"
            )
        _verify_universe_row(
            row,
            records,
            receipt.universe_id,
            lineage["universe_source_reference"],
            knowledge_ns=proof_knowledge_ns,
        )
        required[f"row-{index}-universe"] = _SourceRequirement(
            row["universe_membership_source_sha256"], "UNIVERSE"
        )
        if coordinated_snapshot is not None:
            reference = coordinated_snapshot.reference.reference_data
            selected = reference.known_actions(
                row["instrument_id"],
                known_at_ns=coordinated_snapshot.knowledge_utc_ns,
            )
            known_action_ids = tuple(action.action_id for action in selected)
            if tuple(row.get("known_action_ids", [])) != known_action_ids:
                raise DatasetAdmissionError(
                    "row corporate-action knowledge selection differs from snapshot"
                )
            revision_lineage = tuple(
                action_id
                for action in selected
                for action_id in reference.action_revision_lineage(
                    action,
                    known_at_ns=coordinated_snapshot.knowledge_utc_ns,
                )
            )
            if tuple(row.get("action_revision_lineage", [])) != revision_lineage:
                raise DatasetAdmissionError(
                    "row corporate-action revision lineage differs from snapshot"
                )
            expected_sources = sorted(
                {
                    action.source_sha256
                    for action in reference.actions
                    if action.action_id in revision_lineage
                }
            )
            if row.get("action_source_hashes", []) != expected_sources:
                raise DatasetAdmissionError(
                    "row corporate-action source hashes differ from snapshot"
                )
            factor, adjustment_ids = reference.split_adjustment(
                row["instrument_id"],
                observation_date=dt.date.fromisoformat(row["session_date_ist"]),
                decision_knowledge_ns=coordinated_snapshot.knowledge_utc_ns,
            )
            if tuple(row.get("action_lineage", [])) != adjustment_ids:
                raise DatasetAdmissionError(
                    "row corporate-action adjustment lineage differs from snapshot"
                )
            actual_factor = Fraction(
                row["split_price_factor_num"], row["split_price_factor_den"]
            )
            if actual_factor != factor:
                raise DatasetAdmissionError(
                    "row corporate-action adjustment factor differs from snapshot"
                )
            actions_by_id = {action.action_id: action for action in reference.actions}
            for action_id in revision_lineage:
                action = actions_by_id[action_id]
                if action.source_id != lineage["corporate_action_source_reference"]:
                    raise DatasetAdmissionError(
                        "corporate-action source reference differs from lineage"
                    )
                if action.kind not in {"split", "bonus", "dividend"}:
                    raise DatasetAdmissionError(
                        "dataset contains an unapproved corporate-action transform"
                    )
                required[f"row-{index}-action-{action_id}"] = _SourceRequirement(
                    action.source_sha256, "CORPORATE_ACTION"
                )
        else:
            selected = ledger.as_known(
                row["instrument_id"], _second_text(received)
            )
            known_action_ids = tuple(
                item.corporate_action_id for item in selected
            )
            if tuple(row.get("known_action_ids", [])) != known_action_ids:
                raise DatasetAdmissionError(
                    "row corporate-action knowledge selection differs from the ledger"
                )
            if any(
                item.canonical_instrument_id == row["instrument_id"]
                and item.revision != 1
                for item in ledger.events
            ):
                raise DatasetAdmissionError(
                    "revised PIT corporate-action lineage requires the coordinated "
                    "producer contract"
                )
            if tuple(row.get("action_revision_lineage", [])) != known_action_ids:
                raise DatasetAdmissionError(
                    "row corporate-action revision lineage differs from the ledger"
                )
            expected_action_sources = sorted(
                {item.source_digest for item in selected}
            )
            if row.get("action_source_hashes", []) != expected_action_sources:
                raise DatasetAdmissionError(
                    "row corporate-action source hashes differ from the ledger"
                )
            factor = Fraction(1, 1)
            adjustment_ids: list[str] = []
            for action in selected:
                if knowledge_time(action) > EPOCH + dt.timedelta(
                    microseconds=received // 1_000
                ):
                    raise DatasetAdmissionError("future-known corporate action used")
                if action.source != lineage["corporate_action_source_reference"]:
                    raise DatasetAdmissionError(
                        "corporate-action source reference differs from lineage"
                    )
                required[f"row-{index}-action-{action.corporate_action_id}"] = (
                    _SourceRequirement(action.source_digest, "CORPORATE_ACTION")
                )
                if action.action_type not in {
                    "SPLIT",
                    "BONUS",
                    "DIVIDEND",
                    "CASH_DIVIDEND",
                }:
                    raise DatasetAdmissionError(
                        "dataset contains an unapproved corporate-action transform"
                    )
                if (
                    action.action_type in {"SPLIT", "BONUS"}
                    and action.ex_date is not None
                    and action.ex_date > row["session_date_ist"]
                ):
                    if action.ratio is None or action.ratio <= 0:
                        raise DatasetAdmissionError(
                            "corporate-action ratio is missing or invalid"
                        )
                    ratio = Fraction(str(action.ratio))
                    if action.action_type == "BONUS":
                        ratio += 1
                    factor /= ratio
                    adjustment_ids.append(action.corporate_action_id)
            if tuple(row.get("action_lineage", [])) != tuple(adjustment_ids):
                raise DatasetAdmissionError(
                    "row corporate-action adjustment lineage differs from the ledger"
                )
            try:
                actual_factor = Fraction(
                    row["split_price_factor_num"], row["split_price_factor_den"]
                )
            except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
                raise DatasetAdmissionError(
                    "row corporate-action adjustment factor is invalid"
                ) from exc
            if actual_factor != factor:
                raise DatasetAdmissionError(
                    "row corporate-action adjustment factor differs from the ledger"
                )
    if used_proof_keys != set(proofs):
        raise DatasetAdmissionError(
            "identity sidecar contains unused or substituted proofs"
        )
    _require_source_digests(required, available)
    _strict_feature_specs(dataset, rows)
    return verification


def admit_published_dataset(
    dataset_dir: str | Path,
    admission_path: str | Path,
    *,
    provider_evidence_ledger: object | None = None,
    require_provider_evidence: bool = False,
    registry_revision: object | None = None,
    trusted_public_keys: dict[str, str] | None = None,
    raw_capture_root: str | Path | None = None,
) -> dict[str, Any]:
    """Admit only a signed, identity-bound and evidence-qualified release."""
    record = _object(load_admission(admission_path), "admission record")
    receipt = validate_dataset_admission(
        record,
        provider_evidence_ledger=provider_evidence_ledger,
        require_provider_evidence=require_provider_evidence,
    )
    root = Path(dataset_dir)
    if root.is_symlink() or not root.is_dir():
        raise DatasetAdmissionError(
            "published dataset directory is missing or redirected"
        )
    _strict_record_shape(record)
    if (
        registry_revision is None
        or provider_evidence_ledger is None
        or raw_capture_root is None
        or not receipt.provider_evidence_entry_ids
    ):
        raise DatasetAdmissionError(
            "qualified admission requires registry, provider and raw-capture evidence"
        )
    try:
        verification = _strict_release_verification(
            root,
            receipt,
            _object(record, "admission record"),
            registry_revision=registry_revision,
            provider_evidence_ledger=provider_evidence_ledger,
            trusted_public_keys=trusted_public_keys or {},
            raw_capture_root=Path(raw_capture_root),
        )
    except DatasetAdmissionError:
        raise
    except (KeyError, RuntimeError, TypeError, ValueError) as exc:
        raise DatasetAdmissionError(str(exc)) from exc
    return {
        **receipt.as_dict(),
        "verification_status": verification["status"],
        "cryptographic_signature_verified": True,
        "signature_key_id": verification["signature_key_id"],
        "identity_schema_version": "dataset-identity-v2",
    }
