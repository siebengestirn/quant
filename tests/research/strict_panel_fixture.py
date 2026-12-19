"""Strict signed multi-instrument dataset boundary mechanics for tests.

The observations exercise admission and binding logic only. They are not
external market evidence, qualified performance data or a strategy result.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from test_instrument_identity import (
    add_instrument_records,
    registry_fixture,
    replace_revision,
)
from test_market_pipeline import (
    SCOPE,
    SESSION,
    _calendar,
    _dimensions,
    _entry,
    _record,
    _signer,
    _write,
)

from nirnay.data.corporate_actions import load_ledger
from nirnay.data.dataset_identity import DatasetIdentityEvidence
from nirnay.data.provider_evidence import ProviderEvidenceLedger
from nirnay.identity.identity import canonical_json, resolve_provider_instrument
from nirnay.research.dataset_admission import admit_published_dataset
from nirnay.research.experiments.reproducibility import bind_published_dataset
from nirnay.research.features.lineage import FeatureLineage
from nirnay.research.features.registry import feature_digest_for
from nirnay.research.market import MarketEvent, canonical_bytes
from nirnay.research.point_in_time import (
    PITDatasetBuilder,
    PITListing,
    PITReferenceData,
    PITUniverseMembership,
    write_dataset,
)

BASE_NS = 1_794_372_000_000_000_000
STEP_NS = 60_000_000_000
INSTRUMENTS = (
    ("PANEL_A", "INE002A01018", "L_PANEL_A"),
    ("PANEL_B", "INE002A01019", "L_PANEL_B"),
    ("PANEL_C", "INE002A01020", "L_PANEL_C"),
)
OBSERVATIONS = (
    (Decimal("100"), Decimal("100"), Decimal("100")),
    (Decimal("102"), Decimal("101"), Decimal("100")),
    (Decimal("104"), Decimal("102"), Decimal("101")),
    (Decimal("106"), Decimal("103"), Decimal("100")),
    (Decimal("108"), Decimal("104"), Decimal("101")),
    (Decimal("110"), Decimal("105"), Decimal("100")),
)


def build_strict_panel_bundle(
    tmp_path: Path,
    *,
    feature_version: str = "technical.v1",
    lookback: int = 2,
    unregistered_feature: bool = False,
) -> SimpleNamespace:
    """Publish and admit a signed rectangular trade-observation dataset."""
    inputs = tmp_path / "inputs"
    captures = tmp_path / "captures"
    captures.mkdir(parents=True)
    payloads: dict[str, bytes] = {}

    def capture(payload: bytes) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        payloads[digest] = payload
        return digest

    event_digest = capture(b'{"synthetic":"panel-trade-events"}')
    frame_digest = capture(b'{"synthetic":"panel-source-frames"}')
    listing_digest = capture(b'{"synthetic":"panel-listings"}')
    membership_digest = capture(b'{"synthetic":"panel-memberships"}')
    _, original_revision = registry_fixture()
    records: list[dict] = []
    canonical_ids: dict[str, str] = {}
    for provider_key, isin, listing_id in INSTRUMENTS:
        canonical_ids[provider_key] = add_instrument_records(
            records,
            "CASH_EQUITY",
            "NSE",
            "NSE_EQ",
            {"isin": isin, "trading_series": "EQ"},
            listing_id,
            provider_key,
        )
    for document in records:
        document["source_digest"] = listing_digest
    records.sort(
        key=lambda row: (row["record_kind"], row["family_id"], row["record_id"])
    )
    revision = replace_revision(original_revision, records)
    registry_bytes = canonical_bytes({"revision": revision.as_dict()})
    registry_path = inputs / "registry.json"
    registry_digest = _write(registry_path, registry_bytes)
    payloads[registry_digest] = registry_bytes

    calendar, calendar_bytes = _calendar(SESSION, "2026-11-01T00:00:00Z")
    calendar_path = inputs / "calendar.json"
    calendar_digest = _write(calendar_path, calendar_bytes)
    payloads[calendar_digest] = calendar_bytes
    action_path = inputs / "actions.json"
    action_bytes = canonical_bytes({"events": []})
    action_digest = _write(action_path, action_bytes)
    payloads[action_digest] = action_bytes

    timestamps = tuple(
        BASE_NS + index * STEP_NS for index in range(len(OBSERVATIONS))
    )
    created_at = timestamps[-1] + 1_000
    events: list[MarketEvent] = []
    proofs = []
    listings = []
    memberships = []
    universe_records = []
    local_sequence = 0
    for time_index, observation in enumerate(OBSERVATIONS):
        for instrument_index, instrument in enumerate(INSTRUMENTS):
            provider_key, _isin, listing_id = instrument
            local_sequence += 1
            received = timestamps[time_index] + instrument_index + 1
            proof = resolve_provider_instrument(
                revision, "upstox", provider_key, SESSION, received
            )
            proofs.append(proof)
            events.append(
                MarketEvent(
                    schema_version=1,
                    event_id=f"strict-panel-event-{local_sequence}",
                    provider="upstox",
                    provider_instrument_id=provider_key,
                    instrument_id=canonical_ids[provider_key],
                    venue="NSE",
                    event_kind="trade",
                    received_utc_ns=received,
                    received_monotonic_ns=local_sequence,
                    local_sequence=local_sequence,
                    source_timestamp_ns=timestamps[time_index],
                    source_timestamp_semantics="synthetic_provider_time",
                    last_trade_time_ns=timestamps[time_index],
                    last_trade_time_semantics="synthetic_trade_time",
                    last_price=observation[instrument_index],
                    last_quantity=10,
                    cumulative_volume=10 * local_sequence,
                    aggressor_side="buy",
                    bids=(),
                    asks=(),
                    raw_sha256=event_digest,
                    quality_flags=(),
                    source_frame_sha256=frame_digest,
                )
            )
    for provider_key, _isin, listing_id in INSTRUMENTS:
        canonical_id = canonical_ids[provider_key]
        listings.append(
            PITListing(
                listing_id,
                "upstox",
                provider_key,
                canonical_id,
                "NSE",
                date(2026, 1, 1),
                None,
                BASE_NS - 1,
                "synthetic-listing-source",
                listing_digest,
            )
        )
        memberships.append(
            PITUniverseMembership(
                f"M_{provider_key}",
                "strict-universe",
                canonical_id,
                date(2026, 1, 1),
                None,
                BASE_NS - 1,
                "synthetic-universe-source",
                membership_digest,
            )
        )
        universe_records.append(
            {
                "membership_id": f"M_{provider_key}",
                "universe_id": "strict-universe",
                "instrument_id": canonical_id,
                "valid_from": "2026-01-01",
                "valid_to": None,
                "recorded_at_ns": BASE_NS - 1,
                "source_id": "strict-universe-source",
                "source_sha256": membership_digest,
                "supersedes_membership_id": None,
                "status": "active",
            }
        )
    universe_bytes = canonical_bytes(
        {"universe_version": "strict-universe-v1", "records": universe_records}
    )
    universe_digest = capture(universe_bytes)
    definition_digest = (
        "f" * 64
        if unregistered_feature
        else feature_digest_for(feature_version, {"window": lookback})
    )
    lineage = FeatureLineage(
        feature_version=feature_version,
        definition_sha256=definition_digest,
        as_of_utc_ns=timestamps[0],
        knowledge_utc_ns=timestamps[0] - 1,
        declared_config={"window": lookback},
    )
    reference = PITReferenceData(listings, universe_memberships=memberships)
    rows, manifest = PITDatasetBuilder(reference).build(
        events,
        dataset_id="strict-signal-panel",
        created_at_utc_ns=created_at,
        universe_id="strict-universe",
        feature_lineage=lineage,
        dataset_origin="MARKET",
    )
    dataset_dir = tmp_path / "release"
    signer, trusted = _signer()
    write_dataset(
        rows,
        manifest,
        dataset_dir,
        signer=signer,
        signing_key_id="strict-test-publisher",
        identity_evidence=DatasetIdentityEvidence(
            revision=revision,
            proofs=tuple(proofs),
            registry_source_path=registry_path,
            calendar_source_path=calendar_path,
            corporate_action_source_path=action_path,
        ),
    )
    providers = {event_digest: "upstox", frame_digest: "upstox"}
    roles = {
        event_digest: "MARKET_OBSERVATION",
        frame_digest: "MARKET_OBSERVATION",
        listing_digest: "REGISTRY",
        registry_digest: "REGISTRY",
        calendar_digest: "CALENDAR",
        action_digest: "CORPORATE_ACTION",
        universe_digest: "UNIVERSE",
        membership_digest: "UNIVERSE",
    }

    def evidence_entry(digest: str, reference_name: str, role: str):
        report = canonical_json(
            {
                "schema_version": "synthetic-reconciliation-v1",
                "status": "PASS",
                "source_sha256": digest,
                "dataset_scope": dict(SCOPE),
                "knowledge_time_ns": created_at,
            }
        )
        report_digest = capture(report)
        return _entry(
            digest,
            len(payloads[digest]),
            reference_name,
            providers.get(digest, "NSE"),
            role,
            report_digest=report_digest,
        )

    entries = [
        evidence_entry(digest, f"strict-panel-source-{index}", roles[digest])
        for index, digest in enumerate(list(payloads), 1)
    ]
    binding = bind_published_dataset(dataset_dir)
    record = _record()
    record["admission_profile"] = "strict-v2"
    record["dataset"].update(
        {
            "dataset_id": binding["dataset_id"],
            "dataset_version": binding["dataset_version"],
            "source_scope": dict(SCOPE),
            "universe_id": "strict-universe",
            "as_of_ns": created_at,
            "manifest_sha256": binding["dataset_manifest_sha256"],
            "data_sha256": binding["dataset_lineage"]["data_sha256"],
        }
    )
    record["rights"]["review_date"] = SESSION
    record["rights"]["valid_until"] = "2026-12-31"
    record["rights"]["scope"] = dict(SCOPE)
    record["coverage"]["valid_until"] = "2026-12-31"
    record["coverage"]["scope"] = dict(SCOPE)
    record["coverage"]["universe_id"] = "strict-universe"
    record["coverage"]["as_of_ns"] = created_at
    record["coverage"]["survivorship_completeness_independently_verified"] = (
        True
    )
    record["coverage"]["dimensions"] = _dimensions()
    for dimension in record["coverage"]["dimensions"]:
        dimension["scope"] = dict(SCOPE)
        dimension["as_of_ns"] = created_at
    record["release"].update(
        {
            "publication_identity": "strict-test-publisher",
            "dataset_id": binding["dataset_id"],
            "dataset_version": binding["dataset_version"],
            "manifest_sha256": binding["dataset_manifest_sha256"],
            "data_sha256": binding["dataset_lineage"]["data_sha256"],
        }
    )
    record["lineage"].update(
        {
            "as_of_ns": created_at,
            "universe_id": "strict-universe",
            "source_scope": dict(SCOPE),
            "universe_version": "strict-universe-v1",
            "universe_source_reference": "strict-universe-source",
            "instrument_identity_source_reference": "strict-registry-source",
            "corporate_action_source_reference": "strict-action-source",
            "universe_source_sha256": universe_digest,
            "instrument_identity_source_sha256": registry_digest,
            "corporate_action_source_sha256": action_digest,
            "calendar_source_reference": calendar.source_reference,
            "calendar_source_sha256": calendar_digest,
            "calendar_revision": calendar.digest,
            "corporate_action_revision": load_ledger(action_path).digest,
            "knowledge_time_ns": created_at,
        }
    )
    rights_bytes = canonical_json(
        {
            key: value
            for key, value in record["rights"].items()
            if key != "record_sha256"
        }
    )
    rights_digest = capture(rights_bytes)
    record["rights"]["record_sha256"] = rights_digest
    coverage_bytes = canonical_json(
        {
            key: value
            for key, value in record["coverage"].items()
            if key != "certificate_sha256"
        }
    )
    coverage_digest = capture(coverage_bytes)
    record["coverage"]["certificate_sha256"] = coverage_digest
    entries.append(evidence_entry(rights_digest, "rights-evidence", "RIGHTS"))
    entries.append(
        evidence_entry(coverage_digest, "coverage-evidence", "COVERAGE")
    )
    for digest, payload in payloads.items():
        _write(captures / f"{digest}.bin", payload)
    evidence_ledger = ProviderEvidenceLedger(entries)
    record["provider_evidence"] = {
        "register_digest": evidence_ledger.digest,
        "entry_ids": [entry.entry_id for entry in entries],
    }
    admission_path = tmp_path / "admission.json"
    admission_path.write_text(
        json.dumps(record, sort_keys=True), encoding="utf-8"
    )
    return SimpleNamespace(
        dataset_dir=dataset_dir,
        admission_path=admission_path,
        revision=revision,
        evidence_ledger=evidence_ledger,
        trusted=trusted,
        captures=captures,
        manifest=manifest,
        rows=rows,
        lineage=lineage,
        canonical_ids=canonical_ids,
        timestamps=timestamps,
        created_at=created_at,
    )


def admit_strict_panel_bundle(bundle: SimpleNamespace) -> dict:
    """Run the complete strict admission boundary for a fixture bundle."""
    return admit_published_dataset(
        bundle.dataset_dir,
        bundle.admission_path,
        provider_evidence_ledger=bundle.evidence_ledger,
        require_provider_evidence=True,
        registry_revision=bundle.revision,
        trusted_public_keys=bundle.trusted,
        raw_capture_root=bundle.captures,
    )
