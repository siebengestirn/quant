"""Fail-closed tests for NP-02 source authority and capture registration.

All values below are synthetic fixtures. They prove local policy behaviour
only; they do not represent a real entitlement, capture or qualified dataset.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest

from nirnay.contracts.canonical_json import canonical_json_bytes
from nirnay.contracts.provider_evidence import (
    ProviderEvidenceEntry,
    ReconciliationStatus,
    ValidationStatus,
    validate_entry,
)
from nirnay.data import acquisition as acq
from nirnay.data.provider_evidence import ProviderEvidenceLedger

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "contracts" / "authoritative-capture-v1.schema.json"

SCOPE = {
    "provider": "nse",
    "product": "NSE-CM-REFERENCE",
    "venue": "NSE",
    "segment": "NSE_EQ",
}
CONFIRMED_AT = "2026-01-01T00:00:00Z"
VALID_FROM = "2026-01-01T00:00:00Z"
VALID_UNTIL = "2026-12-31T23:59:59Z"
CAPTURED_AT = "2026-01-02T03:04:05Z"
ARTIFACT_DIGEST = "a" * 64
FETCHER_COMMIT = "b" * 40
EVIDENCE_REF = "SYNTHETIC-ENTITLEMENT-REF"
NSE_URL = "https://archives.nseindia.com/content/holidays.json"


def _authority(**overrides: object) -> acq.DataAuthorityRecord:
    """Build one synthetic confirmed source authority."""
    values: dict[str, object] = {
        "authority_id": "SYNTHETIC-AUTHORITY-1",
        "provider": "nse",
        "product": "NSE-CM-REFERENCE",
        "venue": "NSE",
        "segment": "NSE_EQ",
        "legal_provider_identity": "Synthetic Exchange Limited",
        "account_or_subscription": "SYNTHETIC-SUBSCRIPTION",
        "allowed_operations": (
            "capture",
            "internal_analytics",
            "retention",
            "store",
        ),
        "storage_retention_rights": "Private retention permitted",
        "historical_access_conditions": "Synthetic reference access",
        "live_feed_rights": "Not granted for this fixture",
        "redistribution_restrictions": "No redistribution to third parties",
        "redistribution_permitted": False,
        "confirmation_status": acq.CONFIRMED,
        "evidence_reference": EVIDENCE_REF,
        "confirmation_artifact_digest": ARTIFACT_DIGEST,
        "confirmed_at_utc": CONFIRMED_AT,
        "valid_from_utc": VALID_FROM,
        "valid_until_utc": VALID_UNTIL,
        "retention_basis": "Synthetic written confirmation",
    }
    values.update(overrides)
    return acq.DataAuthorityRecord(**values)


def _unconfirmed(
    status: str, **overrides: object
) -> acq.DataAuthorityRecord:
    """Build one synthetic pending or denied authority without confirmations."""
    values: dict[str, object] = _authority().to_dict()
    values["allowed_operations"] = tuple(values["allowed_operations"])
    values.update(
        {
            "confirmation_status": status,
            "confirmation_artifact_digest": None,
            "confirmed_at_utc": None,
            "valid_from_utc": None,
            "valid_until_utc": None,
        }
    )
    values.update(overrides)
    return acq.DataAuthorityRecord(**values)


def _plan(
    authority: acq.DataAuthorityRecord | None = None,
    **overrides: object,
) -> acq.CapturePlan:
    """Build one synthetic capture plan bound to the given authority."""
    bound = authority if authority is not None else _authority()
    values: dict[str, object] = {
        "role": acq.ROLE_CALENDAR,
        "provider_or_exchange": "nse",
        "source_url": NSE_URL,
        "source_reference": "SYNTHETIC-CALENDAR-2026",
        "market_date": "2026-01-02",
        "data_classification": "EXCHANGE_OFFICIAL_CAPTURE",
        "capture_timestamp_utc": CAPTURED_AT,
        "entitlement_ref": EVIDENCE_REF,
        "licensing_and_retention_status": "PRIVATE_RETENTION_PERMITTED",
        "fetcher_commit": FETCHER_COMMIT,
        "fetcher_version": "synthetic-fetcher-1",
        "schema_version": "synthetic-calendar-1",
        "instrument_master_version": "SYNTHETIC-IM-1",
        "source_request_id": "SYNTHETIC-REQUEST-1",
        "source_response_id": "SYNTHETIC-RESPONSE-1",
        "dataset_scope": dict(SCOPE),
        "authority_digest": bound.digest,
    }
    values.update(overrides)
    return acq.CapturePlan(**values)


def test_authority_round_trip_and_digest_are_deterministic() -> None:
    authority = _authority()
    document = authority.to_dict()
    restored = acq.authority_from_dict(document)
    assert restored == authority
    assert restored.digest == authority.digest
    assert len(authority.digest) == 64
    assert authority.scope == {
        "provider": "nse",
        "product": "NSE-CM-REFERENCE",
        "venue": "NSE",
        "segment": "NSE_EQ",
    }


def test_authority_from_dict_rejects_missing_or_unknown_fields() -> None:
    document = _authority().to_dict()
    missing = dict(document)
    del missing["retention_basis"]
    with pytest.raises(ValueError, match="missing or unknown"):
        acq.authority_from_dict(missing)
    extra = {**document, "unexpected": "value"}
    with pytest.raises(ValueError, match="missing or unknown"):
        acq.authority_from_dict(extra)
    with pytest.raises(ValueError, match="must be an object"):
        acq.authority_from_dict(["not", "an", "object"])
    bad_ops = {**document, "allowed_operations": "capture"}
    with pytest.raises(ValueError, match="list of strings"):
        acq.authority_from_dict(bad_ops)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"confirmation_status": acq.PENDING}, "confirmation"),
        ({"confirmation_status": acq.DENIED}, "confirmation"),
        ({"confirmation_status": "MAYBE"}, "confirmation_status"),
        ({"confirmation_artifact_digest": None}, "artifact digest"),
        ({"confirmed_at_utc": "2026-01-01"}, "strict UTC"),
        ({"valid_until_utc": VALID_FROM}, "must precede"),
        ({"confirmed_at_utc": "2027-01-01T00:00:00Z"}, "must not follow"),
        ({"allowed_operations": ("store", "capture")}, "sorted unique"),
        ({"allowed_operations": ("capture", "publish")}, "sorted unique"),
        ({"allowed_operations": ()}, "sorted unique"),
        ({"venue": "BSE"}, "venue must be NSE"),
        ({"segment": "NSE_FO"}, "segment must be NSE_EQ"),
        ({"provider": "UNKNOWN"}, "provider must be a known string"),
        ({"redistribution_permitted": 1}, "boolean"),
        ({"authority_id": "bad id"}, "authority_id"),
    ],
)
def test_authority_fails_closed_on_incomplete_or_broader_terms(
    overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _authority(**overrides)


def test_unconfirmed_authority_rejects_confirmation_fields() -> None:
    with pytest.raises(ValueError, match="unconfirmed authority"):
        _authority(confirmation_status=acq.PENDING)
    pending = _unconfirmed(acq.PENDING)
    assert pending.digest != _authority().digest


def test_valid_capture_plans_pass_policy_for_supported_roles() -> None:
    assert acq.capture_plan_errors(_plan()) == ()
    upstox = _plan(
        role=acq.ROLE_MARKET_OBSERVATION,
        provider_or_exchange="upstox",
        source_url="https://api.upstox.com/v3/historical-candle/x",
        data_classification="PROVIDER_API_CAPTURE",
        authority_digest=_authority(
            provider="upstox",
            product="NSE-CM-HISTORICAL",
            authority_id="SYNTHETIC-AUTHORITY-2",
        ).digest,
        dataset_scope={
            **SCOPE,
            "provider": "upstox",
            "product": "NSE-CM-HISTORICAL",
        },
    )
    assert acq.capture_plan_errors(upstox) == ()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"role": "ORDER"}, "unknown capture role"),
        ({"source_url": "http://archives.nseindia.com/x"}, "https"),
        (
            {"source_url": "https://example.com/x"},
            "not permitted for role by source policy",
        ),
        (
            {"source_url": "https://user:pass@archives.nseindia.com/x"},
            "credentials",
        ),
        (
            {"source_url": "https://archives.nseindia.com:8443/x"},
            "default HTTPS port",
        ),
        ({"source_url": "https://archives.nseindia.com/x#frag"}, "fragment"),
        ({"source_url": "https://archives.nseindia.com/x y"}, "whitespace"),
        (
            {"provider_or_exchange": "upstox"},
            "not permitted for role by source policy",
        ),
        (
            {"data_classification": "PROVIDER_API_CAPTURE"},
            "not permitted for role by source policy",
        ),
        ({"market_date": "2026-02-30"}, "market_date"),
        ({"market_date": "02-01-2026"}, "market_date"),
        ({"data_classification": "UNKNOWN_CLASS"}, "data_classification"),
        ({"capture_timestamp_utc": "2026-01-02T03:04:05+00:00"}, "UTC instant"),
        ({"fetcher_commit": "abc"}, "40-character"),
        ({"fetcher_version": "TBD"}, "fetcher_version"),
        ({"source_request_id": ""}, "source_request_id"),
        ({"dataset_scope": {**SCOPE, "venue": "BSE"}}, "venue must be NSE"),
        ({"dataset_scope": {"provider": "nse"}}, "four scope fields"),
        ({"authority_digest": "not-a-digest"}, "authority_digest"),
    ],
)
def test_capture_plan_rejects_unpermitted_or_incomplete_sources(
    overrides: dict[str, object], message: str
) -> None:
    errors = " ".join(acq.capture_plan_errors(_plan(**overrides)))
    assert message in errors


def test_capture_plan_requires_typed_plan() -> None:
    assert acq.capture_plan_errors("not-a-plan") == (
        "capture plan must be a CapturePlan",
    )


def test_authorization_accepts_only_bound_confirmed_private_capture() -> None:
    authority = _authority()
    plan = _plan(authority)
    assert acq.authorization_errors(plan, authority) == ()
    acq.require_authorized_capture(plan, authority)


@pytest.mark.parametrize(
    ("plan_change", "authority_change", "message"),
    [
        ({}, {"confirmation_status": acq.PENDING}, "not account-specific"),
        ({}, {"confirmation_status": acq.DENIED}, "not account-specific"),
        ({}, {"redistribution_permitted": True}, "redistribution"),
        ({}, {"allowed_operations": ("capture", "store")}, "retention"),
        ({"entitlement_ref": "OTHER-REF"}, {}, "entitlement_ref"),
        ({"dataset_scope": {**SCOPE, "product": "OTHER"}}, {}, "scope differs"),
        (
            {"capture_timestamp_utc": "2025-12-31T23:59:59Z"},
            {},
            "precedes authority confirmation",
        ),
        (
            {"capture_timestamp_utc": "2027-01-01T00:00:00Z"},
            {},
            "outside authority validity",
        ),
        ({"authority_digest": "c" * 64}, {}, "authority_digest"),
    ],
)
def test_authorization_rejects_unbound_or_unconfirmed_capture(
    plan_change: dict[str, object],
    authority_change: dict[str, object],
    message: str,
) -> None:
    status = authority_change.get("confirmation_status")
    if isinstance(status, str) and status != acq.CONFIRMED:
        authority = _unconfirmed(
            status,
            **{
                key: value
                for key, value in authority_change.items()
                if key != "confirmation_status"
            },
        )
    else:
        authority = _authority(**authority_change)
    plan = _plan(_authority(), **plan_change)
    with pytest.raises(acq.CapturePolicyError, match=message):
        acq.require_authorized_capture(plan, authority)


def test_authorization_rejects_provider_mismatch_after_policy() -> None:
    authority = _authority(provider="Upstox")
    plan = _plan(authority, provider_or_exchange="nse")
    errors = acq.authorization_errors(plan, authority)
    assert "capture provider differs from authority provider" in errors
    assert "capture dataset_scope differs from authority scope" in errors


def test_authorization_requires_typed_inputs() -> None:
    authority = _authority()
    assert acq.authorization_errors("not-a-plan", authority) == (
        "capture plan must be a CapturePlan",
    )
    errors = acq.authorization_errors(_plan(), "not-an-authority")
    assert "authority must be a DataAuthorityRecord" in errors


def test_register_capture_archives_content_and_stays_unverified(
    tmp_path: Path,
) -> None:
    authority = _authority()
    plan = _plan(authority)
    raw = b'{"synthetic":"calendar"}'
    decoded = b"market_date,is_open\n2026-01-02,true\n"
    archive = tmp_path / "archive"
    registered = acq.register_authoritative_capture(
        plan,
        authority,
        raw_bytes=raw,
        decoded_bytes=decoded,
        archive_root=archive,
    )
    raw_digest = hashlib.sha256(raw).hexdigest()
    decoded_digest = hashlib.sha256(decoded).hexdigest()
    assert registered.raw_path == archive / "raw" / f"{raw_digest}.bin"
    assert registered.raw_path.read_bytes() == raw
    assert (
        registered.decoded_path == archive / "decoded" / f"{decoded_digest}.bin"
    )
    assert registered.decoded_path.read_bytes() == decoded
    manifest_bytes = registered.manifest_path.read_bytes()
    assert hashlib.sha256(manifest_bytes).hexdigest() == (
        registered.manifest_digest
    )
    manifest = json.loads(manifest_bytes)
    assert manifest["qualification_status"] == (
        "UNVERIFIED_PENDING_RECONCILIATION"
    )
    assert manifest["authority_digest"] == authority.digest
    entry = registered.entry
    assert entry.validation_status == ValidationStatus.UNVERIFIED.value
    assert entry.reconciliation_status == ReconciliationStatus.NOT_RUN.value
    assert entry.reconciliation_report_digest == "UNKNOWN"
    assert entry.qualified() is False
    assert validate_entry(entry.to_dict()) == []
    assert manifest["evidence_entry"] == entry.to_dict()
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(manifest)


def test_register_capture_idempotent_for_identical_bytes(
    tmp_path: Path,
) -> None:
    authority = _authority()
    plan = _plan(authority)
    first = acq.register_authoritative_capture(
        plan,
        authority,
        raw_bytes=b"raw",
        decoded_bytes=b"decoded",
        archive_root=tmp_path / "archive",
    )
    second = acq.register_authoritative_capture(
        plan,
        authority,
        raw_bytes=b"raw",
        decoded_bytes=b"decoded",
        archive_root=tmp_path / "archive",
    )
    assert first.manifest_digest == second.manifest_digest
    assert first.manifest_path.read_bytes() == second.manifest_path.read_bytes()


@pytest.mark.parametrize("field", ["raw_bytes", "decoded_bytes"])
def test_register_capture_rejects_empty_or_invalid_payloads(
    tmp_path: Path, field: str
) -> None:
    authority = _authority()
    plan = _plan(authority)
    payloads: dict[str, object] = {
        "raw_bytes": b"raw",
        "decoded_bytes": b"decoded",
    }
    payloads[field] = b""
    with pytest.raises(ValueError, match="must not be empty"):
        acq.register_authoritative_capture(
            plan,
            authority,
            archive_root=tmp_path,
            **payloads,
        )
    payloads[field] = "text-not-bytes"
    with pytest.raises(ValueError, match="must be bytes"):
        acq.register_authoritative_capture(
            plan,
            authority,
            archive_root=tmp_path,
            **payloads,
        )


def test_register_capture_rejects_symlinked_archive_root(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="must not be a symlink"):
        acq.register_authoritative_capture(
            _plan(),
            _authority(),
            raw_bytes=b"raw",
            decoded_bytes=b"decoded",
            archive_root=link,
        )


def test_register_capture_rejects_existing_conflicting_content_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = _authority()
    plan = _plan(authority)
    archive = tmp_path / "archive"
    acq.register_authoritative_capture(
        plan,
        authority,
        raw_bytes=b"raw",
        decoded_bytes=b"decoded",
        archive_root=archive,
    )
    raw_path = archive / "raw" / f"{hashlib.sha256(b'raw').hexdigest()}.bin"
    raw_path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="different bytes"):
        acq.register_authoritative_capture(
            plan,
            authority,
            raw_bytes=b"raw",
            decoded_bytes=b"decoded",
            archive_root=archive,
        )


def _qualified_entry(
    role: str = "CALENDAR",
    *,
    captured: str = CAPTURED_AT,
    verified: bool = True,
    reconciled: bool = True,
    scope: dict[str, str] | None = None,
) -> ProviderEvidenceEntry:
    """Build one synthetic evidence entry with the requested dispositions."""
    entry = ProviderEvidenceEntry(
        provider_or_exchange="nse",
        source_url=NSE_URL,
        source_reference=f"SYNTHETIC-{role}",
        data_classification="EXCHANGE_OFFICIAL_CAPTURE",
        capture_timestamp_utc=captured,
        market_date="2026-01-02",
        entitlement_ref=EVIDENCE_REF,
        licensing_and_retention_status="PRIVATE_RETENTION_PERMITTED",
        raw_sha256="c" * 64,
        decoded_sha256="d" * 64,
        schema_version="synthetic-schema-1",
        fetcher_commit=FETCHER_COMMIT,
        original_bytes=10,
        decoded_bytes=12,
        validation_status=(
            ValidationStatus.VERIFIED.value
            if verified
            else ValidationStatus.UNVERIFIED.value
        ),
        reconciliation_status=(
            ReconciliationStatus.PASS.value
            if reconciled
            else ReconciliationStatus.NOT_RUN.value
        ),
        reconciliation_report_digest="e" * 64 if reconciled else "UNKNOWN",
        parent_artifact_digests=(),
        revision=1,
        supersedes=None,
        dataset_scope=dict(scope if scope is not None else SCOPE),
        evidence_role=role,
    )
    assert validate_entry(entry.to_dict()) == []
    return entry


def test_qualification_reports_absent_roles_on_empty_ledger() -> None:
    report = acq.evaluate_capture_qualification(
        ProviderEvidenceLedger(),
        required_roles=(acq.ROLE_CALENDAR, acq.ROLE_CORPORATE_ACTION),
        scope=SCOPE,
        as_of_capture_utc=CAPTURED_AT,
    )
    assert report.status == "NOT_QUALIFIED"
    assert [item.status for item in report.roles] == ["ABSENT", "ABSENT"]
    assert report.blockers == (
        "CALENDAR: ABSENT",
        "CORPORATE_ACTION: ABSENT",
    )
    assert report.scope == {
        "provider": "nse",
        "product": "NSE-CM-REFERENCE",
        "venue": "NSE",
        "segment": "NSE_EQ",
    }


def test_qualification_separates_present_but_unqualified_capture() -> None:
    authority = _authority()
    plan = _plan(authority)
    entry = ProviderEvidenceEntry(
        provider_or_exchange=plan.provider_or_exchange,
        source_url=plan.source_url,
        source_reference=plan.source_reference,
        data_classification=plan.data_classification,
        capture_timestamp_utc=plan.capture_timestamp_utc,
        market_date=plan.market_date,
        entitlement_ref=plan.entitlement_ref,
        licensing_and_retention_status=(
            plan.licensing_and_retention_status
        ),
        raw_sha256="1" * 64,
        decoded_sha256="2" * 64,
        schema_version=plan.schema_version,
        fetcher_commit=plan.fetcher_commit,
        original_bytes=3,
        decoded_bytes=4,
        validation_status=ValidationStatus.UNVERIFIED.value,
        reconciliation_status=ReconciliationStatus.NOT_RUN.value,
        reconciliation_report_digest="UNKNOWN",
        parent_artifact_digests=(),
        revision=1,
        supersedes=None,
        dataset_scope=dict(SCOPE),
        evidence_role="CALENDAR",
    )
    ledger = ProviderEvidenceLedger().append(entry)
    report = acq.evaluate_capture_qualification(
        ledger,
        required_roles=(acq.ROLE_CALENDAR,),
        scope=SCOPE,
        as_of_capture_utc=CAPTURED_AT,
    )
    assert report.status == "NOT_QUALIFIED"
    assert report.roles[0].status == "PRESENT_UNQUALIFIED"
    assert report.roles[0].matching_entry_ids == (entry.entry_id,)
    assert report.roles[0].qualified_entry_ids == ()
    assert report.blockers == ("CALENDAR: PRESENT_UNQUALIFIED",)


def test_qualification_requires_verified_and_reconciled_entries() -> None:
    qualified = _qualified_entry()
    unverified = _qualified_entry(verified=False)
    unreconciled = _qualified_entry(reconciled=False)
    other_scope = _qualified_entry(
        scope={**SCOPE, "product": "OTHER-PRODUCT"}
    )
    ledger = ProviderEvidenceLedger(
        (unverified, unreconciled, other_scope, qualified)
    )
    report = acq.evaluate_capture_qualification(
        ledger,
        required_roles=(acq.ROLE_CALENDAR,),
        scope=SCOPE,
        as_of_capture_utc=CAPTURED_AT,
    )
    assert report.status == "QUALIFIED"
    assert report.roles[0].qualified_entry_ids == (qualified.entry_id,)
    assert report.roles[0].matching_entry_ids == tuple(
        sorted(
            (unverified.entry_id, unreconciled.entry_id, qualified.entry_id)
        )
    )
    assert report.blockers == ()


def test_qualification_cutoff_ignores_future_capture() -> None:
    future = _qualified_entry(captured="2026-02-01T00:00:00Z")
    ledger = ProviderEvidenceLedger((future,))
    before = acq.evaluate_capture_qualification(
        ledger,
        required_roles=(acq.ROLE_CALENDAR,),
        scope=SCOPE,
        as_of_capture_utc=CAPTURED_AT,
    )
    assert before.status == "NOT_QUALIFIED"
    assert before.roles[0].status == "ABSENT"
    after = acq.evaluate_capture_qualification(
        ledger,
        required_roles=(acq.ROLE_CALENDAR,),
        scope=SCOPE,
        as_of_capture_utc="2026-02-01T00:00:00Z",
    )
    assert after.status == "QUALIFIED"


def test_qualification_report_digest_is_content_bound() -> None:
    ledger = ProviderEvidenceLedger((_qualified_entry(),))
    report = acq.evaluate_capture_qualification(
        ledger,
        required_roles=(acq.ROLE_CALENDAR,),
        scope=SCOPE,
        as_of_capture_utc=CAPTURED_AT,
    )
    expected = hashlib.sha256(
        canonical_json_bytes(report.to_dict())
    ).hexdigest()
    assert report.report_digest == expected
    assert len(report.report_digest) == 64


@pytest.mark.parametrize(
    ("required_roles", "scope", "instant", "message"),
    [
        ((), SCOPE, CAPTURED_AT, "required_roles"),
        (("CALENDAR", "CALENDAR"), SCOPE, CAPTURED_AT, "required_roles"),
        (("ORDER",), SCOPE, CAPTURED_AT, "unknown role"),
        (("CALENDAR",), SCOPE, "2026-01-02", "as_of_capture_utc"),
        (("CALENDAR",), {**SCOPE, "venue": "BSE"}, CAPTURED_AT, "venue"),
        (("CALENDAR",), {"provider": "nse"}, CAPTURED_AT, "scope"),
    ],
)
def test_qualification_rejects_invalid_request(
    required_roles: tuple[str, ...],
    scope: dict[str, str],
    instant: str,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        acq.evaluate_capture_qualification(
            ProviderEvidenceLedger(),
            required_roles=required_roles,
            scope=scope,
            as_of_capture_utc=instant,
        )


def test_capture_manifest_rejects_claimed_qualification(
    tmp_path: Path,
) -> None:
    authority = _authority()
    plan = _plan(authority)
    registered = acq.register_authoritative_capture(
        plan,
        authority,
        raw_bytes=b"raw",
        decoded_bytes=b"decoded",
        archive_root=tmp_path / "archive",
    )
    manifest = registered.manifest
    tampered = replace(
        registered.entry,
        validation_status=ValidationStatus.VERIFIED.value,
        reconciliation_status=ReconciliationStatus.PASS.value,
        reconciliation_report_digest="f" * 64,
    )
    document = {
        **manifest,
        "evidence_entry": tampered.to_dict(),
        "qualification_status": "QUALIFIED",
    }
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(document)
