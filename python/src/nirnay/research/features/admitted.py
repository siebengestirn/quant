"""Admitted dataset snapshots and verified panels for registered forecasts.

``AdmittedDatasetSnapshot`` binds one strict, signed, identity-verified
published dataset release to its admission receipt, verification evidence,
canonical lineage and registered feature specification. ``VerifiedFeaturePanel``
derives a rectangular price panel only from the admitted snapshot's immutable
rows and re-verifies that derivation against the published directory. Neither
type manufactures data rights, provider evidence or execution authority.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from nirnay.contracts.canonical_json import strict_json_loads
from nirnay.data.provider_evidence import ledger_from_dict
from nirnay.errors import ValidationError
from nirnay.identity.identity import RegistryRecord, RegistryRevision
from nirnay.research.dataset_admission import admit_published_dataset
from nirnay.research.experiments.reproducibility import bind_published_dataset
from nirnay.research.experiments.schema import content_hash
from nirnay.research.features.lineage import (
    FeatureLineage,
    assert_feature_lineage,
    feature_lineage_from_dict,
    validate_feature_lineage,
)
from nirnay.research.features.registry import feature_digest_for
from nirnay.research.point_in_time import verify_published_dataset

_SHA256 = frozenset("0123456789abcdef")
_REQUIRED_RECEIPT_FIELDS = frozenset(
    {
        "contract_version",
        "dataset_id",
        "dataset_version",
        "universe_id",
        "release_id",
        "manifest_sha256",
        "data_sha256",
        "rights_record_reference",
        "coverage_certificate_reference",
        "lineage_basis",
        "as_of_ns",
        "provider_evidence_register_digest",
        "provider_evidence_entry_ids",
        "verification_status",
        "cryptographic_signature_verified",
        "signature_key_id",
        "identity_schema_version",
    }
)
_SNAPSHOT_BODY_FIELDS = (
    "schema_version",
    "dataset_dir",
    "dataset_id",
    "dataset_version",
    "dataset_manifest_sha256",
    "dataset_data_sha256",
    "dataset_as_of_ns",
    "created_at_utc_ns",
    "dataset_lineage",
    "feature_lineage",
    "feature_lineage_sha256",
    "feature_version",
    "feature_digest",
    "admission_receipt",
    "verification",
    "signature_key_id",
    "rows_sha256",
    "admission_path",
    "raw_capture_root",
    "provider_evidence",
    "registry_revision",
)
_PANEL_BODY_FIELDS = (
    "schema_version",
    "source_snapshot_sha256",
    "instruments",
    "timestamps_ns",
    "values",
    "feature_lineage_sha256",
    "feature_digest",
)


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in _SHA256 for character in value)
    )


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _nonnegative_int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _decode_json_object(raw: bytes, name: str) -> dict[str, Any]:
    try:
        decoded = strict_json_loads(raw)
    except ValidationError as exc:
        raise ValueError(f"{name} is malformed JSON") from exc
    if not isinstance(decoded, dict):
        raise ValueError(f"{name} must be a JSON object")
    return decoded


def _decode_rows(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        raise ValueError("dataset rows must be non-empty")
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            row = strict_json_loads(line)
        except ValidationError as exc:
            raise ValueError("dataset rows contain malformed JSON") from exc
        if not isinstance(row, dict):
            raise ValueError("dataset rows must be objects")
        rows.append(row)
    if not rows:
        raise ValueError("dataset rows must be non-empty")
    return rows


def _observation_ns(event: Mapping[str, Any]) -> int:
    for name in (
        "source_timestamp_ns",
        "last_trade_time_ns",
        "received_utc_ns",
    ):
        value = event.get(name)
        if value is not None:
            return _positive_int(value, f"event.{name}")
    raise ValueError("dataset event has no observation timestamp")


def _event_price(event: Mapping[str, Any]) -> Decimal:
    kind = event.get("event_kind")
    if kind not in {"trade", "last_trade_observation"}:
        raise ValueError(
            "verified feature panels require trade observation events"
        )
    raw = event.get("last_price")
    if not isinstance(raw, str):
        raise ValueError("verified feature panel event lacks last_price text")
    try:
        price = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(
            "verified feature panel price is not a decimal"
        ) from exc
    if not price.is_finite() or price <= 0:
        raise ValueError("verified feature panel price must be positive")
    return price


def _derive_panel_rows(
    rows: list[dict[str, Any]], *, minimum_timestamp_ns: int
) -> tuple[
    tuple[str, ...],
    tuple[int, ...],
    tuple[tuple[float, ...], ...],
]:
    if not rows:
        raise ValueError("verified feature panel requires dataset rows")
    by_instrument: dict[str, dict[int, float]] = {}
    for row in rows:
        instrument = _text(row.get("instrument_id"), "row instrument_id")
        event = row.get("event")
        if not isinstance(event, Mapping):
            raise ValueError("dataset row lacks a canonical event")
        observed = _observation_ns(event)
        if observed < minimum_timestamp_ns:
            raise ValueError(
                "feature lineage as-of time exceeds a row observation time"
            )
        price = _event_price(event)
        converted = float(price)
        if not math.isfinite(converted) or converted <= 0.0:
            raise ValueError("verified feature panel price must be finite")
        per_instrument = by_instrument.setdefault(instrument, {})
        if observed in per_instrument:
            raise ValueError(
                "verified feature panel has duplicate instrument observations"
            )
        per_instrument[observed] = converted
    instruments = tuple(sorted(by_instrument))
    if len(instruments) < 2:
        raise ValueError(
            "verified feature panel requires at least two instruments"
        )
    timestamps = tuple(sorted(by_instrument[instruments[0]]))
    if len(timestamps) < 2:
        raise ValueError(
            "verified feature panel requires at least two timestamps"
        )
    for instrument in instruments:
        if tuple(sorted(by_instrument[instrument])) != timestamps:
            raise ValueError(
                "verified feature panel instruments have unequal timestamps"
            )
    values = tuple(
        tuple(by_instrument[instrument][stamp] for stamp in timestamps)
        for instrument in instruments
    )
    return instruments, timestamps, values


def _check_registered_feature(
    lineage: FeatureLineage, lineage_sha256: str
) -> str:
    try:
        expected = feature_digest_for(
            lineage.feature_version, lineage.declared_config
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "dataset feature specification is not registered"
        ) from exc
    if lineage.definition_sha256 != expected:
        raise ValueError(
            "dataset feature definition digest differs from the registry"
        )
    if lineage.digest() != lineage_sha256:
        raise ValueError("dataset feature lineage digest mismatch")
    return expected


@dataclass(frozen=True, slots=True)
class AdmittedDatasetSnapshot:
    """Strict admission evidence and rows for one published dataset."""

    dataset_dir: str
    dataset_id: str
    dataset_version: str
    dataset_manifest_sha256: str
    dataset_data_sha256: str
    dataset_as_of_ns: int
    created_at_utc_ns: int
    feature_version: str
    feature_digest: str
    feature_lineage_sha256: str
    signature_key_id: str
    rows_sha256: str
    admission_path: str
    raw_capture_root: str
    _dataset_lineage_json: str = field(repr=False)
    _feature_lineage_json: str = field(repr=False)
    _admission_json: str = field(repr=False)
    _verification_json: str = field(repr=False)
    _trusted_keys_json: str = field(repr=False)
    _provider_evidence_json: str = field(repr=False)
    _registry_revision_json: str = field(repr=False)
    _rows_bytes: bytes = field(repr=False)
    _snapshot_digest: str = field(repr=False)

    def __post_init__(self) -> None:
        if _is_sha256(self.dataset_manifest_sha256) is False:
            raise ValueError("dataset manifest digest must be SHA-256")
        if _is_sha256(self.dataset_data_sha256) is False:
            raise ValueError("dataset data digest must be SHA-256")
        if _is_sha256(self.feature_digest) is False:
            raise ValueError("feature digest must be SHA-256")
        if _is_sha256(self.feature_lineage_sha256) is False:
            raise ValueError("feature lineage digest must be SHA-256")
        if _is_sha256(self.rows_sha256) is False:
            raise ValueError("rows digest must be SHA-256")
        if not _is_sha256(self._snapshot_digest):
            raise ValueError("snapshot digest must be SHA-256")
        self._validate_stored_parts()
        self._validate_rows_and_feature(self._rows_bytes)
        if content_hash(_snapshot_body(self)) != self._snapshot_digest:
            raise ValueError("admitted dataset snapshot digest mismatch")

    def _validate_stored_parts(self) -> None:
        _text(self.dataset_dir, "dataset_dir")
        _text(self.dataset_id, "dataset_id")
        _text(self.dataset_version, "dataset_version")
        _positive_int(self.dataset_as_of_ns, "dataset_as_of_ns")
        _positive_int(self.created_at_utc_ns, "created_at_utc_ns")
        _text(self.feature_version, "feature_version")
        _text(self.signature_key_id, "signature_key_id")
        if hashlib.sha256(self._rows_bytes).hexdigest() != self.rows_sha256:
            raise ValueError("snapshot rows digest mismatch")
        lineage_raw = _decode_json_object(
            self._dataset_lineage_json.encode("utf-8"),
            "dataset lineage",
        )
        if content_hash(lineage_raw) != content_hash(self.dataset_lineage):
            raise ValueError("snapshot dataset lineage digest mismatch")
        feature = feature_lineage_from_dict(
            json.loads(self._feature_lineage_json)
        )
        if feature is None:
            raise ValueError("snapshot feature lineage is missing")
        if (
            feature.feature_version != self.feature_version
            or feature.digest() != self.feature_lineage_sha256
        ):
            raise ValueError("snapshot feature lineage identity mismatch")
        receipt = _decode_json_object(
            self._admission_json.encode("utf-8"), "admission receipt"
        )
        verification = _decode_json_object(
            self._verification_json.encode("utf-8"), "verification evidence"
        )
        keys = _decode_json_object(
            self._trusted_keys_json.encode("utf-8"), "trusted keys"
        )
        if not isinstance(keys, dict) or not keys:
            raise ValueError("snapshot trusted keys are missing")
        _text(self.admission_path, "admission_path")
        _text(self.raw_capture_root, "raw_capture_root")
        evidence = self.provider_evidence
        ledger = ledger_from_dict(evidence)
        if receipt.get("provider_evidence_register_digest") != ledger.digest:
            raise ValueError("snapshot provider evidence register mismatch")
        _ = self.registry_revision
        if receipt.get("dataset_id") != self.dataset_id:
            raise ValueError("admission receipt dataset_id mismatch")
        if receipt.get("dataset_version") != self.dataset_version:
            raise ValueError("admission receipt dataset_version mismatch")
        if receipt.get("manifest_sha256") != self.dataset_manifest_sha256:
            raise ValueError("admission receipt manifest digest mismatch")
        if receipt.get("data_sha256") != self.dataset_data_sha256:
            raise ValueError("admission receipt data digest mismatch")
        if verification.get("dataset_id") != self.dataset_version:
            raise ValueError("verification dataset identity mismatch")
        if verification.get("data_sha256") != self.dataset_data_sha256:
            raise ValueError("verification data digest mismatch")
        if verification.get("signature_key_id") != self.signature_key_id:
            raise ValueError("verification signing key mismatch")
        if lineage_raw.get("data_sha256") != self.dataset_data_sha256:
            raise ValueError("dataset lineage data digest mismatch")
        if self.dataset_as_of_ns != self.created_at_utc_ns:
            raise ValueError("dataset as-of time differs from creation time")
        lineage = self.feature_lineage
        validate_feature_lineage(
            lineage, created_at_utc_ns=self.created_at_utc_ns
        )
        if (
            _check_registered_feature(lineage, self.feature_lineage_sha256)
            != self.feature_digest
        ):
            raise ValueError("snapshot feature digest differs from registry")
        if receipt.get("verification_status") != "verified_internal_integrity":
            raise ValueError("snapshot admission receipt is not verified")
        if receipt.get("cryptographic_signature_verified") is not True:
            raise ValueError("snapshot admission signature is not verified")
        if receipt.get("identity_schema_version") != "dataset-identity-v2":
            raise ValueError("snapshot admission is not identity-bound")

    @property
    def dataset_lineage(self) -> dict[str, Any]:
        """Return a fresh copy of the immutable manifest lineage block."""
        return _decode_json_object(
            self._dataset_lineage_json.encode("utf-8"),
            "dataset lineage",
        )

    @property
    def feature_lineage(self) -> FeatureLineage:
        """Return the registered feature lineage bound to this snapshot."""
        restored = feature_lineage_from_dict(
            json.loads(self._feature_lineage_json)
        )
        if restored is None:
            raise ValueError("snapshot feature lineage is missing")
        return restored

    @property
    def admission_receipt(self) -> dict[str, Any]:
        """Return a fresh copy of the strict admission receipt."""
        return _decode_json_object(
            self._admission_json.encode("utf-8"), "admission receipt"
        )

    @property
    def verification(self) -> dict[str, Any]:
        """Return a fresh copy of published-dataset verification evidence."""
        return _decode_json_object(
            self._verification_json.encode("utf-8"), "verification evidence"
        )

    @property
    def trusted_public_keys(self) -> dict[str, str]:
        """Return the publisher trust registry pinned at admission."""
        return {
            str(key): str(value)
            for key, value in json.loads(self._trusted_keys_json).items()
        }

    @property
    def provider_evidence(self) -> dict[str, Any]:
        """Return the exact provider evidence register used at admission."""
        return _decode_json_object(
            self._provider_evidence_json.encode("utf-8"),
            "provider evidence",
        )

    @property
    def registry_revision(self) -> RegistryRevision:
        """Return the exact identity registry revision used at admission."""
        document = _decode_json_object(
            self._registry_revision_json.encode("utf-8"),
            "registry revision",
        )
        records = document.get("records")
        if not isinstance(records, list):
            raise ValueError("registry revision records are invalid")
        return RegistryRevision(
            records=tuple(RegistryRecord(**row) for row in records),
            identity_contract_digest=document["identity_contract_digest"],
            registry_revision_digest=document["registry_revision_digest"],
            resolver_algorithm_version=document["resolver_algorithm_version"],
            registry_version=document["registry_version"],
        )

    @property
    def rows(self) -> list[dict[str, Any]]:
        """Return a fresh decoded copy of the canonical dataset rows."""
        return _decode_rows(self._rows_bytes)

    @property
    def release_id(self) -> str:
        """Return the admitted release identity."""
        return _text(self.admission_receipt["release_id"], "release_id")

    @property
    def universe_id(self) -> str:
        """Return the admitted point-in-time universe identity."""
        return _text(self.admission_receipt["universe_id"], "universe_id")

    @property
    def knowledge_time_utc_ns(self) -> int:
        """Return the dataset admission knowledge boundary."""
        return self.dataset_as_of_ns

    @property
    def canonical_instrument_ids(self) -> tuple[str, ...]:
        """Return every canonical instrument present in the admitted rows."""
        return tuple(
            sorted(
                {
                    _text(row.get("instrument_id"), "row instrument_id")
                    for row in self.rows
                }
            )
        )

    @property
    def universe_membership_ids(self) -> tuple[str, ...]:
        """Return the membership artifacts visible in the admitted rows."""
        return tuple(
            sorted(
                {
                    value
                    for row in self.rows
                    if isinstance(
                        (value := row.get("universe_membership_id")), str
                    )
                    and value
                }
            )
        )

    @property
    def observation_bounds_utc_ns(self) -> tuple[int, int]:
        """Return the earliest and latest admitted observation timestamps."""
        observations = []
        for row in self.rows:
            event = row.get("event")
            if not isinstance(event, Mapping):
                raise ValueError("dataset row lacks a canonical event")
            observations.append(_observation_ns(event))
        if not observations:
            raise ValueError("admitted dataset has no observation timestamps")
        return min(observations), max(observations)

    @property
    def calendar_revision(self) -> dict[str, Any]:
        """Return calendar revision and source evidence from the manifest."""
        lineage = self.dataset_lineage
        return {
            "calendar_digest": lineage.get("calendar_digest"),
            "calendar_source_sha256": lineage.get("calendar_source_sha256"),
        }

    @property
    def corporate_action_revision(self) -> dict[str, Any]:
        """Return corporate-action revision lineage bound by the manifest."""
        lineage = self.dataset_lineage
        return {
            "corporate_action_snapshot_digest": lineage.get(
                "corporate_action_snapshot_digest"
            ),
            "corporate_action_source_hashes": list(
                lineage.get("corporate_action_source_hashes", [])
            ),
        }

    @property
    def feature_artifact(self) -> dict[str, Any]:
        """Return the registered feature identity and complete lineage."""
        return {
            "feature_version": self.feature_version,
            "feature_digest": self.feature_digest,
            "feature_lineage": self.feature_lineage.as_dict(),
            "feature_lineage_sha256": self.feature_lineage_sha256,
        }

    def digest(self) -> str:
        """Return the content-addressed snapshot digest."""
        if content_hash(_snapshot_body(self)) != self._snapshot_digest:
            raise ValueError("admitted dataset snapshot digest mismatch")
        return self._snapshot_digest

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical summary mapping with its digest."""
        return {**snapshot_body(self), "snapshot_sha256": self.digest()}

    def verify(self) -> None:
        """Re-verify the published directory, signature and bound evidence."""
        if content_hash(_snapshot_body(self)) != self._snapshot_digest:
            raise ValueError("admitted dataset snapshot digest mismatch")
        self._validate_stored_parts()
        root = Path(self.dataset_dir)
        if root.is_symlink() or not root.is_dir():
            raise ValueError(
                "published dataset directory is missing or redirected"
            )
        try:
            admission = admit_published_dataset(
                root,
                self.admission_path,
                provider_evidence_ledger=ledger_from_dict(
                    self.provider_evidence
                ),
                require_provider_evidence=True,
                registry_revision=self.registry_revision,
                trusted_public_keys=self.trusted_public_keys,
                raw_capture_root=self.raw_capture_root,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"dataset re-admission failed: {exc}") from exc
        if admission != self.admission_receipt:
            raise ValueError("dataset re-admission receipt changed")
        try:
            verification = verify_published_dataset(
                root,
                trusted_public_keys=self.trusted_public_keys,
            )
            binding = bind_published_dataset(root)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        if verification.get("cryptographic_signature_verified") is not True:
            raise ValueError("dataset cryptographic signature is not verified")
        if verification.get("signature_schema_version") != 2:
            raise ValueError("dataset signature envelope is not identity-bound")
        if verification.get("signature_key_id") != self.signature_key_id:
            raise ValueError("dataset signature key differs from admission")
        if (
            _decode_json_object(
                self._verification_json.encode("utf-8"),
                "verification evidence",
            )
            != verification
        ):
            raise ValueError("dataset verification evidence changed")
        if binding.get("dataset_id") != self.dataset_id:
            raise ValueError("published dataset identifier mismatch")
        if binding.get("dataset_version") != self.dataset_version:
            raise ValueError("published dataset version mismatch")
        if (
            binding.get("dataset_manifest_sha256")
            != self.dataset_manifest_sha256
        ):
            raise ValueError("published dataset manifest digest mismatch")
        lineage = binding.get("dataset_lineage")
        if not isinstance(lineage, dict):
            raise ValueError("published dataset lineage is missing")
        if lineage != json.loads(self._dataset_lineage_json):
            raise ValueError("published dataset lineage mismatch")
        data_path = root / "events.jsonl"
        if data_path.is_symlink() or not data_path.is_file():
            raise ValueError("published dataset rows are missing or redirected")
        rows_bytes = data_path.read_bytes()
        if hashlib.sha256(rows_bytes).hexdigest() != self.rows_sha256:
            raise ValueError("published dataset rows digest mismatch")
        if rows_bytes != self._rows_bytes:
            raise ValueError("published dataset rows changed after admission")
        manifest_path = root / "manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError(
                "published dataset manifest is missing or redirected"
            )
        publication = _decode_json_object(
            manifest_path.read_bytes(), "published dataset manifest"
        )
        dataset = publication.get("dataset")
        if not isinstance(dataset, dict):
            raise ValueError("published dataset manifest body is missing")
        if dataset.get("created_at_utc_ns") != self.created_at_utc_ns:
            raise ValueError("published dataset creation time mismatch")
        if dataset.get("feature_lineage") != json.loads(
            self._feature_lineage_json
        ):
            raise ValueError("published dataset feature lineage mismatch")
        if dataset.get("feature_lineage_sha256") != self.feature_lineage_sha256:
            raise ValueError(
                "published dataset feature lineage digest mismatch"
            )
        self._validate_rows_and_feature(rows_bytes)

    def _validate_rows_and_feature(self, rows_bytes: bytes) -> None:
        rows = _decode_rows(rows_bytes)
        lineage = self.feature_lineage
        validate_feature_lineage(
            lineage, created_at_utc_ns=self.created_at_utc_ns
        )
        digest = _check_registered_feature(lineage, self.feature_lineage_sha256)
        if digest != self.feature_digest:
            raise ValueError("snapshot feature digest differs from registry")
        assert_feature_lineage(
            lineage.as_dict(),
            self.feature_lineage_sha256,
            created_at_utc_ns=self.created_at_utc_ns,
        )
        if len(rows) != len(_decode_rows(self._rows_bytes)):
            raise ValueError("published dataset row count mismatch")
        for row in rows:
            if row.get("feature_lineage") != lineage.as_dict():
                raise ValueError(
                    "dataset row feature lineage mismatches manifest"
                )
            if row.get("feature_lineage_sha256") != self.feature_lineage_sha256:
                raise ValueError("dataset row feature lineage digest mismatch")
            event = row.get("event")
            if not isinstance(event, Mapping):
                raise ValueError("dataset row lacks a canonical event")
            assert_feature_lineage(
                row.get("feature_lineage"),
                row.get("feature_lineage_sha256"),
                event_utc_ns=_observation_ns(event),
            )

    @classmethod
    def admit(
        cls,
        dataset_dir: str | Path,
        admission_path: str | Path,
        *,
        provider_evidence_ledger: object | None = None,
        require_provider_evidence: bool = True,
        registry_revision: object | None = None,
        trusted_public_keys: Mapping[str, str] | None = None,
        raw_capture_root: str | Path | None = None,
    ) -> AdmittedDatasetSnapshot:
        """Admit one strictly signed, identity-bound published dataset."""
        if require_provider_evidence is not True:
            raise ValueError(
                "admitted dataset snapshots require provider evidence"
            )
        if provider_evidence_ledger is None:
            raise ValueError("provider_evidence_ledger is required")
        if registry_revision is None:
            raise ValueError("registry_revision is required")
        if raw_capture_root is None:
            raise ValueError("raw_capture_root is required")
        if (
            not isinstance(trusted_public_keys, Mapping)
            or not trusted_public_keys
        ):
            raise ValueError("trusted_public_keys must be a non-empty mapping")
        keys = {
            _text(key, "trusted key id"): _text(value, "trusted public key")
            for key, value in trusted_public_keys.items()
        }
        try:
            receipt = admit_published_dataset(
                dataset_dir,
                admission_path,
                provider_evidence_ledger=provider_evidence_ledger,
                require_provider_evidence=True,
                registry_revision=registry_revision,
                trusted_public_keys=keys,
                raw_capture_root=raw_capture_root,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"dataset admission failed: {exc}") from exc
        if (
            not isinstance(receipt, dict)
            or set(receipt) != _REQUIRED_RECEIPT_FIELDS
        ):
            raise ValueError("admission receipt has missing or unknown fields")
        if receipt["verification_status"] != "verified_internal_integrity":
            raise ValueError("admission did not verify internal integrity")
        if receipt["cryptographic_signature_verified"] is not True:
            raise ValueError("admission did not verify the dataset signature")
        if receipt["identity_schema_version"] != "dataset-identity-v2":
            raise ValueError("admission requires an identity-bound signature")
        root = Path(dataset_dir)
        if root.is_symlink() or not root.is_dir():
            raise ValueError(
                "published dataset directory is missing or redirected"
            )
        try:
            verification = verify_published_dataset(
                root, trusted_public_keys=keys
            )
            binding = bind_published_dataset(root)
        except (KeyError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError(
                f"published dataset verification failed: {exc}"
            ) from exc
        if verification.get("cryptographic_signature_verified") is not True:
            raise ValueError("published dataset signature is not verified")
        if verification.get("signature_schema_version") != 2:
            raise ValueError("published signature is not identity-bound")
        if verification.get("signature_key_id") != receipt["signature_key_id"]:
            raise ValueError("published signature key differs from admission")
        if binding.get("dataset_id") != receipt["dataset_id"]:
            raise ValueError(
                "published dataset identifier differs from admission"
            )
        if binding.get("dataset_version") != receipt["dataset_version"]:
            raise ValueError("published dataset version differs from admission")
        if binding.get("dataset_manifest_sha256") != receipt["manifest_sha256"]:
            raise ValueError(
                "published dataset manifest differs from admission"
            )
        lineage = binding.get("dataset_lineage")
        if not isinstance(lineage, dict):
            raise ValueError("published dataset lineage is missing")
        if lineage.get("data_sha256") != receipt["data_sha256"]:
            raise ValueError(
                "published dataset data digest differs from admission"
            )
        manifest_bytes = (root / "manifest.json").read_bytes()
        publication = _decode_json_object(
            manifest_bytes, "published dataset manifest"
        )
        dataset = publication.get("dataset")
        if not isinstance(dataset, dict):
            raise ValueError("published dataset manifest body is missing")
        created_at = _positive_int(
            dataset.get("created_at_utc_ns"), "dataset created_at_utc_ns"
        )
        if dataset.get("dataset_origin") != "MARKET":
            raise ValueError("admitted dataset snapshot requires MARKET origin")
        if dataset.get("feature_lineage") is None:
            raise ValueError(
                "admitted dataset requires registered feature lineage"
            )
        feature = feature_lineage_from_dict(dataset.get("feature_lineage"))
        if feature is None:
            raise ValueError("admitted dataset feature lineage is missing")
        feature_sha = _text(
            dataset.get("feature_lineage_sha256"),
            "dataset feature_lineage_sha256",
        )
        assert_feature_lineage(
            dataset.get("feature_lineage"),
            feature_sha,
            created_at_utc_ns=created_at,
        )
        feature_digest = _check_registered_feature(feature, feature_sha)
        rows_path = root / "events.jsonl"
        if rows_path.is_symlink() or not rows_path.is_file():
            raise ValueError("published dataset rows are missing or redirected")
        rows_bytes = rows_path.read_bytes()
        rows = _decode_rows(rows_bytes)
        if len(rows) != _positive_int(dataset.get("row_count"), "row_count"):
            raise ValueError("dataset row_count differs from events.jsonl")
        for row in rows:
            if row.get("feature_lineage") != feature.as_dict():
                raise ValueError(
                    "dataset rows do not share the registered feature lineage"
                )
            if row.get("feature_lineage_sha256") != feature_sha:
                raise ValueError(
                    "dataset rows do not share the feature lineage digest"
                )
            event = row.get("event")
            if not isinstance(event, Mapping):
                raise ValueError("dataset row lacks a canonical event")
            assert_feature_lineage(
                row.get("feature_lineage"),
                row.get("feature_lineage_sha256"),
                event_utc_ns=_observation_ns(event),
            )
        rows_sha = hashlib.sha256(rows_bytes).hexdigest()
        dataset_lineage_json = json.dumps(
            lineage, sort_keys=True, separators=(",", ":")
        )
        feature_lineage_json = json.dumps(
            feature.as_dict(), sort_keys=True, separators=(",", ":")
        )
        admission_json = json.dumps(
            receipt, sort_keys=True, separators=(",", ":")
        )
        verification_json = json.dumps(
            verification, sort_keys=True, separators=(",", ":")
        )
        trusted_keys_json = json.dumps(
            keys, sort_keys=True, separators=(",", ":")
        )
        provider_evidence_json = json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    entry.to_dict()
                    for entry in provider_evidence_ledger.entries
                ],
                "register_digest": provider_evidence_ledger.digest,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        registry_revision_json = json.dumps(
            registry_revision.as_dict(), sort_keys=True, separators=(",", ":")
        )
        admission_location = str(Path(admission_path).resolve())
        capture_location = str(Path(raw_capture_root).resolve())
        digest = content_hash(
            _snapshot_body_values(
                dataset_dir=str(root.resolve()),
                dataset_id=_text(receipt["dataset_id"], "dataset_id"),
                dataset_version=_text(
                    receipt["dataset_version"], "dataset_version"
                ),
                dataset_manifest_sha256=_text(
                    receipt["manifest_sha256"], "manifest_sha256"
                ),
                dataset_data_sha256=_text(
                    receipt["data_sha256"], "data_sha256"
                ),
                dataset_as_of_ns=_positive_int(receipt["as_of_ns"], "as_of_ns"),
                created_at_utc_ns=created_at,
                feature_version=feature.feature_version,
                feature_digest=feature_digest,
                feature_lineage_sha256=feature_sha,
                signature_key_id=_text(
                    receipt["signature_key_id"], "signature_key_id"
                ),
                rows_sha256=rows_sha,
                dataset_lineage_json=dataset_lineage_json,
                feature_lineage_json=feature_lineage_json,
                admission_json=admission_json,
                verification_json=verification_json,
                admission_path=admission_location,
                raw_capture_root=capture_location,
                provider_evidence_json=provider_evidence_json,
                registry_revision_json=registry_revision_json,
            )
        )
        return cls(
            dataset_dir=str(root.resolve()),
            dataset_id=_text(receipt["dataset_id"], "dataset_id"),
            dataset_version=_text(
                receipt["dataset_version"], "dataset_version"
            ),
            dataset_manifest_sha256=_text(
                receipt["manifest_sha256"], "manifest_sha256"
            ),
            dataset_data_sha256=_text(receipt["data_sha256"], "data_sha256"),
            dataset_as_of_ns=_positive_int(receipt["as_of_ns"], "as_of_ns"),
            created_at_utc_ns=created_at,
            feature_version=feature.feature_version,
            feature_digest=feature_digest,
            feature_lineage_sha256=feature_sha,
            signature_key_id=_text(
                receipt["signature_key_id"], "signature_key_id"
            ),
            rows_sha256=rows_sha,
            admission_path=admission_location,
            raw_capture_root=capture_location,
            _dataset_lineage_json=dataset_lineage_json,
            _feature_lineage_json=feature_lineage_json,
            _admission_json=admission_json,
            _verification_json=verification_json,
            _trusted_keys_json=trusted_keys_json,
            _provider_evidence_json=provider_evidence_json,
            _registry_revision_json=registry_revision_json,
            _rows_bytes=rows_bytes,
            _snapshot_digest=digest,
        )


