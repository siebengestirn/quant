"""Coordinated point-in-time reference artifacts and reconstructable snapshots."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from nirnay.contracts.canonical_json import strict_json_loads
from nirnay.data.exchange_calendar import (
    CalendarDocument,
    document_fields,
    parse_calendar,
    validate_calendar,
)
from nirnay.data.pit_universe import (
    CONFLICTING_STATUS,
    INVALID_STATUS_EVENT,
    STALE_STATUS_REVISION,
    StatusEvent,
    coerce_event,
    point_in_time_universe,
    qualify_status_artifact,
)
from nirnay.errors import ValidationError
from nirnay.research.market import canonical_bytes

if TYPE_CHECKING:
    from nirnay.research.point_in_time import PITReferenceData

REFERENCE_SCHEMA = "coordinated-pit-reference-v1"
SNAPSHOT_SCHEMA = "coordinated-pit-snapshot-v1"
SNAPSHOT_FILENAME = "reference-snapshot.json"
_REFERENCE_FIELDS = {
    "schema_version",
    "exchange",
    "segment",
    "listings",
    "corporate_actions",
    "universe_memberships",
    "universe_status_history",
    "universe_symbols",
    "universe_aliases",
}
_SNAPSHOT_FIELDS = {
    "schema_version",
    "reference_artifact",
    "reference_artifact_sha256",
    "snapshot_knowledge_utc_ns",
    "universe_id",
    "exchange",
    "segment",
    "calendar",
    "calendar_digest",
    "calendar_source_sha256",
    "universe_artifact_digest",
    "universe_visible_digest",
    "universe_decision_digest",
    "universe_decisions",
    "corporate_action_snapshot",
    "corporate_action_snapshot_digest",
    "coordinated_snapshot_sha256",
}


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _plain(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if hasattr(value, "_asdict"):
        return _plain(value._asdict())
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    return value


def _model_dict(value: object) -> dict[str, Any]:
    return _plain(asdict(value))


def _date_value(value: object, field: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO date")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO date") from exc


def _optional_date(value: object, field: str) -> date | None:
    return None if value is None else _date_value(value, field)


def _records(value: object, field: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list) or any(
        not isinstance(item, Mapping) for item in value
    ):
        raise ValueError(f"{field} must contain only objects")
    return value


def coordinated_reference_digest(reference_data: PITReferenceData) -> str:
    """Bind the exact builder-owned listing, action and membership records."""
    return _digest(
        {
            "listings": [_model_dict(item) for item in reference_data.listings],
            "corporate_actions": [
                _model_dict(item) for item in reference_data.actions
            ],
            "universe_memberships": [
                _model_dict(item) for item in reference_data.universe_memberships
            ],
        }
    )


def _reference_data(document: Mapping[str, Any]) -> PITReferenceData:
    from nirnay.research.point_in_time import (
        CorporateAction,
        PITListing,
        PITReferenceData,
        PITUniverseMembership,
    )

    listings = []
    for item in _records(document["listings"], "listings"):
        values = dict(item)
        values["valid_from"] = _date_value(values["valid_from"], "valid_from")
        values["valid_to"] = _optional_date(values["valid_to"], "valid_to")
        listings.append(PITListing(**values))
    actions = []
    for item in _records(document["corporate_actions"], "corporate_actions"):
        values = dict(item)
        values["effective_date"] = _date_value(
            values["effective_date"], "effective_date"
        )
        values["record_date"] = _optional_date(
            values.get("record_date"), "record_date"
        )
        values["payable_date"] = _optional_date(
            values.get("payable_date"), "payable_date"
        )
        actions.append(CorporateAction(**values))
    memberships = []
    for item in _records(
        document["universe_memberships"], "universe_memberships"
    ):
        values = dict(item)
        values["valid_from"] = _date_value(values["valid_from"], "valid_from")
        values["valid_to"] = _optional_date(values["valid_to"], "valid_to")
        memberships.append(PITUniverseMembership(**values))
    reference = PITReferenceData(listings, actions, memberships)
    core = {
        key: document[key]
        for key in ("listings", "corporate_actions", "universe_memberships")
    }
    if core != {
        "listings": [_model_dict(item) for item in reference.listings],
        "corporate_actions": [_model_dict(item) for item in reference.actions],
        "universe_memberships": [
            _model_dict(item) for item in reference.universe_memberships
        ],
    }:
        raise ValueError("reference records are not in canonical typed form")
    return reference


def _status_history(
    value: object,
) -> dict[str, tuple[StatusEvent, ...]]:
    if not isinstance(value, Mapping):
        raise ValueError("universe_status_history must be an object")
    if any(
        not isinstance(values, Sequence) or isinstance(values, (str, bytes))
        for values in value.values()
    ):
        raise ValueError("universe status histories must be arrays")
    history = {
        identity: tuple(coerce_event(item) for item in values)
        for identity, values in value.items()
    }
    qualification = qualify_status_artifact(history)
    if not qualification.qualified:
        raise ValueError(
            "universe status artifact is invalid: "
            + "; ".join(qualification.errors)
        )
    return history


def _aliases(
    symbols_value: object, aliases_value: object
) -> tuple[tuple[str, ...], dict[str, tuple[str, str]]]:
    if not isinstance(symbols_value, list) or not symbols_value:
        raise ValueError("universe_symbols must be a non-empty array")
    if any(not isinstance(item, str) or not item for item in symbols_value):
        raise ValueError("universe_symbols must contain non-empty strings")
    symbols = tuple(symbols_value)
    if list(symbols) != sorted(set(symbols)):
        raise ValueError("universe_symbols must be sorted and unique")
    aliases: dict[str, tuple[str, str]] = {}
    for item in _records(aliases_value, "universe_aliases"):
        if set(item) != {"symbol", "provider", "provider_instrument_id"}:
            raise ValueError("universe alias has an invalid shape")
        symbol = item["symbol"]
        provider = item["provider"]
        provider_id = item["provider_instrument_id"]
        if not all(isinstance(value, str) and value for value in item.values()):
            raise ValueError("universe alias values must be non-empty strings")
        if symbol in aliases:
            raise ValueError("duplicate universe alias")
        aliases[symbol] = (provider, provider_id)
    if set(aliases) != set(symbols):
        raise ValueError("universe aliases must exactly cover universe symbols")
    if [item["symbol"] for item in aliases_value] != list(symbols):
        raise ValueError("universe aliases must follow canonical symbol order")
    return symbols, aliases


def _knowledge_text(value: int) -> str:
    moment = datetime.fromtimestamp(value // 1_000_000_000, tz=UTC)
    return moment.isoformat().replace("+00:00", "Z")


def _calendar_document(document: CalendarDocument) -> dict[str, Any]:
    return {**document_fields(document), "digest": document.digest}


def _calendar_bytes(document: CalendarDocument) -> bytes:
    return canonical_bytes(_calendar_document(document))


@dataclass(frozen=True, slots=True)
class CoordinatedPITReference:
    """One canonical artifact joining exact references and universe history."""

    document: dict[str, Any]
    reference_data: PITReferenceData
    status_history: dict[str, tuple[StatusEvent, ...]]
    symbols: tuple[str, ...]
    aliases: dict[str, tuple[str, str]]
    exchange: str
    segment: str
    digest: str

    @classmethod
    def from_dict(cls, document: object) -> CoordinatedPITReference:
        """Decode one complete reference artifact without external fallback."""
        if not isinstance(document, Mapping) or set(document) != _REFERENCE_FIELDS:
            raise ValueError("coordinated reference artifact has an invalid shape")
        if document["schema_version"] != REFERENCE_SCHEMA:
            raise ValueError("unsupported coordinated reference schema")
        exchange = document["exchange"]
        segment = document["segment"]
        if not all(
            isinstance(value, str) and value.strip()
            for value in (exchange, segment)
        ):
            raise ValueError("coordinated exchange and segment are required")
        reference_data = _reference_data(document)
        history = _status_history(document["universe_status_history"])
        symbols, aliases = _aliases(
            document["universe_symbols"], document["universe_aliases"]
        )
        canonical = dict(document)
        return cls(
            document=canonical,
            reference_data=reference_data,
            status_history=history,
            symbols=symbols,
            aliases=aliases,
            exchange=exchange,
            segment=segment,
            digest=_digest(canonical),
        )

    @classmethod
    def from_bytes(cls, payload: bytes) -> CoordinatedPITReference:
        """Require canonical bytes so the artifact can be reconstructed exactly."""
        try:
            document = strict_json_loads(payload)
        except ValidationError as exc:
            raise ValueError("coordinated reference artifact is invalid") from exc
        reference = cls.from_dict(document)
        if payload != canonical_bytes(reference.document):
            raise ValueError("coordinated reference artifact is not canonical bytes")
        return reference

    def resolver(self, knowledge_utc_ns: int) -> Any:
        """Resolve aliases through the same listing revision as dataset rows."""
        knowledge_text = _knowledge_text(knowledge_utc_ns)

        def resolve(
            symbol: str, *, market_date: str, observed_at: str
        ) -> dict[str, str | None]:
            if observed_at != knowledge_text:
                raise ValueError("resolver escaped the coordinated knowledge time")
            provider, provider_id = self.aliases[symbol]
            listing = self.reference_data.resolve(
                provider,
                provider_id,
                valid_on=date.fromisoformat(market_date),
                known_at_ns=knowledge_utc_ns,
            )
            valid_to = (
                None
                if listing.valid_to is None
                else (listing.valid_to + timedelta(days=1)).isoformat()
            )
            return {
                "canonical_instrument_id": listing.instrument_id,
                "valid_from": listing.valid_from.isoformat(),
                "valid_to": valid_to,
            }

        return resolve


@dataclass(frozen=True, slots=True)
class CoordinatedPITSnapshot:
    """One deterministic snapshot with full inputs and visible decisions."""

    reference: CoordinatedPITReference
    calendar: CalendarDocument
    calendar_source_sha256: str
    knowledge_utc_ns: int
    universe_id: str
    document: dict[str, Any]
    digest: str

    @classmethod
    def create(
        cls,
        reference: CoordinatedPITReference,
        calendar: CalendarDocument,
        *,
        calendar_source_sha256: str,
        knowledge_utc_ns: int,
        universe_id: str,
        session_dates: Sequence[str],
    ) -> CoordinatedPITSnapshot:
        """Resolve every reference family at one shared knowledge instant."""
        if type(knowledge_utc_ns) is not int or knowledge_utc_ns <= 0:
            raise ValueError("coordinated knowledge time must be positive")
        if not isinstance(universe_id, str) or not universe_id.strip():
            raise ValueError("coordinated mode requires a universe")
        errors = validate_calendar(calendar)
        if errors:
            raise ValueError("invalid coordinated calendar: " + "; ".join(errors))
        if hashlib.sha256(_calendar_bytes(calendar)).hexdigest() != (
            calendar_source_sha256
        ):
            raise ValueError("calendar source digest differs from canonical bytes")
        dates = list(session_dates)
        if any(not isinstance(item, str) for item in dates):
            raise ValueError("coordinated session dates must be ISO strings")
        if not dates or dates != sorted(set(dates)):
            raise ValueError("coordinated session dates must be sorted and unique")
        knowledge_text = _knowledge_text(knowledge_utc_ns)
        results = []
        for session_date in dates:
            result = point_in_time_universe(
                session_date,
                knowledge_text,
                reference.status_history,
                calendar,
                reference.symbols,
                resolver=reference.resolver(knowledge_utc_ns),
                calendar_digest=calendar.digest,
                exchange=reference.exchange,
                segment=reference.segment,
            )
            if not result.artifact_qualified:
                raise ValueError("coordinated universe artifact is not qualified")
            if result.reasons:
                raise ValueError(
                    "coordinated universe rejected the session or aliases: "
                    + ", ".join(result.reasons)
                )
            resolutions = [
                resolution
                for resolution in result.symbol_resolution
                if resolution.reasons
            ]
            if resolutions:
                reasons = sorted(
                    {
                        reason
                        for resolution in resolutions
                        for reason in resolution.reasons
                    }
                )
                raise ValueError(
                    "canonical universe alias resolution failed: "
                    + ", ".join(reasons)
                )
            conflicts = sorted(
                {
                    reason
                    for decision in (*result.eligible, *result.ineligible)
                    for reason in decision.reasons
                    if reason
                    in {
                        CONFLICTING_STATUS,
                        INVALID_STATUS_EVENT,
                        STALE_STATUS_REVISION,
                    }
                }
            )
            if conflicts:
                raise ValueError(
                    "conflicting coordinated universe status: "
                    + ", ".join(conflicts)
                )
            cls._validate_memberships(
                reference,
                universe_id,
                session_date,
                result,
                knowledge_utc_ns,
            )
            results.append(_plain(result._asdict()))
        visible = sorted(
            (
                action
                for action in reference.reference_data.actions
                if action.recorded_at_ns <= knowledge_utc_ns
            ),
            key=lambda action: action.action_id,
        )
        cls._validate_action_conflicts(reference.reference_data, knowledge_utc_ns)
        instruments = []
        for instrument_id in sorted(
            {action.instrument_id for action in visible}
        ):
            heads = reference.reference_data.known_actions(
                instrument_id, known_at_ns=knowledge_utc_ns
            )
            instruments.append(
                {
                    "instrument_id": instrument_id,
                    "known_action_ids": [
                        action.action_id for action in heads
                    ],
                    "action_revision_lineage": [
                        action_id
                        for action in heads
                        for action_id in reference.reference_data.action_revision_lineage(
                            action, known_at_ns=knowledge_utc_ns
                        )
                    ],
                }
            )
        action_snapshot = {
            "visible_actions": [_model_dict(action) for action in visible],
            "instrument_decisions": instruments,
        }
        universe_material = [
            {
                "session_date": result["as_of_market_date"],
                "universe_digest": result["universe_digest"],
                "decision_digest": result["decision_digest"],
            }
            for result in results
        ]
        artifact = qualify_status_artifact(reference.status_history)
        body = {
            "schema_version": SNAPSHOT_SCHEMA,
            "reference_artifact": reference.document,
            "reference_artifact_sha256": reference.digest,
            "snapshot_knowledge_utc_ns": knowledge_utc_ns,
            "universe_id": universe_id,
            "exchange": reference.exchange,
            "segment": reference.segment,
            "calendar": _calendar_document(calendar),
            "calendar_digest": calendar.digest,
            "calendar_source_sha256": calendar_source_sha256,
            "universe_artifact_digest": artifact.artifact_digest,
            "universe_visible_digest": _digest(universe_material),
            "universe_decision_digest": _digest(
                [result["decision_digest"] for result in results]
            ),
            "universe_decisions": results,
            "corporate_action_snapshot": action_snapshot,
            "corporate_action_snapshot_digest": _digest(action_snapshot),
        }
        document = {**body, "coordinated_snapshot_sha256": _digest(body)}
        return cls(
            reference=reference,
            calendar=calendar,
            calendar_source_sha256=calendar_source_sha256,
            knowledge_utc_ns=knowledge_utc_ns,
            universe_id=universe_id,
            document=document,
            digest=document["coordinated_snapshot_sha256"],
        )

    @staticmethod
    def _validate_memberships(
        reference: CoordinatedPITReference,
        universe_id: str,
        session_date: str,
        result: Any,
        knowledge_utc_ns: int,
    ) -> None:
        for decision in result.eligible:
            membership = reference.reference_data.resolve_membership(
                universe_id,
                decision.canonical_instrument_id,
                valid_on=date.fromisoformat(session_date),
                known_at_ns=knowledge_utc_ns,
            )
            if membership is None:
                raise ValueError("eligible universe decision lacks exact membership")
            expected_to = (
                None
                if membership.valid_to is None
                else (membership.valid_to + timedelta(days=1)).isoformat()
            )
            status = [
                item
                for item in reference.status_history[
                    decision.canonical_instrument_id
                ]
                if item.status_event_id == decision.status_event_id
                and item.revision == decision.revision
                and item.source_digest == decision.source_digest
            ]
            if len(status) != 1:
                raise ValueError("universe governing status is not unique")
            if (
                membership.source_sha256 != decision.source_digest
                or membership.valid_from.isoformat() != status[0].effective_from
                or expected_to != status[0].effective_to
            ):
                raise ValueError(
                    "rich universe decision conflicts with exact membership"
                )

    @staticmethod
    def _validate_action_conflicts(
        reference_data: PITReferenceData, knowledge_utc_ns: int
    ) -> None:
        heads = [
            action
            for instrument_id in {
                item.instrument_id for item in reference_data.actions
            }
            for action in reference_data.known_actions(
                instrument_id, known_at_ns=knowledge_utc_ns
            )
        ]
        groups: dict[tuple[str, date, str], list[str]] = {}
        for action in heads:
            key = (action.instrument_id, action.effective_date, action.kind)
            groups.setdefault(key, []).append(action.action_id)
        if any(len(identifiers) > 1 for identifiers in groups.values()):
            raise ValueError("conflicting corporate-action chain heads")

    @classmethod
    def from_dict(cls, document: object) -> CoordinatedPITSnapshot:
        """Rebuild every decision and reject a substituted snapshot document."""
        if not isinstance(document, Mapping) or set(document) != _SNAPSHOT_FIELDS:
            raise ValueError("coordinated snapshot has an invalid shape")
        reference = CoordinatedPITReference.from_dict(
            document["reference_artifact"]
        )
        try:
            calendar = parse_calendar(canonical_bytes(document["calendar"]))
        except (TypeError, ValueError) as exc:
            raise ValueError("coordinated snapshot calendar is invalid") from exc
        decisions = document["universe_decisions"]
        if not isinstance(decisions, list):
            raise ValueError("coordinated universe decisions must be an array")
        dates = [
            item.get("as_of_market_date")
            for item in decisions
            if isinstance(item, Mapping)
        ]
        if len(dates) != len(decisions) or any(
            not isinstance(item, str) for item in dates
        ):
            raise ValueError("coordinated universe decisions are malformed")
        knowledge = document["snapshot_knowledge_utc_ns"]
        universe_id = document["universe_id"]
        if type(knowledge) is not int or not isinstance(universe_id, str):
            raise ValueError("coordinated snapshot knowledge or universe is invalid")
        rebuilt = cls.create(
            reference,
            calendar,
            calendar_source_sha256=document["calendar_source_sha256"],
            knowledge_utc_ns=knowledge,
            universe_id=universe_id,
            session_dates=dates,
        )
        if dict(document) != rebuilt.document:
            raise ValueError("coordinated snapshot reconstruction mismatch")
        return rebuilt

    def as_bytes(self) -> bytes:
        """Return the exact manifest-listed reconstruction artifact bytes."""
        return canonical_bytes(self.document) + b"\n"

    @property
    def reference_artifact_sha256(self) -> str:
        return self.document["reference_artifact_sha256"]

    @property
    def calendar_digest(self) -> str:
        return self.document["calendar_digest"]

    @property
    def universe_artifact_digest(self) -> str:
        return self.document["universe_artifact_digest"]

    @property
    def universe_visible_digest(self) -> str:
        return self.document["universe_visible_digest"]

    @property
    def universe_decision_digest(self) -> str:
        return self.document["universe_decision_digest"]

    @property
    def corporate_action_snapshot_digest(self) -> str:
        return self.document["corporate_action_snapshot_digest"]

    @property
    def visible_action_count(self) -> int:
        return len(self.document["corporate_action_snapshot"]["visible_actions"])

    def universe_for(self, session_date: str) -> dict[str, Any]:
        """Return one rich per-session decision or fail closed."""
        for result in self.document["universe_decisions"]:
            if result["as_of_market_date"] == session_date:
                return result
        raise ValueError("session was not observed by the coordinated universe")

    def eligible_decision(
        self, session_date: str, instrument_id: str
    ) -> dict[str, Any]:
        """Require one eligible rich decision for a canonical instrument."""
        result = self.universe_for(session_date)
        matches = [
            item
            for item in result["eligible"]
            if item["canonical_instrument_id"] == instrument_id
        ]
        if len(matches) != 1:
            raise ValueError("instrument is not eligible in coordinated universe")
        return matches[0]

    def identity_fields(self) -> dict[str, Any]:
        """Return the shared fields embedded in config, rows and manifests."""
        return {
            "reference_artifact_sha256": self.reference_artifact_sha256,
            "coordinated_snapshot_sha256": self.digest,
            "snapshot_knowledge_utc_ns": self.knowledge_utc_ns,
            "calendar_digest": self.calendar_digest,
            "calendar_source_sha256": self.calendar_source_sha256,
            "universe_artifact_digest": self.universe_artifact_digest,
            "universe_visible_digest": self.universe_visible_digest,
            "universe_decision_digest": self.universe_decision_digest,
            "corporate_action_snapshot_digest": (
                self.corporate_action_snapshot_digest
            ),
        }

    def corporate_action_sidecar_binding(self) -> dict[str, Any]:
        """Reuse the v2 sidecar shape with the exact-action snapshot authority."""
        return {
            "event_count": self.visible_action_count,
            "ledger_digest": self.corporate_action_snapshot_digest,
            "source_sha256": self.reference_artifact_sha256,
        }


def read_coordinated_snapshot(payload: bytes) -> CoordinatedPITSnapshot:
    """Decode canonical snapshot bytes and reconstruct all visible decisions."""
    try:
        document = strict_json_loads(payload)
    except ValidationError as exc:
        raise ValueError("coordinated snapshot is malformed") from exc
    snapshot = CoordinatedPITSnapshot.from_dict(document)
    if payload != snapshot.as_bytes():
        raise ValueError("coordinated snapshot is not canonical artifact bytes")
    return snapshot
