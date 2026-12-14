"""CLI for deterministic research, point-in-time data and verification tasks."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from nirnay.contracts.canonical_json import strict_json_loads
from nirnay.data.dataset_identity import (
    DatasetIdentityEvidence,
    load_registry_revision,
    proof_key,
)
from nirnay.data.exchange_calendar import load_calendar
from nirnay.errors import ValidationError
from nirnay.identity.identity import resolve_provider_instrument
from nirnay.research.alpha_search import AlphaCosts, Bar
from nirnay.research.coordinated_pit import (
    CoordinatedPITReference,
    CoordinatedPITSnapshot,
)
from nirnay.research.dataset_admission import (
    DatasetAdmissionError,
    admit_published_dataset,
    load_provider_evidence_ledger,
)
from nirnay.research.experiments.registry import ExperimentRegistry
from nirnay.research.experiments.schema import load_experiment
from nirnay.research.experiments.search_adapter import run_registered_search
from nirnay.research.features.registry import feature_specs_as_dicts
from nirnay.research.market import (
    MarketEvent,
    canonical_bytes,
    market_event_from_dict,
)
from nirnay.research.point_in_time import (
    CorporateAction,
    DatasetSigner,
    PITDatasetBuilder,
    PITListing,
    PITReferenceData,
    PITUniverseMembership,
    _utc_date,
    verify_published_dataset,
    write_dataset,
)
from nirnay.research.providers import FyersV3Normalizer, UpstoxV3Normalizer
from nirnay.research.reconcile import reconcile_latest
from nirnay.research.reporting import research_report_bytes
from nirnay.research.reporting.comparison import compare_experiments


def _iter_jsonl(path: Path) -> Any:
    """Yield immutable JSONL rows one at a time, without retaining the file."""
    with path.open(encoding="utf-8") as stream:
        for line_number, raw in enumerate(stream, 1):
            if not raw.strip():
                raise ValueError(
                    f"{path}:{line_number}: blank lines are not valid in an immutable JSONL source"
                )
            try:
                value = strict_json_loads(raw)
            except ValidationError as exc:
                raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{line_number}: each JSONL row must be an object")
            yield value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return list(_iter_jsonl(path))


def _load_reference_data(path: Path) -> PITReferenceData:
    raw = strict_json_loads(path.read_text(encoding="utf-8"))
    allowed = {"listings", "corporate_actions", "universe_memberships"}
    if (
        not isinstance(raw, dict)
        or not {"listings", "corporate_actions"}.issubset(raw)
        or set(raw) - allowed
    ):
        raise ValueError(
            "reference data must contain listings and corporate_actions arrays; universe_memberships is optional"
        )
    for key in allowed:
        if key in raw and not isinstance(raw[key], list):
            raise ValueError(f"reference data {key} must be an array")
    listings = []
    for item in raw["listings"]:
        if not isinstance(item, dict):
            raise ValueError("each listing must be an object")
        values = dict(item)
        values["valid_from"] = date.fromisoformat(values["valid_from"])
        values["valid_to"] = (
            None if values.get("valid_to") is None else date.fromisoformat(values["valid_to"])
        )
        listings.append(PITListing(**values))
    actions = []
    for item in raw["corporate_actions"]:
        if not isinstance(item, dict):
            raise ValueError("each corporate action must be an object")
        values = dict(item)
        values["effective_date"] = date.fromisoformat(values["effective_date"])
        values["record_date"] = (
            None if values.get("record_date") is None else date.fromisoformat(values["record_date"])
        )
        values["payable_date"] = (
            None
            if values.get("payable_date") is None
            else date.fromisoformat(values["payable_date"])
        )
        actions.append(CorporateAction(**values))
    memberships = []
    for item in raw.get("universe_memberships", []):
        if not isinstance(item, dict):
            raise ValueError("each universe membership must be an object")
        values = dict(item)
        values["valid_from"] = date.fromisoformat(values["valid_from"])
        values["valid_to"] = (
            None if values.get("valid_to") is None else date.fromisoformat(values["valid_to"])
        )
        memberships.append(PITUniverseMembership(**values))
    return PITReferenceData(listings, actions, memberships)


def _write_many_new(items: list[tuple[Path, bytes]]) -> None:
    """Publish one or more immutable files without exposing partial file contents.

    Each file is staged and fsynced in its destination directory, then linked
    into place with no-overwrite semantics. If any publication fails, files
    created by this invocation are removed. Multiple destinations are not a
    filesystem-wide atomic transaction; consumers should treat the report
    sidecar as the commit marker for a multi-file output set.
    """
    if not items:
        raise ValueError("at least one immutable output is required")
    destinations = [Path(path) for path, _ in items]
    if len(set(destinations)) != len(destinations):
        raise ValueError("immutable output destinations must be unique")
    staged: list[tuple[Path, Path]] = []
    published: list[Path] = []
    try:
        for destination, content in items:
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary_name = tempfile.mkstemp(
                prefix=f".{destination.name}.staging-", dir=destination.parent
            )
            temporary = Path(temporary_name)
            staged.append((temporary, destination))
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)

        for temporary, destination in staged:
            os.link(temporary, destination)
            published.append(destination)
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)
        for parent in sorted({p.parent for p in destinations}, key=str):
            parent_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
    except Exception:

        for destination in reversed(published):
            destination.unlink(missing_ok=True)
        raise
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def _write_new(path: Path, content: bytes) -> None:
    _write_many_new([(path, content)])


def _publish_streamed_with_report(
    output: Path, staged_output: Path, report_path: Path, report_content: bytes
) -> None:
    """Publish a streamed output together with its commit marker, or roll back."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, report_name = tempfile.mkstemp(
        prefix=f".{report_path.name}.normalize-", dir=report_path.parent
    )
    staged_report = Path(report_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(report_content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged_report, 0o600)
        published: list[Path] = []
        try:
            os.link(staged_output, output)
            published.append(output)
            os.link(staged_report, report_path)
            published.append(report_path)
        except Exception:
            for path in reversed(published):
                path.unlink(missing_ok=True)
            raise
        for parent in sorted({output.parent, report_path.parent}, key=str):
            parent_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
    finally:
        staged_report.unlink(missing_ok=True)


def _normalize_upstox_bounded(
    args: argparse.Namespace, normalizer: UpstoxV3Normalizer, reference_revision: str | None
) -> int:
    """Stream decoded Upstox rows to canonical events with bounded memory.

    Ordering is defined by `capture_sequence`: the decoder emits journal records
    in append order, so events are written in that order without a global sort.
    A non-increasing sequence is an error; gaps are reported and prevent a
    research-grade classification.
    """
    output = Path(args.output)
    report_path = output.with_suffix(output.suffix + ".quality.json")
    if output.exists() or report_path.exists():
        raise ValueError("immutable output or quality report already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{output.name}.normalize-", dir=output.parent)
    temporary = Path(temporary_name)
    hasher = hashlib.sha256()
    warnings: list[str] = []
    input_rows = 0
    event_count = 0
    previous_sequence = 0
    try:
        with os.fdopen(fd, "wb") as stream:
            for row in _iter_jsonl(Path(args.input)):
                if row.get("event_type") == "gap":
                    raise ValueError("Upstox decoded input must not contain gap records")
                if row.get("schema_version") != 1 or row.get("provider") != "upstox":
                    raise ValueError("decoded row must be schema_version 1 from provider upstox")
                sequence = row.get("capture_sequence")
                if type(sequence) is not int or sequence <= 0:
                    raise ValueError("decoded row lacks a positive capture_sequence")
                if previous_sequence and sequence <= previous_sequence:
                    raise ValueError(
                        f"capture_sequence {sequence} is not strictly increasing "
                        f"after {previous_sequence}"
                    )
                if previous_sequence == 0 and sequence != 1:
                    warnings.append(f"capture_stream_does_not_start_at_one:{sequence}")
                elif previous_sequence and sequence != previous_sequence + 1:
                    warnings.append(f"capture_sequence_gap:{previous_sequence}->{sequence}")
                previous_sequence = sequence
                frame_hash = row.get("payload_sha256")
                if (
                    not isinstance(frame_hash, str)
                    or len(frame_hash) != 64
                    or any(char not in "0123456789abcdef" for char in frame_hash)
                ):
                    raise ValueError("decoded row lacks a valid payload_sha256")
                receive = row.get("received_at_utc_ns", row.get("received_utc_ns"))
                if type(receive) is not int or receive <= 0:
                    raise ValueError("decoded row lacks a valid received timestamp")
                payload = row.get("message")
                if not isinstance(payload, dict):
                    raise ValueError("decoded row lacks a message object")
                events = normalizer.normalize(
                    payload,
                    received_utc_ns=receive,
                    received_monotonic_ns=row.get("received_monotonic_ns"),
                    local_sequence=sequence,
                    source_frame_sha256=frame_hash,
                )
                for event in events:
                    encoded = canonical_bytes(event.as_dict()) + b"\n"
                    stream.write(encoded)
                    hasher.update(encoded)
                    event_count += 1
                input_rows += 1
            if event_count == 0:
                raise ValueError("no market observations were normalized")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        report = {
            "schema_version": 1,
            "provider": "upstox",
            "event_schema_version": CANONICAL_EVENT_SCHEMA_VERSION,
            "normalizer_version": NORMALIZER_VERSIONS["upstox"],
            "reference_revision_sha256": reference_revision,
            "input_rows": input_rows,
            "canonical_events": event_count,
            "ordering_contract": (
                "capture_sequence strictly increasing; decoder append order; "
                "no global sort; bounded memory"
            ),
            "explicit_capture_gaps": len(warnings),
            "warnings": warnings,
            "output_sha256": hasher.hexdigest(),
            "research_grade": not warnings,
            "quality_limitations": [
                "provider_callbacks_are_not_raw_exchange_packets",
                "no_exchange_sequence_or_fifo_queue_position_is_inferred",
                "last_trade_snapshot_changes_are_not_confirmed_trade_prints",
            ],
        }
        report_content = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
        _publish_streamed_with_report(output, temporary, report_path, report_content)
    finally:
        temporary.unlink(missing_ok=True)
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


CANONICAL_EVENT_SCHEMA_VERSION = 1
NORMALIZER_VERSIONS = {"upstox": "upstox-v3-v1", "fyers": "fyers-v3-v1"}


def _bind_reference_revision(
    path: Path, instrument_map: dict[str, str], venue_map: dict[str, str]
) -> str:
    """Bind the projection to an exact reference bytes revision.

    The revision hash covers the canonical object excluding the binding
    field; the embedded maps must match the maps used by the normalizer
    exactly. This is a self-attested consistency binding, not an
    authenticated signature. Unknown instruments remain unresolved.
    """
    raw = path.read_bytes()
    declared = strict_json_loads(raw)
    if not isinstance(declared, dict) or declared.get("schema_version") != 1:
        raise ValueError("reference revision must be a v1 object")
    declared_digest = declared.get("revision_sha256")
    if not isinstance(declared_digest, str):
        raise ValueError("reference revision has no sha256 binding")
    without_binding = dict(declared)
    without_binding.pop("revision_sha256")
    digest = hashlib.sha256(canonical_bytes(without_binding)).hexdigest()
    if declared_digest != digest:
        raise ValueError("reference revision sha256 does not match its exact content")
    instruments = declared.get("instruments")
    venues = declared.get("venues", {})
    if not isinstance(instruments, dict) or not isinstance(venues, dict):
        raise ValueError("reference revision maps must be objects")
    if instruments != instrument_map:
        raise ValueError("instrument map differs from the bound reference revision")
    if venues != venue_map:
        raise ValueError("venue map differs from the bound reference revision")
    return digest


def reference_revision_digest(path: Path) -> str:
    declared = strict_json_loads(path.read_text(encoding="utf-8"))
    if not isinstance(declared, dict) or declared.get("schema_version") != 1:
        raise ValueError("reference revision must be a v1 object")
    binding = declared.get("revision_sha256")
    if not isinstance(binding, str):
        raise ValueError("reference revision has no binding hash")
    body = dict(declared)
    body.pop("revision_sha256")
    digest = hashlib.sha256(canonical_bytes(body)).hexdigest()
    if digest != binding:
        raise ValueError("reference revision hash does not match its content")
    return digest


def _cmd_normalize(args: argparse.Namespace) -> int:
    instrument_map = strict_json_loads(args.instrument_map.read_text(encoding="utf-8"))
    if not isinstance(instrument_map, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or not v for k, v in instrument_map.items()
    ):
        raise ValueError(
            "instrument map must be a JSON object of provider instrument ID to canonical instrument ID"
        )
    venue_map = {}
    if args.venue_map:
        venue_map = strict_json_loads(args.venue_map.read_text(encoding="utf-8"))
        if not isinstance(venue_map, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) or not v for k, v in venue_map.items()
        ):
            raise ValueError(
                "venue map must be a JSON object of provider instrument ID to canonical venue"
            )
    if args.reference_revision and args.provider == "fyers" and venue_map:
        raise ValueError(
            "FYERS venue map is not consumed by the normalizer; leave it empty when bound"
        )
    reference_revision = (
        _bind_reference_revision(args.reference_revision, instrument_map, venue_map)
        if args.reference_revision
        else None
    )
    if args.provider == "upstox":
        upstox_normalizer = UpstoxV3Normalizer(instrument_map, venue_map)
        return _normalize_upstox_bounded(args, upstox_normalizer, reference_revision)
    fyers_normalizer = FyersV3Normalizer(instrument_map)
    rows = _read_jsonl(args.input)
    events: list[MarketEvent] = []
    gaps = []
    warnings = []
    expected_chain = "0" * 64
    chain_seen = False
    chain_verified = False
    chain_presence: set[bool] = set()
    for idx, row in enumerate(rows, 1):
        if args.provider == "fyers":
            chain_presence.add("record_hash" in row)
        if args.provider == "fyers" and "record_hash" in row:
            record = dict(row)
            record_hash = record.pop("record_hash")
            previous = record.get("previous_hash")
            if previous != expected_chain:
                raise ValueError(f"FYERS journal hash-chain predecessor mismatch at row {idx}")
            expected = hashlib.sha256(
                bytes.fromhex(expected_chain) + canonical_bytes(record)
            ).hexdigest()
            if record_hash != expected:
                raise ValueError(f"FYERS journal hash mismatch at row {idx}")
            expected_chain = expected
            chain_seen = True
        event_type = row.get("event_type")
        if event_type == "gap":
            gaps.append(row)
            continue
        if args.provider == "fyers" and event_type not in (None, "market_data"):
            continue



        receive = row.get("received_utc_ns", row.get("received_at_utc_ns"))
        if type(receive) is not int or receive <= 0:
            raise ValueError(f"row {idx} lacks a valid received UTC nanosecond timestamp")
        monotonic = row.get("received_monotonic_ns")
        sequence = row.get("local_sequence", row.get("capture_sequence"))
        payload = row.get("payload") if args.provider == "fyers" else row.get("message", row)
        if (
            args.provider == "fyers"
            and isinstance(payload, dict)
            and "symbol" not in payload
            and isinstance(row.get("symbol"), str)
        ):


            payload = dict(payload)
            payload["symbol"] = row["symbol"]
        if (
            args.provider == "upstox"
            and isinstance(payload, dict)
            and "feed_keys" in payload
            and "feeds" not in payload
        ):
            raise ValueError(
                "Upstox decoded-observations.jsonl is a diagnostic index, not a full quote export; decode raw protobuf frames and supply full V3 JSON message envelopes"
            )
        if not isinstance(payload, dict):
            raise ValueError(f"row {idx} payload is not a decoded provider object")
        frame_hash = (
            row.get("payload_sha256") if args.provider == "upstox" else row.get("record_hash")
        )
        if frame_hash is None:
            frame_hash = row.get("source_frame_sha256")
        if reference_revision is not None and (
            not isinstance(frame_hash, str)
            or len(frame_hash) != 64
            or any(char not in "0123456789abcdef" for char in frame_hash)
        ):
            raise ValueError(f"row {idx} lacks a source_frame_sha256 for archived projection")
        events.extend(fyers_normalizer.normalize_observations(
            payload,
            received_utc_ns=receive,
            received_monotonic_ns=monotonic,
            local_sequence=sequence,
            source_frame_sha256=frame_hash,
        ))
    if args.provider == "fyers" and len(chain_presence) > 1:
        raise ValueError("FYERS input mixes hash-chained and unchained records")
    if args.provider == "fyers" and rows and not chain_seen:
        warnings.append(
            "input_journal_hash_chain_not_present; source integrity was not verified by this command"
        )
    if args.provider == "fyers" and chain_seen:
        chain_verified = True
    if gaps and not args.allow_gaps:
        raise ValueError(
            f"capture contains {len(gaps)} explicit FYERS callback gap records; refusing to publish normalized stream (use --allow-gaps only for explicitly quarantined research)"
        )
    if not events:
        raise ValueError("no market observations were normalized")
    events.sort(
        key=lambda e: (
            e.received_utc_ns,
            e.provider,
            e.local_sequence if e.local_sequence is not None else -1,
            e.event_id,
        )
    )
    content = b"".join(canonical_bytes(e.as_dict()) + b"\n" for e in events)
    report_path = args.output.with_suffix(args.output.suffix + ".quality.json")
    report = {
        "schema_version": 1,
        "provider": args.provider,
        "event_schema_version": CANONICAL_EVENT_SCHEMA_VERSION,
        "normalizer_version": NORMALIZER_VERSIONS[args.provider],
        "reference_revision_sha256": reference_revision,
        "input_rows": len(rows),
        "canonical_events": len(events),
        "explicit_capture_gaps": len(gaps),
        "source_hash_chain_present": chain_seen,
        "source_hash_chain_verified": chain_verified,
        "warnings": warnings,
        "output_sha256": hashlib.sha256(content).hexdigest(),
        "research_grade": not bool(gaps) and (args.provider != "fyers" or chain_verified),
        "quality_limitations": [
            "provider_callbacks_are_not_raw_exchange_packets",
            "no_exchange_sequence_or_fifo_queue_position_is_inferred",
            "last_trade_snapshot_changes_are_not_confirmed_trade_prints",
        ],
    }
    report_content = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
    _write_many_new([(args.output, content), (report_path, report_content)])
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    events = [market_event_from_dict(row) for row in _read_jsonl(args.events)]
    results = reconcile_latest(
        events,
        now_ns=args.now_utc_ns,
        max_age_ns=args.max_age_ns,
        max_receive_skew_ns=args.max_receive_skew_ns,
        max_source_skew_ns=args.max_source_skew_ns,
        max_price_difference_bps=__import__("decimal").Decimal(str(args.max_price_difference_bps)),
    )
    payload = {
        "schema_version": 1,
        "now_utc_ns": args.now_utc_ns,
        "results": [asdict_result(x) for x in results],
    }
    text = json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if args.output:
        _write_new(args.output, text.encode())
    else:
        print(text, end="")
    return 0