def _snapshot_body_values(
    *,
    dataset_dir: str,
    dataset_id: str,
    dataset_version: str,
    dataset_manifest_sha256: str,
    dataset_data_sha256: str,
    dataset_as_of_ns: int,
    created_at_utc_ns: int,
    feature_version: str,
    feature_digest: str,
    feature_lineage_sha256: str,
    signature_key_id: str,
    rows_sha256: str,
    dataset_lineage_json: str,
    feature_lineage_json: str,
    admission_json: str,
    verification_json: str,
    admission_path: str,
    raw_capture_root: str,
    provider_evidence_json: str,
    registry_revision_json: str,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dataset_dir": dataset_dir,
        "dataset_id": dataset_id,
        "dataset_version": dataset_version,
        "dataset_manifest_sha256": dataset_manifest_sha256,
        "dataset_data_sha256": dataset_data_sha256,
        "dataset_as_of_ns": dataset_as_of_ns,
        "created_at_utc_ns": created_at_utc_ns,
        "dataset_lineage": json.loads(dataset_lineage_json),
        "feature_lineage": json.loads(feature_lineage_json),
        "feature_lineage_sha256": feature_lineage_sha256,
        "feature_version": feature_version,
        "feature_digest": feature_digest,
        "admission_receipt": json.loads(admission_json),
        "verification": json.loads(verification_json),
        "signature_key_id": signature_key_id,
        "rows_sha256": rows_sha256,
        "admission_path": admission_path,
        "raw_capture_root": raw_capture_root,
        "provider_evidence": json.loads(provider_evidence_json),
        "registry_revision": json.loads(registry_revision_json),
    }


def _snapshot_body(snapshot: AdmittedDatasetSnapshot) -> dict[str, Any]:
    return _snapshot_body_values(
        dataset_dir=snapshot.dataset_dir,
        dataset_id=snapshot.dataset_id,
        dataset_version=snapshot.dataset_version,
        dataset_manifest_sha256=snapshot.dataset_manifest_sha256,
        dataset_data_sha256=snapshot.dataset_data_sha256,
        dataset_as_of_ns=snapshot.dataset_as_of_ns,
        created_at_utc_ns=snapshot.created_at_utc_ns,
        feature_version=snapshot.feature_version,
        feature_digest=snapshot.feature_digest,
        feature_lineage_sha256=snapshot.feature_lineage_sha256,
        signature_key_id=snapshot.signature_key_id,
        rows_sha256=snapshot.rows_sha256,
        dataset_lineage_json=snapshot._dataset_lineage_json,
        feature_lineage_json=snapshot._feature_lineage_json,
        admission_json=snapshot._admission_json,
        verification_json=snapshot._verification_json,
        admission_path=snapshot.admission_path,
        raw_capture_root=snapshot.raw_capture_root,
        provider_evidence_json=snapshot._provider_evidence_json,
        registry_revision_json=snapshot._registry_revision_json,
    )


def snapshot_body(snapshot: AdmittedDatasetSnapshot) -> dict[str, Any]:
    """Return the canonical snapshot body without its digest."""
    return _snapshot_body(snapshot)