def asdict_result(result: Any) -> Any:
    from dataclasses import asdict

    value = asdict(result)
    for key, item in list(value.items()):
        if hasattr(item, "as_tuple") or item.__class__.__name__ == "Decimal":
            value[key] = str(item)
    return value


def _cmd_build_dataset(args: argparse.Namespace) -> int:
    event_rows = _read_jsonl(args.events)
    events = [market_event_from_dict(row) for row in event_rows]
    refs = _load_reference_data(args.reference_data)
    builder = PITDatasetBuilder(refs)
    input_hash = hashlib.sha256()
    with Path(args.events).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            input_hash.update(chunk)
    coordinated_snapshot = None
    if args.coordinated_reference is not None:
        if args.universe_id is None or args.calendar_source is None:
            raise ValueError("coordinated mode requires universe and calendar")
        if args.corporate_action_source != args.coordinated_reference:
            raise ValueError(
                "coordinated mode uses one reference artifact for action lineage"
            )
        reference = CoordinatedPITReference.from_bytes(
            args.coordinated_reference.read_bytes()
        )
        calendar = load_calendar(args.calendar_source)
        session_dates = set()
        for event in events:
            observation = (
                event.source_timestamp_ns
                or event.last_trade_time_ns
                or event.received_utc_ns
            )
            session_dates.add(_utc_date(observation).isoformat())
        coordinated_snapshot = CoordinatedPITSnapshot.create(
            reference,
            calendar,
            calendar_source_sha256=hashlib.sha256(
                args.calendar_source.read_bytes()
            ).hexdigest(),
            knowledge_utc_ns=args.created_at_utc_ns,
            universe_id=args.universe_id,
            session_dates=sorted(session_dates),
        )
    rows, manifest = builder.build(
        events,
        dataset_id=args.dataset_id,
        created_at_utc_ns=args.created_at_utc_ns,
        max_event_age_ns=args.max_event_age_ns,
        universe_id=args.universe_id,
        input_sha256=input_hash.hexdigest(),
        dataset_origin=args.dataset_origin,
        coordinated_snapshot=coordinated_snapshot,
    )
    if not rows:
        raise ValueError("no eligible rows remain after point-in-time mapping and time filters")
    identity_evidence = None
    identity_arguments = (
        args.instrument_registry,
        args.calendar_source,
        args.corporate_action_source,
    )
    if any(item is not None for item in identity_arguments) and not all(
        item is not None for item in identity_arguments
    ):
        raise ValueError(
            "identity publication requires registry, calendar and action sources"
        )
    if args.dataset_origin == "MARKET" and not all(
        item is not None for item in identity_arguments
    ):
        raise ValueError("MARKET publication requires complete identity evidence")
    if all(item is not None for item in identity_arguments):
        revision = load_registry_revision(args.instrument_registry)
        proofs = {}
        for row in rows:
            event = row.event
            proof = resolve_provider_instrument(
                revision,
                event["provider"],
                event["provider_instrument_id"],
                row.session_date_ist,
                (
                    event["received_utc_ns"]
                    if coordinated_snapshot is None
                    else coordinated_snapshot.knowledge_utc_ns
                ),
            )
            if (
                proof.canonical_instrument_id != row.instrument_id
                or proof.listing_id != row.listing_id
            ):
                raise ValueError("published row differs from registry resolution")
            proofs[proof_key(proof)] = proof
        identity_evidence = DatasetIdentityEvidence(
            revision=revision,
            proofs=tuple(proofs.values()),
            registry_source_path=args.instrument_registry,
            calendar_source_path=args.calendar_source,
            corporate_action_source_path=args.corporate_action_source,
        )
    signer: DatasetSigner | None = None
    if args.kms_key_id:
        from nirnay.research.kms_signing import AwsKmsEd25519Signer

        signer = AwsKmsEd25519Signer.from_default_aws_credentials(
            args.kms_key_id, region_name=args.kms_region
        )
    destination = write_dataset(
        rows,
        manifest,
        args.output,
        parquet=args.parquet,
        signer=signer,
        signing_key_id=args.kms_key_id,
        identity_evidence=identity_evidence,
        coordinated_snapshot=coordinated_snapshot,
    )
    print(
        json.dumps(
            {
                "status": "published",
                "path": str(destination),
                "dataset_id": manifest.dataset_id,
                "row_count": manifest.row_count,
                "data_sha256": manifest.data_sha256,
                "input_sha256": manifest.input_sha256,
                "code_digest": manifest.code_digest,
                "config_digest": manifest.config_digest,
                "parquet": args.parquet,
                "signed": signer is not None,
                "identity_bound": identity_evidence is not None,
                "coordinated_snapshot_sha256": (
                    None
                    if coordinated_snapshot is None
                    else coordinated_snapshot.digest
                ),
                "signing_key_id": args.kms_key_id,
                "signing_public_key_b64": None if signer is None else signer.public_key_b64,
                "warnings": list(manifest.warnings),
            },
            sort_keys=True,
            indent=2,
        )
    )
    return 0