def _panel_body(
    snapshot: AdmittedDatasetSnapshot,
    instruments: tuple[str, ...],
    timestamps: tuple[int, ...],
    values: tuple[tuple[float, ...], ...],
) -> dict[str, Any]:
    lineage = snapshot.feature_lineage
    return {
        "schema_version": 1,
        "source_snapshot_sha256": snapshot.digest(),
        "instruments": list(instruments),
        "timestamps_ns": list(timestamps),
        "values": [[float(value) for value in row] for row in values],
        "feature_lineage_sha256": lineage.digest(),
        "feature_digest": feature_digest_for(
            lineage.feature_version, lineage.declared_config
        ),
    }


@dataclass(frozen=True, slots=True)
class VerifiedFeaturePanel:
    """Rectangular price panel bound to an admitted snapshot."""

    source_snapshot: AdmittedDatasetSnapshot = field(repr=False)
    instruments: tuple[str, ...]
    timestamps_ns: tuple[int, ...]
    values: tuple[tuple[float, ...], ...]
    _digest: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.source_snapshot, AdmittedDatasetSnapshot):
            raise ValueError("panel source must be an AdmittedDatasetSnapshot")
        if not isinstance(self.instruments, tuple) or any(
            not isinstance(name, str) or not name.strip()
            for name in self.instruments
        ):
            raise ValueError("panel instruments must be non-empty strings")
        if (
            len(self.instruments) < 2
            or tuple(sorted(set(self.instruments))) != self.instruments
        ):
            raise ValueError("panel instruments must be unique and sorted")
        if (
            not isinstance(self.timestamps_ns, tuple)
            or len(self.timestamps_ns) < 2
        ):
            raise ValueError("panel timestamps must be an immutable sequence")
        for stamp in self.timestamps_ns:
            _positive_int(stamp, "panel timestamp")
        if any(
            later <= earlier
            for earlier, later in zip(
                self.timestamps_ns, self.timestamps_ns[1:], strict=False
            )
        ):
            raise ValueError("panel timestamps must be strictly increasing")
        if not isinstance(self.values, tuple) or len(self.values) != len(
            self.instruments
        ):
            raise ValueError("panel values must align with every instrument")
        normalized: list[tuple[float, ...]] = []
        for row in self.values:
            if not isinstance(row, tuple) or len(row) != len(
                self.timestamps_ns
            ):
                raise ValueError("panel values must align with every timestamp")
            converted: list[float] = []
            for value in row:
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                    or float(value) <= 0.0
                ):
                    raise ValueError("panel values must be positive and finite")
                converted.append(float(value))
            normalized.append(tuple(converted))
        object.__setattr__(self, "values", tuple(normalized))
        if not _is_sha256(self._digest):
            raise ValueError("panel digest must be SHA-256")
        if content_hash(self._body()) != self._digest:
            raise ValueError("verified feature panel digest mismatch")

    def _body(self) -> dict[str, Any]:
        return _panel_body(
            self.source_snapshot,
            self.instruments,
            self.timestamps_ns,
            self.values,
        )

    @property
    def feature_lineage(self) -> FeatureLineage:
        """Return the panel's registered feature lineage."""
        return self.source_snapshot.feature_lineage

    @property
    def feature_digest(self) -> str:
        """Return the registered feature specification digest."""
        lineage = self.feature_lineage
        return feature_digest_for(
            lineage.feature_version, lineage.declared_config
        )

    @property
    def as_of_utc_ns(self) -> int:
        """Return the latest panel observation timestamp."""
        return self.timestamps_ns[-1]

    def digest(self) -> str:
        """Return the content-addressed panel digest."""
        if content_hash(self._body()) != self._digest:
            raise ValueError("verified feature panel digest mismatch")
        return self._digest

    def snapshot_digest(self) -> str:
        """Return the source admitted-snapshot digest."""
        return self.source_snapshot.digest()

    def binding_fields(self) -> dict[str, Any]:
        """Return canonical dataset and feature receipt fields."""
        snapshot = self.source_snapshot
        lineage = self.feature_lineage
        return {
            "dataset_id": snapshot.dataset_id,
            "dataset_version": snapshot.dataset_version,
            "dataset_manifest_sha256": snapshot.dataset_manifest_sha256,
            "dataset_lineage": snapshot.dataset_lineage,
            "dataset_lineage_sha256": content_hash(snapshot.dataset_lineage),
            "feature_version": lineage.feature_version,
            "feature_digest": self.feature_digest,
            "feature_lineage": lineage.as_dict(),
            "feature_lineage_sha256": lineage.digest(),
            "dataset_snapshot_sha256": snapshot.digest(),
            "verified_panel_sha256": self.digest(),
            "dataset_as_of_ns": snapshot.dataset_as_of_ns,
        }

    def as_mapping(self) -> dict[str, list[float]]:
        """Return a fresh instrument-to-values mapping for score calculation."""
        return {
            instrument: list(row)
            for instrument, row in zip(
                self.instruments, self.values, strict=True
            )
        }

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical panel mapping with its digest."""
        return {**self._body(), "panel_sha256": self.digest()}

    def verify(self) -> None:
        """Re-verify the panel, admitted snapshot and derived rows."""
        if not isinstance(self.source_snapshot, AdmittedDatasetSnapshot):
            raise ValueError("panel source must be an AdmittedDatasetSnapshot")
        if content_hash(self._body()) != self._digest:
            raise ValueError("verified feature panel digest mismatch")
        self.source_snapshot.verify()
        lineage = self.feature_lineage
        _check_registered_feature(
            lineage, self.source_snapshot.feature_lineage_sha256
        )
        rows = _decode_rows(self.source_snapshot._rows_bytes)
        instruments, timestamps, values = _derive_panel_rows(
            rows, minimum_timestamp_ns=lineage.as_of_utc_ns
        )
        if (
            instruments != self.instruments
            or timestamps != self.timestamps_ns
            or values != self.values
        ):
            raise ValueError(
                "verified feature panel does not match admitted dataset rows"
            )

    @classmethod
    def from_snapshot(
        cls, snapshot: AdmittedDatasetSnapshot
    ) -> VerifiedFeaturePanel:
        """Derive a verified panel only from immutable admitted rows."""
        if not isinstance(snapshot, AdmittedDatasetSnapshot):
            raise ValueError("snapshot must be an AdmittedDatasetSnapshot")
        snapshot.verify()
        lineage = snapshot.feature_lineage
        rows = _decode_rows(snapshot._rows_bytes)
        instruments, timestamps, values = _derive_panel_rows(
            rows, minimum_timestamp_ns=lineage.as_of_utc_ns
        )
        digest = content_hash(
            _panel_body(snapshot, instruments, timestamps, values)
        )
        return cls(
            source_snapshot=snapshot,
            instruments=instruments,
            timestamps_ns=timestamps,
            values=values,
            _digest=digest,
        )