def _cmd_verify_dataset(args: argparse.Namespace) -> int:
    if args.for_research and args.admission is None:
        raise DatasetAdmissionError(
            "research verification requires --admission with a valid dataset-admission record"
        )
    if args.for_research and args.provider_evidence_register is None:
        raise DatasetAdmissionError(
            "research verification requires --provider-evidence-register "
            "with qualified provider evidence"
        )
    if args.admission is not None and (
        args.instrument_registry is None or args.raw_capture_root is None
    ):
        raise DatasetAdmissionError(
            "qualified admission requires --instrument-registry and "
            "--raw-capture-root"
        )
    trusted: dict[str, str] = {}
    for item in args.trusted_key:
        key_id, separator, public_key = item.partition("=")
        if not separator or not key_id or not public_key or key_id in trusted:
            raise ValueError("--trusted-key must be unique KEY_ID=BASE64 values")
        trusted[key_id] = public_key
    result = verify_published_dataset(args.dataset, trusted_public_keys=trusted or None)
    if args.admission is not None:
        ledger = (
            load_provider_evidence_ledger(args.provider_evidence_register)
            if args.provider_evidence_register is not None
            else None
        )
        result["admission"] = admit_published_dataset(
            args.dataset,
            args.admission,
            provider_evidence_ledger=ledger,
            require_provider_evidence=args.provider_evidence_register is not None
            or args.for_research,
            registry_revision=(
                load_registry_revision(args.instrument_registry)
                if args.instrument_registry is not None
                else None
            ),
            trusted_public_keys=trusted,
            raw_capture_root=args.raw_capture_root,
        )
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


def _cmd_admit_dataset(args: argparse.Namespace) -> int:
    ledger = (
        load_provider_evidence_ledger(args.provider_evidence_register)
        if args.provider_evidence_register is not None
        else None
    )
    trusted: dict[str, str] = {}
    for item in args.trusted_key:
        key_id, separator, public_key = item.partition("=")
        if not separator or not key_id or not public_key or key_id in trusted:
            raise ValueError("--trusted-key must be unique KEY_ID=BASE64 values")
        trusted[key_id] = public_key
    receipt = admit_published_dataset(
        args.dataset,
        args.admission,
        provider_evidence_ledger=ledger,
        require_provider_evidence=args.provider_evidence_register is not None,
        registry_revision=(
            load_registry_revision(args.instrument_registry)
            if args.instrument_registry is not None
            else None
        ),
        trusted_public_keys=trusted,
        raw_capture_root=args.raw_capture_root,
    )
    print(json.dumps(receipt, sort_keys=True, indent=2))
    return 0


def _cmd_alpha_search(args: argparse.Namespace) -> int:
    bars = []
    with args.csv.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or not {"timestamp_ns", "close"}.issubset(reader.fieldnames):
            raise ValueError("CSV must contain timestamp_ns and close columns")
        for line, row in enumerate(reader, 2):
            try:
                bars.append(Bar(timestamp_ns=int(row["timestamp_ns"]), close=float(row["close"])))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{args.csv}:{line}: invalid timestamp_ns or close") from exc
    cost_overrides = {
        "brokerage_bps": args.brokerage_bps,
        "exchange_and_regulatory_bps": args.exchange_regulatory_bps,
        "taxes_bps": args.taxes_bps,
        "spread_bps": args.spread_bps,
        "slippage_bps": args.slippage_bps,
        "market_impact_bps": args.market_impact_bps,
    }
    costs = None
    if any(value is not None for value in cost_overrides.values()):
        defaults = AlphaCosts()
        declared = {key: getattr(defaults, key) for key in cost_overrides}
        declared.update({key: value for key, value in cost_overrides.items() if value is not None})
        costs = AlphaCosts(**declared)
    registry = ExperimentRegistry(args.registry)
    report, receipt = run_registered_search(
        registry,
        args.experiment_id,
        bars,
        costs=costs,
        periods_per_year=args.periods_per_year,
        require_statistical_significance=args.require_statistical_significance,
    )
    payload = research_report_bytes(report).decode("utf-8")
    if args.output:
        _write_new(args.output, payload.encode("utf-8"))
    else:
        print(payload, end="")

    return 0 if receipt.status in {"completed", "rejected"} else 2


def _cmd_register_experiment(args: argparse.Namespace) -> int:
    record = load_experiment(args.record)
    registry = ExperimentRegistry(args.registry)
    receipt = registry.register(record)
    payload: dict[str, Any] = {
        "status": "registered",
        "experiment_id": receipt.experiment_id,
        "sequence": receipt.sequence,
        "holdout_key": receipt.holdout_key,
        "record_hash": receipt.record_hash,
        "previous_hash": receipt.previous_hash,
    }
    if args.kms_key_id:
        from nirnay.research.kms_signing import AwsKmsEd25519Signer

        signer = AwsKmsEd25519Signer.from_default_aws_credentials(
            args.kms_key_id, region_name=args.kms_region
        )
        payload["head_signature"] = registry.sign_head(signer, args.kms_key_id)
    print(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


def _cmd_claim_holdout(args: argparse.Namespace) -> int:
    record = load_experiment(args.record)
    registry = ExperimentRegistry(args.registry)
    claim = registry.claim_holdout(record, claim_kind=args.claim_kind, replicates=args.replicates)
    print(
        json.dumps(
            {
                "status": "holdout_claimed",
                "holdout_key": claim.holdout_key,
                "claim_kind": claim.claim_kind,
                "experiment_id": claim.experiment_id,
                "registered_at_utc": claim.registered_at_utc,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    )
    return 0


def _cmd_compare_experiments(args: argparse.Namespace) -> int:
    trusted: dict[str, str] = {}
    for item in args.trusted_key:
        key_id, separator, public_key = item.partition("=")
        if not separator or not key_id or not public_key or key_id in trusted:
            raise ValueError("--trusted-key must be unique KEY_ID=BASE64 values")
        trusted[key_id] = public_key
    if args.registry:
        result = compare_experiments(
            args.left,
            args.right,
            registry=ExperimentRegistry(args.registry),
            trusted_public_keys=trusted or None,
            dataset_dir=args.dataset,
        )
    else:
        left = load_experiment(args.left)
        right = load_experiment(args.right)
        result = compare_experiments(left, right, dataset_dir=args.dataset)
    print(research_report_bytes(result).decode("utf-8"), end="")
    return 0


def _cmd_validation_report(args: argparse.Namespace) -> int:
    from nirnay.research.validation_report import (
        build_validation_report,
        load_frozen_record,
        validation_report_bytes,
    )

    trusted: dict[str, str] = {}
    for item in args.trusted_key:
        key_id, separator, public_key = item.partition("=")
        if not separator or not key_id or not public_key or key_id in trusted:
            raise ValueError("--trusted-key must be unique KEY_ID=BASE64 values")
        trusted[key_id] = public_key
    record = load_frozen_record(args.record)
    registry = ExperimentRegistry(args.registry) if args.registry else None
    report = build_validation_report(
        record, args.dataset, registry=registry, trusted_public_keys=trusted or None
    )
    payload = validation_report_bytes(report)
    if args.output:
        _write_new(args.output, payload)
    else:
        sys.stdout.buffer.write(payload)
    return 0


def _cmd_run_research_job(args: argparse.Namespace) -> int:
    from nirnay.research.research_jobs import run_job

    if args.dataset is None or args.admission is None:
        raise DatasetAdmissionError(
            "research jobs require --dataset and --admission before any side effect"
        )
    if (
        args.provider_evidence_register is None
        or args.instrument_registry is None
        or args.raw_capture_root is None
        or not args.trusted_key
    ):
        raise DatasetAdmissionError(
            "research jobs require provider, registry, raw-capture and "
            "trusted-key evidence"
        )
    trusted: dict[str, str] = {}
    for item in args.trusted_key:
        key_id, separator, public_key = item.partition("=")
        if not separator or not key_id or not public_key or key_id in trusted:
            raise ValueError("--trusted-key must be unique KEY_ID=BASE64 values")
        trusted[key_id] = public_key
    result = run_job(
        args.manifest,
        args.registry,
        dataset_dir=args.dataset,
        admission=args.admission,
        job_id=args.job_id,
        registry_revision=load_registry_revision(args.instrument_registry),
        provider_evidence_ledger=load_provider_evidence_ledger(
            args.provider_evidence_register
        ),
        trusted_public_keys=trusted,
        raw_capture_root=args.raw_capture_root,
    )
    payload = json.dumps(
        result.as_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    sys.stdout.buffer.write(payload + b"\n")
    return result.exit_code


def _cmd_list_experiments(args: argparse.Namespace) -> int:
    registry = ExperimentRegistry(args.registry)
    experiments = [
        {
            "experiment_id": row.experiment_id,
            "status": row.status,
            "sequence": row.sequence,
            "registered_at_utc": row.registered_at_utc,
            "attempted_configs": len(row.body.get("attempted_configs", [])),
            "holdout_key": row.holdout_key,
            "record_hash": row.record_hash,
        }
        for row in registry.records()
    ]
    payload = {"status": "listed", "count": len(experiments), "experiments": experiments}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


def _cmd_list_features(args: argparse.Namespace) -> int:
    specs = feature_specs_as_dicts()
    payload = {"status": "listed", "count": len(specs), "features": specs}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quantlab", description="Nirnay deterministic quantitative research tools"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser(
        "build-dataset", help="build immutable bitemporal point-in-time JSONL/Parquet dataset"
    )
    build.add_argument("--events", type=Path, required=True, help="canonical MarketEvent JSONL")
    build.add_argument(
        "--reference-data", type=Path, required=True, help="bitemporal listing/action JSON"
    )
    build.add_argument("--dataset-id", required=True)
    build.add_argument("--created-at-utc-ns", type=int, required=True)
    build.add_argument("--max-event-age-ns", type=int)
    build.add_argument(
        "--universe-id", help="apply a bitemporal point-in-time universe membership filter"
    )
    build.add_argument("--output", type=Path, required=True)
    build.add_argument(
        "--dataset-origin",
        choices=("SYNTHETIC", "MARKET"),
        default="SYNTHETIC",
        help="explicit origin; MARKET requires complete identity evidence",
    )
    build.add_argument("--instrument-registry", type=Path)
    build.add_argument("--calendar-source", type=Path)
    build.add_argument("--corporate-action-source", type=Path)
    build.add_argument(
        "--coordinated-reference",
        type=Path,
        help="complete coordinated-pit-reference-v1 artifact",
    )
    build.add_argument(
        "--parquet",
        action="store_true",
        help="also emit Zstandard-compressed Parquet; requires pyarrow",
    )
    build.add_argument(
        "--kms-key-id",
        help="optional AWS KMS Ed25519 key ARN for detached dataset-manifest signing",
    )
    build.add_argument("--kms-region", help="optional AWS region for the dataset-signing KMS key")
    build.set_defaults(handler=_cmd_build_dataset)

    verify = sub.add_parser(
        "verify-dataset", help="verify manifest, artifact checksums and canonical dataset digest"
    )
    verify.add_argument("dataset", type=Path)
    verify.add_argument(
        "--trusted-key",
        action="append",
        default=[],
        metavar="KEY_ID=BASE64",
        help="trusted Ed25519 public key for signed datasets; repeat per key",
    )
    verify.add_argument(
        "--admission", type=Path, help="dataset-admission record required before research use"
    )
    verify.add_argument(
        "--for-research",
        action="store_true",
        help="refuse verification unless a valid admission record is supplied",
    )
    verify.add_argument(
        "--provider-evidence-register",
        type=Path,
        help="governed provider evidence register; required with --for-research",
    )
    verify.add_argument("--instrument-registry", type=Path)
    verify.add_argument("--raw-capture-root", type=Path)
    verify.set_defaults(handler=_cmd_verify_dataset)

    admit = sub.add_parser(
        "admit-dataset", help="validate a dataset-admission record against a published release"
    )
    admit.add_argument(
        "--dataset", type=Path, required=True, help="published immutable dataset directory"
    )
    admit.add_argument(
        "--admission", type=Path, required=True, help="versioned dataset-admission record"
    )
    admit.add_argument(
        "--provider-evidence-register",
        type=Path,
        help="governed provider evidence register to bind qualified evidence",
    )
    admit.add_argument("--instrument-registry", type=Path)
    admit.add_argument("--raw-capture-root", type=Path)
    admit.add_argument(
        "--trusted-key",
        action="append",
        default=[],
        metavar="KEY_ID=BASE64",
        help="trusted Ed25519 public key; required for qualified admission",
    )
    admit.set_defaults(handler=_cmd_admit_dataset)

    normalize = sub.add_parser(
        "normalize",
        help="normalize decoded Upstox V3 JSON or FYERS SDK journal to canonical MarketEvent JSONL",
    )
    normalize.add_argument("--provider", choices=("upstox", "fyers"), required=True)
    normalize.add_argument("--input", type=Path, required=True)
    normalize.add_argument("--instrument-map", type=Path, required=True)
    normalize.add_argument("--venue-map", type=Path)
    normalize.add_argument("--output", type=Path, required=True)
    normalize.add_argument(
        "--allow-gaps",
        action="store_true",
        help="allow explicit FYERS gap records; output is marked non-research-grade",
    )
    normalize.add_argument(
        "--reference-revision",
        type=Path,
        help="exact reference snapshot revision binding instrument and venue maps",
    )
    normalize.set_defaults(handler=_cmd_normalize)

    reconcile = sub.add_parser(
        "reconcile", help="cross-check latest Upstox/FYERS canonical state observations"
    )
    reconcile.add_argument("--events", type=Path, required=True)
    reconcile.add_argument("--now-utc-ns", type=int, required=True)
    reconcile.add_argument("--max-age-ns", type=int, default=5_000_000_000)
    reconcile.add_argument("--max-receive-skew-ns", type=int, default=2_000_000_000)
    reconcile.add_argument("--max-source-skew-ns", type=int, default=2_000_000_000)
    reconcile.add_argument("--max-price-difference-bps", type=float, default=5.0)
    reconcile.add_argument("--output", type=Path)
    reconcile.set_defaults(handler=_cmd_reconcile)

    alpha = sub.add_parser(
        "alpha-search", help="bounded close-based candidate-family research screen"
    )
    alpha.add_argument("csv", type=Path, help="chronological CSV with timestamp_ns,close")
    alpha.add_argument(
        "--registry",
        type=Path,
        required=True,
        help="experiment registry containing a prior registered record",
    )
    alpha.add_argument(
        "--experiment-id",
        required=True,
        help="pre-registered experiment id; unregistered runs are refused",
    )
    alpha.add_argument(
        "--periods-per-year",
        type=float,
        default=None,
        help="optional assertion of the registered periods_per_year; "
        "the registered value is always used",
    )
    alpha.add_argument("--brokerage-bps", type=float)
    alpha.add_argument("--exchange-regulatory-bps", type=float)
    alpha.add_argument("--taxes-bps", type=float)
    alpha.add_argument("--spread-bps", type=float)
    alpha.add_argument("--slippage-bps", type=float)
    alpha.add_argument("--market-impact-bps", type=float)
    alpha.add_argument("--require-statistical-significance", action="store_true")
    alpha.add_argument("--output", type=Path)
    alpha.set_defaults(handler=_cmd_alpha_search)

    register = sub.add_parser(
        "register-experiment", help="register a frozen pre-registered experiment record"
    )
    register.add_argument("--registry", type=Path, required=True)
    register.add_argument("--record", type=Path, required=True)
    register.add_argument(
        "--kms-key-id", help="optional AWS KMS Ed25519 key ARN for registry head signing"
    )
    register.add_argument("--kms-region", help="optional AWS region for the signing key")
    register.set_defaults(handler=_cmd_register_experiment)

    claim = sub.add_parser(
        "claim-holdout", help="add an atomic holdout claim, normally verification-only"
    )
    claim.add_argument("--registry", type=Path, required=True)
    claim.add_argument("--record", type=Path, required=True)
    claim.add_argument(
        "--claim-kind", choices=("selection", "verification_only"), default="verification_only"
    )
    claim.add_argument("--replicates", help="original experiment_id for verification-only claims")
    claim.set_defaults(handler=_cmd_claim_holdout)

    compare = sub.add_parser(
        "compare-experiments", help="compare two frozen terminal experiments byte-stably"
    )
    compare.add_argument(
        "--left", required=True, help="experiment id with --registry, else record file"
    )
    compare.add_argument(
        "--right", required=True, help="experiment id with --registry, else record file"
    )
    compare.add_argument("--registry", type=Path)
    compare.add_argument(
        "--dataset", type=Path, help="optional published dataset for manifest binding"
    )
    compare.add_argument("--trusted-key", action="append", default=[], metavar="KEY_ID=BASE64")
    compare.set_defaults(handler=_cmd_compare_experiments)

    report = sub.add_parser(
        "validation-report", help="emit a deterministic integrity-only validation report"
    )
    report.add_argument(
        "--record",
        type=Path,
        required=True,
        help="frozen experiment record with a record_sha256 digest",
    )
    report.add_argument(
        "--dataset", type=Path, required=True, help="published immutable dataset directory"
    )
    report.add_argument(
        "--registry",
        type=Path,
        help="optional registry; when given the stored record is authoritative",
    )
    report.add_argument("--trusted-key", action="append", default=[], metavar="KEY_ID=BASE64")
    report.add_argument("--output", type=Path)
    report.set_defaults(handler=_cmd_validation_report)

    job = sub.add_parser(
        "run-research-job", help="validate and dry-run one local opt-in research job"
    )
    job.add_argument("--manifest", type=Path, required=True)
    job.add_argument(
        "--dataset",
        type=Path,
        help="published admitted dataset directory; no dataset is built here",
    )
    job.add_argument(
        "--registry",
        type=Path,
        required=True,
        help="append-only experiment registry that receives the run record",
    )
    job.add_argument("--job-id", help="job id from the manifest; defaults to the first job")
    job.add_argument(
        "--admission", type=Path, help="dataset-admission record required before any research use"
    )
    job.add_argument("--provider-evidence-register", type=Path)
    job.add_argument("--instrument-registry", type=Path)
    job.add_argument("--raw-capture-root", type=Path)
    job.add_argument(
        "--trusted-key",
        action="append",
        default=[],
        metavar="KEY_ID=BASE64",
    )
    job.set_defaults(handler=_cmd_run_research_job)

    listing = sub.add_parser(
        "list-experiments", help="list registered and terminal experiment records"
    )
    listing.add_argument("--registry", type=Path, required=True)
    listing.set_defaults(handler=_cmd_list_experiments)

    features = sub.add_parser("list-features", help="list registered feature specs")
    features.set_defaults(handler=_cmd_list_features)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"quantlab: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
