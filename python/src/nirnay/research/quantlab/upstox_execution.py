"""Strict, transport-injectable Upstox order execution and reconciliation.

This module implements the documented HTTP contract; it does not certify a
provider connection or enable the repository's live OMS dispatcher. Callers
must still supply independently verified instrument identity, current preflight
facts, and their own durable outbox/authorization controls. In particular, an
``AmbiguousBrokerOutcome`` must be reconciled before any new write is attempted.

No SDK is used. Responses are size-bounded, decoded with the repository's
strict JSON decoder, and all JSON fractional numbers become ``Decimal``.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Protocol
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from ...contracts.canonical_json import strict_json_loads
from ...instrument_identity import (
    IdentityError,
    RegistryRevision,
    ResolutionProof,
    resolve_provider_instrument,
    validate_revision,
    verify_resolution_proof,
)
from .broker_rate_limit import WriteRateAuthority
from .live_auth import (
    DispatchAuthorization,
    order_contract_sha256,
    verify_dispatch_authorization,
)
from .market import canonical_bytes
from .oms import BrokerOrderIntent

WRITE_BASE_URL = "https://api-hft.upstox.com"
READ_BASE_URL = "https://api.upstox.com"
DEFAULT_MAX_RESPONSE_BYTES = 1_048_576
_MAX_INT64 = (1 << 63) - 1


@dataclass(frozen=True, slots=True)
class RateLimit:
    """A maximum request count in one rolling window, expressed in seconds."""

    maximum: int
    window_seconds: float

    def __post_init__(self) -> None:
        if type(self.maximum) is not int or self.maximum <= 0:
            raise ValueError("rate-limit maximum must be a positive integer")
        if (
            isinstance(self.window_seconds, bool)
            or not isinstance(self.window_seconds, (int, float))
            or not math.isfinite(self.window_seconds)
            or self.window_seconds <= 0
        ):
            raise ValueError("rate-limit window must be positive and finite")


WRITE_RATE_LIMITS = (
    RateLimit(10, 1.0),
    RateLimit(500, 60.0),
    RateLimit(2_000, 1_800.0),
)
READ_RATE_LIMITS = (
    RateLimit(50, 1.0),
    RateLimit(500, 60.0),
    RateLimit(2_000, 1_800.0),
)


class RollingWindowRateLimiter:
    """Thread-safe proactive limiter; one instance may be shared by clients.

    The clock and sleeper are injectable for deterministic tests. Sleeping is
    serialized with reservation so concurrent callers cannot oversubscribe a
    window while another caller is waiting.
    """

    def __init__(
        self,
        limits: tuple[RateLimit, ...],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not limits:
            raise ValueError("at least one rolling rate limit is required")
        self._limits = tuple(sorted(limits, key=lambda item: item.window_seconds))
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = threading.Lock()
        self._events: deque[float] = deque()
        self._last_now = float("-inf")

    def _now(self) -> float:
        value = self._monotonic()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RuntimeError("monotonic clock must return a finite number")
        result = float(value)
        if not math.isfinite(result) or result < self._last_now:
            raise RuntimeError("monotonic clock returned an invalid or regressing value")
        self._last_now = result
        return result

    def acquire(self) -> None:
        with self._lock:
            while True:
                now = self._now()
                longest_window = self._limits[-1].window_seconds
                while self._events and self._events[0] <= now - longest_window:
                    self._events.popleft()
                waits: list[float] = []
                for limit in self._limits:
                    cutoff = now - limit.window_seconds
                    count = sum(event > cutoff for event in self._events)
                    if count < limit.maximum:
                        continue
                    in_window = [event for event in self._events if event > cutoff]
                    waits.append(in_window[0] + limit.window_seconds - now)
                if not waits:
                    self._events.append(now)
                    return
                delay = max(waits)
                if not math.isfinite(delay) or delay <= 0:
                    delay = 1e-9
                before_sleep = now
                self._sleep(delay)
                if self._now() <= before_sleep:
                    raise RuntimeError("sleeper did not advance the monotonic clock")


class UpstoxExecutionError(RuntimeError):
    """Base error with a stable, non-secret machine-readable reason."""

    def __init__(
        self,
        operation: str,
        reason_code: str,
        *,
        status_code: int | None = None,
    ) -> None:
        self.operation = operation
        self.reason_code = reason_code
        self.status_code = status_code
        super().__init__(f"Upstox {operation} failed: {reason_code}")


class DefinitiveBrokerRejection(UpstoxExecutionError):
    """The command was rejected; safe for ``record_definitive_rejection``."""

    safe_for_definitive_rejection = True
    requires_reconciliation = False

    def __init__(
        self,
        operation: str,
        broker_reason_code: str,
        *,
        status_code: int | None = None,
    ) -> None:
        self.broker_reason_code = broker_reason_code
        super().__init__(operation, broker_reason_code, status_code=status_code)


class AmbiguousBrokerOutcome(UpstoxExecutionError):
    """A write may have escaped; callers must use ``mark_unknown``/reconcile."""

    safe_for_definitive_rejection = False
    requires_reconciliation = True


class PreflightDenied(DefinitiveBrokerRejection):
    """A local or broker-read safety gate denied a command before its write."""

    def __init__(self, operation: str, denials: tuple[str, ...]) -> None:
        if not denials:
            raise ValueError("preflight denial requires at least one reason")
        self.denials = denials
        super().__init__(operation, "preflight_" + "_".join(denials))


class UpstoxReadError(UpstoxExecutionError):
    """A read failed or returned an untrusted/malformed snapshot."""

    def __init__(
        self,
        operation: str,
        reason_code: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        self.retryable = retryable
        super().__init__(operation, reason_code, status_code=status_code)


class ReconciliationError(UpstoxReadError):
    """Provider history/trades are duplicated, inconsistent, or overfilled."""


@dataclass(frozen=True, slots=True)
class VerifiedInstrumentResolution:
    """A registry-proof-backed binding; construction alone grants no trust."""

    proof: ResolutionProof
    tick_size: Decimal
    lot_size: Decimal
    registry_revision: RegistryRevision = field(repr=False, compare=False)

    @property
    def canonical_instrument_id(self) -> str:
        return self.proof.canonical_instrument_id

    @property
    def instrument_id(self) -> str:
        return self.proof.canonical_instrument_id

    @property
    def provider_token(self) -> str:
        return self.proof.provider_instrument_id

    @property
    def market_date(self) -> date:
        return date.fromisoformat(self.proof.market_date)

    @property
    def known_at_ns(self) -> int:
        return self.proof.known_at_utc_ns

    @property
    def venue(self) -> str:
        return self.proof.exchange

    @property
    def listing_id(self) -> str:
        return self.proof.listing_id


class RegistryInstrumentResolver:
    """Resolve canonical IDs only through one immutable trusted registry revision."""

    def __init__(self, revision: RegistryRevision) -> None:
        validate_revision(revision)
        self._revision = revision

    @property
    def revision(self) -> RegistryRevision:
        return self._revision

    def resolve(
        self,
        canonical_instrument_id: str,
        *,
        market_date: date,
        known_at_ns: int,
    ) -> VerifiedInstrumentResolution:
        if not isinstance(canonical_instrument_id, str) or not canonical_instrument_id:
            raise IdentityError("canonical instrument ID is required")
        if type(market_date) is not date:
            raise IdentityError("market_date must be a date")
        candidate_tokens: set[str] = set()
        listings = {
            row.payload.get("listing_id"): row
            for row in self._revision.records
            if row.record_kind == "LISTING"
        }
        for row in self._revision.records:
            if row.record_kind != "PROVIDER_MAPPING":
                continue
            if row.payload.get("provider") != "upstox":
                continue
            listing = listings.get(row.payload.get("listing_id"))
            if listing is not None and listing.payload.get(
                "canonical_instrument_id"
            ) == canonical_instrument_id:
                token = row.payload.get("provider_instrument_id")
                if not isinstance(token, str):
                    raise IdentityError("provider mapping token is invalid")
                candidate_tokens.add(token)
        proofs = [
            resolve_provider_instrument(
                self._revision,
                "upstox",
                token,
                market_date.isoformat(),
                known_at_ns,
            )
            for token in sorted(candidate_tokens)
        ]
        if len(proofs) != 1 or proofs[0].canonical_instrument_id != canonical_instrument_id:
            raise IdentityError("exactly one active Upstox mapping is required")
        proof = proofs[0]
        definitions = [
            row
            for row in self._revision.records
            if row.record_kind == "INSTRUMENT_DEFINITION"
            and row.family_id == canonical_instrument_id
            and row.payload.get("identity_definition_digest")
            == proof.identity_definition_digest
        ]
        if len(definitions) != 1:
            raise IdentityError("resolved instrument definition is not unique")
        fields = definitions[0].payload.get("fields")
        if not isinstance(fields, Mapping):
            raise IdentityError("resolved instrument definition fields are invalid")
        try:
            tick_size = Decimal(fields["tick_size"])
            lot_size = Decimal(fields["lot_size"])
        except (KeyError, InvalidOperation, TypeError) as exc:
            raise IdentityError("executable definition requires tick_size and lot_size") from exc
        if (
            not tick_size.is_finite()
            or tick_size <= 0
            or not lot_size.is_finite()
            or lot_size <= 0
            or lot_size != lot_size.to_integral_value()
        ):
            raise IdentityError("resolved tick/lot constraints are invalid")
        resolution = VerifiedInstrumentResolution(
            proof=proof,
            tick_size=tick_size,
            lot_size=lot_size,
            registry_revision=self._revision,
        )
        verify_resolution_proof(resolution.proof, self._revision)
        return resolution


@dataclass(frozen=True, slots=True)
class ProfileSnapshot:
    user_id: str
    is_active: bool
    exchanges: frozenset[str]
    products: frozenset[str]
    order_types: frozenset[str]


@dataclass(frozen=True, slots=True)
class KillSwitchSegment:
    segment: str
    segment_status: str
    kill_switch_enabled: bool


@dataclass(frozen=True, slots=True)
class KillSwitchSnapshot:
    segments: tuple[KillSwitchSegment, ...]

    def segment(self, name: str) -> KillSwitchSegment | None:
        return next((item for item in self.segments if item.segment == name), None)


@dataclass(frozen=True, slots=True)
class StaticIpSnapshot:
    primary_ip: str
    secondary_ip: str | None
    registered_ips: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NetworkEgressEvidence:
    source_ip: str
    evidence_id: str
    observed_at_ns: int
    expires_at_ns: int


class NetworkEgressAuthority(Protocol):
    """Deployment control that observes the actual approved egress identity."""

    def current_evidence(self, *, now_ns: int) -> NetworkEgressEvidence: ...


@dataclass(frozen=True, slots=True)
class TradingSessionEvidence:
    market_date: date
    session_id: str
    calendar_revision: str
    status: str
    valid_from_ns: int
    valid_to_ns: int


class TradingSessionAuthority(Protocol):
    """Verified exchange-calendar boundary; provider status alone is insufficient."""

    def current_session(self, *, now_ns: int) -> TradingSessionEvidence: ...


@dataclass(frozen=True, slots=True)
class MarketStatusSnapshot:
    exchange: str
    status: str
    last_updated_ms: int
    cas_status: str | None
    cas_last_updated_ms: int | None


@dataclass(frozen=True, slots=True)
class SubmitPreflightSnapshot:
    profile: ProfileSnapshot
    kill_switch: KillSwitchSnapshot
    static_ips: StaticIpSnapshot
    market_status: MarketStatusSnapshot
    egress: NetworkEgressEvidence
    session: TradingSessionEvidence


@dataclass(frozen=True, slots=True)
class CancelPreflightSnapshot:
    profile: ProfileSnapshot
    static_ips: StaticIpSnapshot
    egress: NetworkEgressEvidence


@dataclass(frozen=True, slots=True)
class CancelAcknowledgement:
    """Broker acceptance of a cancel request, not terminal cancellation."""

    order_id: str


_PREPARED_ORDER_CAPABILITY = object()


@dataclass(frozen=True, slots=True)
class PreparedUpstoxOrder:
    intent: BrokerOrderIntent
    resolution: VerifiedInstrumentResolution
    preflight: SubmitPreflightSnapshot
    request_body: dict[str, Any] = field(repr=False)
    encoded_body: bytes = field(repr=False)
    prepared_at_ns: int = 0
    _capability: object = None

    @property
    def request_sha256(self) -> str:
        return hashlib.sha256(self.encoded_body).hexdigest()

    def dispatch_context(self) -> dict[str, Any]:
        proof = self.resolution.proof
        session = self.preflight.session
        egress = self.preflight.egress
        return {
            "schema_version": 1,
            "request_sha256": self.request_sha256,
            "resolution_proof": proof.as_dict(),
            "tick_size": format(self.resolution.tick_size, "f"),
            "lot_size": format(self.resolution.lot_size, "f"),
            "session": {
                "market_date": session.market_date.isoformat(),
                "session_id": session.session_id,
                "calendar_revision": session.calendar_revision,
                "status": session.status,
                "valid_from_ns": session.valid_from_ns,
                "valid_to_ns": session.valid_to_ns,
            },
            "egress": {
                "source_ip": egress.source_ip,
                "evidence_id": egress.evidence_id,
                "observed_at_ns": egress.observed_at_ns,
                "expires_at_ns": egress.expires_at_ns,
            },
        }


@dataclass(frozen=True, slots=True)
class OrderSnapshot:
    order_id: str
    provider_status: str
    oms_status: str
    quantity: int
    filled_quantity: int
    pending_quantity: int
    cancelled_quantity: int
    average_price: Decimal | None
    price: Decimal | None
    trigger_price: Decimal | None
    instrument_token: str | None
    transaction_type: str | None
    order_type: str | None
    product: str | None
    validity: str | None
    tag: str | None
    exchange: str | None
    exchange_order_id: str | None
    order_timestamp: str | None
    exchange_timestamp: str | None
    is_amo: bool | None
    trading_symbol: str | None
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class OrderBookSnapshot:
    orders: tuple[OrderSnapshot, ...]


@dataclass(frozen=True, slots=True)
class OrderHistoryEvent:
    event_id: str
    sequence: int
    order: OrderSnapshot
    raw_sha256: str


@dataclass(frozen=True, slots=True)
class OrderHistorySnapshot:
    order_id: str
    events: tuple[OrderHistoryEvent, ...]


@dataclass(frozen=True, slots=True)
class TaggedOrderHistorySnapshot:
    tag: str
    orders: tuple[OrderHistorySnapshot, ...]


@dataclass(frozen=True, slots=True)
class TradeSnapshot:
    event_id: str
    trade_id: str
    order_id: str
    quantity: int
    price: Decimal
    transaction_type: str | None
    instrument_token: str | None
    exchange_timestamp: str | int | None
    exchange: str | None
    exchange_order_id: str | None
    product: str | None
    order_type: str | None
    order_timestamp: str | None
    trading_symbol: str | None
    raw_sha256: str
    raw: dict[str, Any]

    @property
    def trade_timestamp(self) -> str | int | None:
        """Compatibility name for the provider's exchange_timestamp field."""
        return self.exchange_timestamp


@dataclass(frozen=True, slots=True)
class OrderTradesSnapshot:
    order_id: str
    trades: tuple[TradeSnapshot, ...]


@dataclass(frozen=True, slots=True)
class ReconciliationSnapshot:
    """Cumulative order state plus only actual provider-reported trades."""

    order_id: str
    oms_status: str
    latest_order: OrderSnapshot
    history: tuple[OrderHistoryEvent, ...]
    trades: tuple[TradeSnapshot, ...]
    traded_quantity: int
    consistent: bool
    unresolved_reasons: tuple[str, ...]


class _PayloadError(ValueError):
    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


class _ResponseError(ValueError):
    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _PayloadError("expected_object")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise _PayloadError("expected_array")
    return value


def _string(value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise _PayloadError("expected_nonempty_string")
    if "\r" in value or "\n" in value:
        raise _PayloadError("control_character_in_string")
    return value


def _identifier(value: Any) -> str:
    text = _string(value)
    if len(text) > 256 or text != text.strip() or any(c.isspace() for c in text):
        raise _PayloadError("invalid_identifier")
    return text


def _optional_string(value: Any) -> str | None:
    return None if value is None else _string(value)


def _boolean(value: Any) -> bool:
    if type(value) is not bool:
        raise _PayloadError("expected_boolean")
    return value


def _optional_boolean(value: Any) -> bool | None:
    return None if value is None else _boolean(value)


def _optional_timestamp(value: Any) -> str | int | None:
    if value is None:
        return None
    if type(value) is int:
        if value <= 0:
            raise _PayloadError("invalid_timestamp")
        return value
    return _string(value)


def _trade_timestamp_ns(value: str | int) -> int:
    if type(value) is int:
        # Provider numeric timestamps are milliseconds since the Unix epoch.
        return value * 1_000_000
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        for pattern in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(value, pattern)
                break
            except ValueError:
                continue
    if parsed is None:
        raise _PayloadError("invalid_trade_timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    delta = parsed.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (
        (delta.days * 86_400 + delta.seconds) * 1_000_000_000
        + delta.microseconds * 1_000
    )


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        raise _PayloadError("expected_json_number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise _PayloadError("invalid_decimal") from exc
    if not result.is_finite():
        raise _PayloadError("nonfinite_decimal")
    return result


def _integer(value: Any) -> int:
    number = _decimal(value)
    integral = number.to_integral_value()
    if number != integral or abs(number) > _MAX_INT64:
        raise _PayloadError("expected_exact_integer")
    return int(integral)


def _nonnegative_integer(value: Any) -> int:
    result = _integer(value)
    if result < 0:
        raise _PayloadError("negative_quantity")
    return result


def _positive_integer(value: Any) -> int:
    result = _integer(value)
    if result <= 0:
        raise _PayloadError("nonpositive_quantity")
    return result


def _string_set(value: Any) -> frozenset[str]:
    values = _array(value)
    parsed = [_string(item) for item in values]
    if len(parsed) != len(set(parsed)):
        raise _PayloadError("duplicate_entitlement")
    return frozenset(parsed)


def _typed_digest_value(value: Any) -> Any:
    # Keep JSON strings and numeric Decimal values distinct in content hashes.
    if isinstance(value, Decimal):
        return {"$decimal": format(value, "f")}
    if isinstance(value, dict):
        return {key: _typed_digest_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_typed_digest_value(child) for child in value]
    return value


def _raw_digest(record: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(_typed_digest_value(dict(record)))).hexdigest()


def _event_id(kind: str, order_id: str, digest: str) -> str:
    return f"upstox:{kind}:{order_id}:{digest}"


_WORKING_STATUSES = frozenset(
    {
        "open",
        "trigger pending",
        "validation pending",
        "put order req received",
        "open pending",
        "modify pending",
        "modified",
        "modify validation pending",
        "not modified",
        "after market order req received",
        "amo req received",
    }
)
_CANCEL_PENDING_STATUSES = frozenset({"cancel pending", "cancellation pending"})


def _map_oms_status(status: str, filled: int, quantity: int) -> str:
    normalized = status.strip().lower()
    if normalized == "complete":
        if filled != quantity:
            raise _PayloadError("complete_order_quantity_mismatch")
        mapped = "FILLED"
    elif normalized in _WORKING_STATUSES:
        mapped = "PARTIALLY_FILLED" if filled else "WORKING"
    elif normalized == "partially filled":
        if not 0 < filled < quantity:
            raise _PayloadError("partial_fill_quantity_mismatch")
        mapped = "PARTIALLY_FILLED"
    elif normalized in _CANCEL_PENDING_STATUSES:
        if filled >= quantity:
            raise _PayloadError("cancel_pending_order_is_filled")
        mapped = "CANCEL_PENDING"
    elif normalized == "cancelled":
        mapped = "CANCELLED"
    elif normalized == "rejected":
        if filled:
            raise _PayloadError("rejected_order_has_executions")
        mapped = "REJECTED"
    elif normalized == "expired":
        mapped = "EXPIRED"
    else:
        # Future provider appendix values remain explicit UNKNOWN, never WORKING.
        mapped = "UNKNOWN"
    if filled == quantity and mapped not in {"FILLED", "UNKNOWN"}:
        # The documented history includes this transient state immediately before
        # ``complete``. It is unresolved evidence, not a fill to invent or reject.
        return "UNKNOWN"
    return mapped


def _parse_order(value: Any) -> OrderSnapshot:
    record = _object(value)
    order_id = _identifier(record.get("order_id"))
    provider_status = _string(record.get("status"))
    quantity = _positive_integer(record.get("quantity"))
    filled = _nonnegative_integer(record.get("filled_quantity"))
    cancelled = _nonnegative_integer(record.get("cancelled_quantity", 0))
    pending_value = record.get("pending_quantity")
    pending = (
        quantity - filled - cancelled
        if pending_value is None
        else _nonnegative_integer(pending_value)
    )
    if (
        filled > quantity
        or cancelled > quantity
        or pending < 0
        or filled + pending + cancelled != quantity
    ):
        raise _PayloadError("order_quantity_math_invalid")
    average_value = record.get("average_price")
    average = Decimal(0) if average_value is None else _decimal(average_value)
    if average < 0:
        raise _PayloadError("negative_average_price")
    oms_status = _map_oms_status(provider_status, filled, quantity)
    if oms_status == "FILLED" and average <= 0:
        raise _PayloadError("filled_order_missing_average_price")
    average_price = average if average > 0 else None
    price = None if record.get("price") is None else _decimal(record["price"])
    trigger = (
        None
        if record.get("trigger_price") is None
        else _decimal(record["trigger_price"])
    )
    if (price is not None and price < 0) or (trigger is not None and trigger < 0):
        raise _PayloadError("negative_order_price")
    return OrderSnapshot(
        order_id=order_id,
        provider_status=provider_status,
        oms_status=oms_status,
        quantity=quantity,
        filled_quantity=filled,
        pending_quantity=pending,
        cancelled_quantity=cancelled,
        average_price=average_price,
        price=price,
        trigger_price=trigger,
        instrument_token=_string(record.get("instrument_token")),
        transaction_type=_string(record.get("transaction_type")),
        order_type=_string(record.get("order_type")),
        product=_string(record.get("product")),
        validity=_string(record.get("validity")),
        tag=_optional_string(record.get("tag")),
        exchange=_string(record.get("exchange")),
        exchange_order_id=_optional_string(record.get("exchange_order_id")),
        order_timestamp=_string(record.get("order_timestamp")),
        exchange_timestamp=_optional_string(record.get("exchange_timestamp")),
        is_amo=_boolean(record.get("is_amo")),
        trading_symbol=_string(
            record.get("trading_symbol", record.get("tradingsymbol"))
        ),
        raw=dict(record),
    )


def _parse_trade(value: Any) -> TradeSnapshot:
    record = _object(value)
    order_id = _identifier(record.get("order_id"))
    trade_id = _identifier(record.get("trade_id"))
    quantity = _positive_integer(record.get("quantity"))
    price = _decimal(record.get("average_price"))
    if price <= 0:
        raise _PayloadError("trade_price_must_be_positive")
    timestamp = _optional_timestamp(record.get("exchange_timestamp"))
    if timestamp is None:
        raise _PayloadError("trade_exchange_timestamp_missing")
    _trade_timestamp_ns(timestamp)
    digest = _raw_digest(record)
    return TradeSnapshot(
        event_id=_event_id("trade", order_id, digest),
        trade_id=trade_id,
        order_id=order_id,
        quantity=quantity,
        price=price,
        transaction_type=_string(record.get("transaction_type")),
        instrument_token=_string(record.get("instrument_token")),
        exchange_timestamp=timestamp,
        exchange=_string(record.get("exchange")),
        exchange_order_id=_string(record.get("exchange_order_id")),
        product=_string(record.get("product")),
        order_type=_string(record.get("order_type")),
        order_timestamp=_string(record.get("order_timestamp")),
        trading_symbol=_string(
            record.get("trading_symbol", record.get("tradingsymbol"))
        ),
        raw_sha256=digest,
        raw=dict(record),
    )


def _parse_history_records(
    value: Any,
    *,
    expected_order_id: str | None = None,
    expected_tag: str | None = None,
) -> tuple[OrderHistorySnapshot, ...]:
    grouped: dict[str, list[OrderHistoryEvent]] = {}
    event_ids: set[str] = set()
    for item in _array(value):
        snapshot = _parse_order(item)
        if expected_order_id is not None and snapshot.order_id != expected_order_id:
            raise _PayloadError("order_id_mismatch")
        if expected_tag is not None and snapshot.tag != expected_tag:
            raise _PayloadError("order_tag_mismatch")
        digest = _raw_digest(snapshot.raw)
        event_id = _event_id("order", snapshot.order_id, digest)
        if event_id in event_ids:
            raise _PayloadError("duplicate_order_history_event")
        event_ids.add(event_id)
        events = grouped.setdefault(snapshot.order_id, [])
        events.append(
            OrderHistoryEvent(
                event_id=event_id,
                sequence=len(events) + 1,
                order=snapshot,
                raw_sha256=digest,
            )
        )
    return tuple(
        OrderHistorySnapshot(order_id=order_id, events=tuple(events))
        for order_id, events in grouped.items()
    )


def _safe_provider_reason(raw: bytes) -> str | None:
    """Extract only a constrained error code; never copy provider messages."""

    try:
        payload = strict_json_loads(raw, parse_float=Decimal)
        errors = payload.get("errors") if isinstance(payload, dict) else None
        first = errors[0] if isinstance(errors, list) and errors else None
        if not isinstance(first, dict):
            return None
        code = first.get("errorCode", first.get("error_code"))
        # Upstox codes have a constrained UDAPI namespace. Refusing arbitrary
        # provider strings also prevents a reflected credential becoming part
        # of a local exception or durable rejection reason.
        if not isinstance(code, str) or not 6 <= len(code) <= 64:
            return None
        if not code.startswith("UDAPI") or any(
            character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-"
            for character in code
        ):
            return None
        return code
    except Exception:
        return None


def upstox_order_contract_sha256(
    intent: BrokerOrderIntent, *, account_id: str
) -> str:
    limit_price_paise: int | None = None
    if intent.order_type == "limit":
        if not isinstance(intent.limit_price, Decimal):
            raise DefinitiveBrokerRejection("submit", "invalid_limit_price")
        scaled = intent.limit_price * 100
        if scaled != scaled.to_integral_value():
            raise DefinitiveBrokerRejection("submit", "sub_paise_limit_price")
        limit_price_paise = int(scaled)
    return order_contract_sha256(
        client_order_id=intent.client_order_id,
        account=account_id,
        instrument_id=intent.instrument_id,
        venue=intent.venue,
        side=intent.side,
        order_type=intent.order_type,
        product=intent.product,
        quantity=intent.quantity,
        limit_price_paise=limit_price_paise,
        currency="INR",
        time_in_force=intent.time_in_force,
    )


def _encode_order_body(body: dict[str, Any]) -> bytes:
    """Encode Decimal values directly as JSON numeric tokens, never via float."""

    members: list[str] = []
    for key, value in body.items():
        encoded_key = json.dumps(key, ensure_ascii=False)
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError("non-finite Decimal cannot be encoded")
            encoded_value = format(value, "f")
        else:
            encoded_value = json.dumps(
                value,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
        members.append(f"{encoded_key}:{encoded_value}")
    return ("{" + ",".join(members) + "}").encode("utf-8")


class UpstoxExecutionClient:
    """Synchronous Upstox v3 writes and v2 reads with fail-closed outcomes.

    ``transport`` creates two strict internal ``httpx.Client`` objects sharing
    that transport. Alternatively, a fully configured ``client`` may be injected
    (and remains caller-owned). Neither option permits automatic write retries.
    """

    broker_id = "upstox"

    @property
    def account_id(self) -> str:
        assert self._account_id is not None
        return self._account_id

    @property
    def instrument_resolver(self) -> RegistryInstrumentResolver:
        return self._instrument_resolver

    capabilities = {
        "venues": frozenset({"NSE"}),
        "products": frozenset({"D", "I"}),
        "time_in_force": frozenset({"DAY", "IOC"}),
        "slicing": False,
        "amo": False,
        "stop_orders": False,
        "live_enable_claim": False,
    }

    def __init__(
        self,
        *,
        token_provider: Callable[[], str],
        instrument_resolver: RegistryInstrumentResolver,
        account_id: str | None = None,
        write_environment: str = "disabled",
        egress_authority: NetworkEgressAuthority | None = None,
        session_authority: TradingSessionAuthority | None = None,
        algo_name: str | None = None,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        timeout: httpx.Timeout | float | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        market_protection: int = -1,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        write_limiter: WriteRateAuthority | None = None,
        read_limiter: RollingWindowRateLimiter | None = None,
    ) -> None:
        if not callable(token_provider):
            raise ValueError("token_provider must be a callable secret provider")
        if not isinstance(account_id, str) or not account_id.strip() or len(account_id) > 256:
            raise ValueError("account_id is required for the bound order contract")
        if write_environment not in {"disabled", "offline-mock"}:
            raise ValueError("external broker writes are not qualified in this build")
        if write_environment == "offline-mock" and (
            client is not None or not isinstance(transport, httpx.MockTransport)
        ):
            raise ValueError("offline-mock writes require an explicit httpx.MockTransport")
        if not isinstance(instrument_resolver, RegistryInstrumentResolver):
            raise ValueError("instrument_resolver must be a trusted registry resolver")
        if not callable(getattr(egress_authority, "current_evidence", None)):
            raise ValueError("a deployment network-egress authority is required")
        if not callable(getattr(session_authority, "current_session", None)):
            raise ValueError("a verified trading-session authority is required")
        if algo_name is not None and (
            not isinstance(algo_name, str)
            or not algo_name.strip()
            or len(algo_name) > 128
            or algo_name != algo_name.strip()
            or any(character in algo_name for character in "\r\n")
        ):
            raise ValueError("configured X-Algo-Name is invalid")
        if client is not None and transport is not None:
            raise ValueError("inject either client or transport, not both")
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= 16_777_216:
            raise ValueError("max_response_bytes must be between 1 and 16 MiB")
        if (
            type(market_protection) is not int
            or market_protection < -1
            or market_protection > 25
        ):
            raise ValueError("market_protection must be -1, 0, or an explicit 1..25 setting")
        self._token_provider = token_provider
        self._account_id = account_id
        self._write_environment = write_environment
        self._instrument_resolver = instrument_resolver
        self._egress_authority = egress_authority
        self._session_authority = session_authority
        self._algo_name = algo_name
        self._max_response_bytes = max_response_bytes
        self._market_protection = market_protection
        self._timeout = timeout or httpx.Timeout(10.0, connect=5.0, pool=5.0)
        if write_limiter is None or not callable(
            getattr(write_limiter, "acquire", None)
        ):
            raise ValueError("a shared account-scoped write limiter is required")
        self._write_limiter = write_limiter
        self._read_limiter = read_limiter or RollingWindowRateLimiter(
            READ_RATE_LIMITS, monotonic=monotonic, sleep=sleep
        )
        self._owned_clients: tuple[httpx.Client, ...] = ()
        if client is not None:
            self._write_client = self._read_client = client
        else:
            common = {
                "transport": transport,
                "timeout": self._timeout,
                "verify": True,
                "trust_env": False,
                "follow_redirects": False,
                "http2": False,
            }
            self._write_client = httpx.Client(**common)
            self._read_client = httpx.Client(**common)
            self._owned_clients = (self._write_client, self._read_client)

    def __enter__(self) -> UpstoxExecutionClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        for client in dict.fromkeys(self._owned_clients):
            client.close()

    def _token(self, operation: str, *, write: bool) -> str:
        try:
            token = self._token_provider()
        except Exception:
            self._raise_transport(operation, "token_provider_failed", write=write)
        if (
            not isinstance(token, str)
            or not token.strip()
            or len(token) > 16_384
            or any(character in token for character in "\r\n")
        ):
            self._raise_transport(operation, "invalid_access_token", write=write)
        return token

    @staticmethod
    def _raise_transport(operation: str, reason: str, *, write: bool) -> None:
        if write:
            raise AmbiguousBrokerOutcome(operation, reason) from None
        retryable = reason not in {"token_provider_failed", "invalid_access_token"}
        raise UpstoxReadError(operation, reason, retryable=retryable) from None

    def _perform(
        self,
        method: str,
        url: str,
        operation: str,
        *,
        write: bool,
        content: bytes | None = None,
    ) -> tuple[int, httpx.Headers, bytes]:
        if write:
            self._write_limiter.acquire(operation)
        else:
            self._read_limiter.acquire()
        token = self._token(operation, write=write)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        if write and self._algo_name is not None:
            headers["X-Algo-Name"] = self._algo_name
        if content is not None:
            headers["Content-Type"] = "application/json"
        http_client = self._write_client if write else self._read_client
        response: httpx.Response | None = None
        try:
            request = http_client.build_request(
                method,
                url,
                headers=headers,
                content=content,
                timeout=self._timeout,
            )
            response = http_client.send(request, stream=True, follow_redirects=False)
            if write:
                self._write_limiter.observe_response(
                    response.status_code, response.headers
                )
            length = response.headers.get("Content-Length")
            if length is not None:
                try:
                    declared = int(length)
                except ValueError as exc:
                    raise _ResponseError("invalid_content_length") from exc
                if declared < 0 or declared > self._max_response_bytes:
                    raise _ResponseError("response_too_large")
            media_type = response.headers.get("Content-Type", "")
            if response.status_code == 200:
                if media_type.split(";", 1)[0].strip().lower() != "application/json":
                    raise _ResponseError("unexpected_content_type")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > self._max_response_bytes:
                    raise _ResponseError("response_too_large")
            return response.status_code, response.headers, bytes(body)
        except _ResponseError as exc:
            self._raise_transport(operation, exc.reason_code, write=write)
        except httpx.TimeoutException:
            self._raise_transport(operation, "timeout", write=write)
        except httpx.HTTPError:
            self._raise_transport(operation, "network_or_protocol_error", write=write)
        finally:
            if response is not None:
                response.close()
        raise AssertionError("unreachable")

    @staticmethod
    def _decode_success(raw: bytes) -> Any:
        payload = strict_json_loads(raw, parse_float=Decimal)
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise _PayloadError("success_envelope_invalid")
        if "data" not in payload:
            raise _PayloadError("success_data_missing")
        return payload["data"]

    def _read_data(self, path: str, operation: str) -> Any:
        status, _, raw = self._perform(
            "GET", READ_BASE_URL + path, operation, write=False
        )
        if status != 200:
            reason = _safe_provider_reason(raw) or f"http_{status}"
            raise UpstoxReadError(
                operation,
                reason,
                status_code=status,
                retryable=status == 429 or status == 408 or status >= 500,
            )
        try:
            return self._decode_success(raw)
        except Exception as exc:
            raise UpstoxReadError(operation, "malformed_success_response") from exc

    def _write_data(
        self,
        method: str,
        path: str,
        operation: str,
        *,
        content: bytes | None = None,
    ) -> Any:
        if self._write_environment != "offline-mock":
            raise DefinitiveBrokerRejection(operation, "external_writes_hard_disabled")
        status, _, raw = self._perform(
            method, WRITE_BASE_URL + path, operation, write=True, content=content
        )
        if status != 200:
            reason = _safe_provider_reason(raw) or f"http_{status}"
            ambiguous_status = status == 429 or status in {408, 409, 425} or status >= 500
            if 400 <= status < 500 and not ambiguous_status:
                raise DefinitiveBrokerRejection(
                    operation, reason, status_code=status
                ) from None
            raise AmbiguousBrokerOutcome(
                operation, reason, status_code=status
            ) from None
        try:
            return self._decode_success(raw)
        except Exception as exc:
            raise AmbiguousBrokerOutcome(operation, "malformed_success_response") from exc

    def _parse_read(self, operation: str, parser: Callable[[], Any]) -> Any:
        try:
            return parser()
        except _PayloadError as exc:
            raise UpstoxReadError(operation, exc.reason_code) from None

    def get_profile(self) -> ProfileSnapshot:
        data = self._read_data("/v2/user/profile", "profile")

        def parse() -> ProfileSnapshot:
            record = _object(data)
            return ProfileSnapshot(
                user_id=_string(record.get("user_id")),
                is_active=_boolean(record.get("is_active")),
                exchanges=_string_set(record.get("exchanges")),
                products=_string_set(record.get("products")),
                order_types=_string_set(record.get("order_types")),
            )

        return self._parse_read("profile", parse)

    def get_kill_switch(self) -> KillSwitchSnapshot:
        data = self._read_data("/v2/user/kill-switch", "kill_switch")

        def parse() -> KillSwitchSnapshot:
            segments = tuple(
                KillSwitchSegment(
                    segment=_string(record.get("segment")),
                    segment_status=_string(record.get("segment_status")),
                    kill_switch_enabled=_boolean(record.get("kill_switch_enabled")),
                )
                for record in _array(data)
                for record in (_object(record),)
            )
            if not segments:
                raise _PayloadError("kill_switch_segments_missing")
            names = [item.segment for item in segments]
            if len(names) != len(set(names)):
                raise _PayloadError("duplicate_kill_switch_segment")
            return KillSwitchSnapshot(segments=segments)

        return self._parse_read("kill_switch", parse)

    def get_static_ips(self) -> StaticIpSnapshot:
        data = self._read_data("/v2/user/ip", "static_ips")

        def parse_ip(value: Any) -> str:
            text = _string(value)
            try:
                return str(ipaddress.ip_address(text))
            except ValueError as exc:
                raise _PayloadError("invalid_registered_ip") from exc

        def parse() -> StaticIpSnapshot:
            record = _object(data)
            if "primary_ip" in record:
                primary = parse_ip(record["primary_ip"])
                secondary_value = record.get("secondary_ip")
                values = [primary]
                if secondary_value is not None:
                    values.append(parse_ip(secondary_value))
            else:
                # Official/account migrations have used singular ``ip`` and
                # ``static_ip`` representations. Each accepted shape is strict.
                key = next(
                    (name for name in ("static_ips", "static_ip", "ips", "ip") if name in record),
                    None,
                )
                if key is None:
                    raise _PayloadError("registered_ip_missing")
                raw_values = record[key]
                if isinstance(raw_values, list):
                    values = [parse_ip(item) for item in raw_values]
                else:
                    values = [parse_ip(raw_values)]
            if not 1 <= len(values) <= 2 or len(values) != len(set(values)):
                raise _PayloadError("registered_ip_count_invalid")
            return StaticIpSnapshot(
                primary_ip=values[0],
                secondary_ip=values[1] if len(values) == 2 else None,
                registered_ips=tuple(values),
            )

        return self._parse_read("static_ips", parse)

    def get_market_status(self, exchange: str = "NSE") -> MarketStatusSnapshot:
        if exchange != "NSE":
            raise ValueError("this client supports only the NSE market-status route")
        data = self._read_data("/v2/market/status/NSE", "market_status")

        def parse() -> MarketStatusSnapshot:
            record = _object(data)
            if _string(record.get("exchange")) != exchange:
                raise _PayloadError("market_exchange_mismatch")
            cas_value = record.get("cas_eligible_status")
            cas_status: str | None = None
            cas_updated: int | None = None
            if cas_value is not None:
                cas = _object(cas_value)
                cas_status = _string(cas.get("status"))
                cas_updated = _positive_integer(cas.get("last_updated"))
            return MarketStatusSnapshot(
                exchange=exchange,
                status=_string(record.get("status")),
                last_updated_ms=_positive_integer(record.get("last_updated")),
                cas_status=cas_status,
                cas_last_updated_ms=cas_updated,
            )

        return self._parse_read("market_status", parse)

    @staticmethod
    def _validate_order_id(order_id: str, operation: str) -> str:
        if (
            not isinstance(order_id, str)
            or not order_id.strip()
            or len(order_id) > 256
            or order_id != order_id.strip()
            or any(character.isspace() for character in order_id)
        ):
            raise DefinitiveBrokerRejection(operation, "invalid_broker_order_id")
        return order_id

    def get_order_details(self, order_id: str) -> OrderSnapshot:
        order_id = self._validate_order_id(order_id, "order_details")
        path = "/v2/order/details?" + urlencode({"order_id": order_id})
        data = self._read_data(path, "order_details")

        def parse() -> OrderSnapshot:
            snapshot = _parse_order(data)
            if snapshot.order_id != order_id:
                raise _PayloadError("order_id_mismatch")
            return snapshot

        return self._parse_read("order_details", parse)

    def get_order_book(self) -> OrderBookSnapshot:
        data = self._read_data("/v2/order/retrieve-all", "order_book")

        def parse() -> OrderBookSnapshot:
            orders = tuple(_parse_order(item) for item in _array(data))
            ids = [item.order_id for item in orders]
            if len(ids) != len(set(ids)):
                raise _PayloadError("duplicate_order_id")
            return OrderBookSnapshot(orders=orders)

        return self._parse_read("order_book", parse)

    def get_order_history(self, order_id: str) -> OrderHistorySnapshot:
        order_id = self._validate_order_id(order_id, "order_history")
        path = "/v2/order/history?" + urlencode({"order_id": order_id})
        data = self._read_data(path, "order_history")

        def parse() -> OrderHistorySnapshot:
            snapshots = _parse_history_records(data, expected_order_id=order_id)
            if len(snapshots) > 1:
                raise _PayloadError("multiple_order_histories")
            return snapshots[0] if snapshots else OrderHistorySnapshot(order_id, ())

        return self._parse_read("order_history", parse)

    def get_order_history_by_tag(self, client_order_id: str) -> TaggedOrderHistorySnapshot:
        if (
            not isinstance(client_order_id, str)
            or not 1 <= len(client_order_id.encode("utf-8")) <= 20
            or any(ord(c) < 0x21 or ord(c) > 0x7E for c in client_order_id)
        ):
            raise DefinitiveBrokerRejection("order_history", "invalid_order_tag")
        path = "/v2/order/history?" + urlencode({"tag": client_order_id})
        data = self._read_data(path, "order_history_by_tag")

        def parse() -> TaggedOrderHistorySnapshot:
            return TaggedOrderHistorySnapshot(
                tag=client_order_id,
                orders=_parse_history_records(data, expected_tag=client_order_id),
            )

        return self._parse_read("order_history_by_tag", parse)

    def get_order_trades(self, order_id: str) -> OrderTradesSnapshot:
        order_id = self._validate_order_id(order_id, "order_trades")
        path = "/v2/order/trades?" + urlencode({"order_id": order_id})
        data = self._read_data(path, "order_trades")

        def parse() -> OrderTradesSnapshot:
            trades = tuple(
                sorted(
                    (_parse_trade(item) for item in _array(data)),
                    key=lambda item: (
                        _trade_timestamp_ns(item.exchange_timestamp),
                        item.trade_id,
                    ),
                )
            )
            for trade in trades:
                if trade.order_id != order_id:
                    raise _PayloadError("order_id_mismatch")
            trade_ids = [item.trade_id for item in trades]
            event_ids = [item.event_id for item in trades]
            if len(trade_ids) != len(set(trade_ids)) or len(event_ids) != len(
                set(event_ids)
            ):
                raise _PayloadError("duplicate_trade")
            return OrderTradesSnapshot(order_id=order_id, trades=trades)

        return self._parse_read("order_trades", parse)

    @staticmethod
    def _reconcile_history_and_trades(
        history: OrderHistorySnapshot, trades: OrderTradesSnapshot
    ) -> ReconciliationSnapshot:
        if history.order_id != trades.order_id:
            raise ReconciliationError("reconcile", "order_id_mismatch")
        if not history.events:
            raise ReconciliationError("reconcile", "order_history_empty")
        previous_filled = -1
        quantity: int | None = None
        previous_order: OrderSnapshot | None = None
        identity_fields = (
            "instrument_token",
            "transaction_type",
            "order_type",
            "product",
            "validity",
            "tag",
            "exchange",
            "trading_symbol",
        )
        for event in history.events:
            order = event.order
            if quantity is None:
                quantity = order.quantity
            if order.quantity != quantity:
                raise ReconciliationError("reconcile", "order_quantity_changed")
            if order.filled_quantity < previous_filled:
                raise ReconciliationError("reconcile", "cumulative_fill_rewound")
            if previous_order is not None:
                for name in identity_fields:
                    if getattr(previous_order, name) != getattr(order, name):
                        raise ReconciliationError(
                            "reconcile", f"order_identity_changed:{name}"
                        )
                if (
                    previous_order.exchange_order_id is not None
                    and previous_order.exchange_order_id != order.exchange_order_id
                ):
                    raise ReconciliationError(
                        "reconcile", "order_identity_changed:exchange_order_id"
                    )
            previous_order = order
            previous_filled = order.filled_quantity
        latest = history.events[-1].order
        if latest.is_amo:
            raise ReconciliationError("reconcile", "amo_order_not_supported")
        for trade in trades.trades:
            for name in (
                "instrument_token",
                "transaction_type",
                "order_type",
                "product",
                "exchange",
                "exchange_order_id",
                "trading_symbol",
            ):
                if getattr(trade, name) != getattr(latest, name):
                    raise ReconciliationError(
                        "reconcile", f"trade_order_identity_mismatch:{name}"
                    )
        traded_quantity = sum(trade.quantity for trade in trades.trades)
        if traded_quantity > latest.quantity:
            raise ReconciliationError("reconcile", "trade_overfill")
        unresolved: list[str] = []
        if traded_quantity != latest.filled_quantity:
            unresolved.append("order_trade_observations_not_coincident")
        if latest.oms_status == "UNKNOWN":
            unresolved.append("latest_order_status_unknown")
        if latest.pending_quantity != latest.quantity - traded_quantity - latest.cancelled_quantity:
            unresolved.append("order_pending_quantity_not_reconciled")
        reasons = tuple(unresolved)
        return ReconciliationSnapshot(
            order_id=history.order_id,
            oms_status=latest.oms_status if not reasons else "UNKNOWN",
            latest_order=latest,
            history=history.events,
            trades=trades.trades,
            traded_quantity=traded_quantity,
            consistent=not reasons,
            unresolved_reasons=reasons,
        )

    def reconcile_order(self, order_id: str) -> ReconciliationSnapshot:
        """Reconcile one point-in-time approximation without hiding uncertainty."""

        history = self.get_order_history(order_id)
        trades = self.get_order_trades(order_id)
        return self._reconcile_history_and_trades(history, trades)

    def find_submission_by_tag(
        self, client_order_id: str
    ) -> ReconciliationSnapshot | None:
        """Find one accepted order by its unique tag; absence is not proof of rejection."""

        tagged = self.get_order_history_by_tag(client_order_id)
        if not tagged.orders:
            return None
        if len(tagged.orders) != 1:
            raise ReconciliationError("query_submission", "duplicate_orders_for_client_tag")
        history = tagged.orders[0]
        trades = self.get_order_trades(history.order_id)
        result = self._reconcile_history_and_trades(history, trades)
        if result.latest_order.tag != client_order_id:
            raise ReconciliationError("query_submission", "order_tag_mismatch")
        return result

    @staticmethod
    def _validate_intent(intent: BrokerOrderIntent) -> None:
        try:
            intent.validate()
        except (TypeError, ValueError) as exc:
            raise DefinitiveBrokerRejection(
                "submit", "invalid_order_contract"
            ) from exc
        if intent.venue != "NSE":
            raise DefinitiveBrokerRejection("submit", "unsupported_venue")
        if intent.product not in {"D", "I"}:
            raise DefinitiveBrokerRejection("submit", "unsupported_product")
        if intent.time_in_force not in {"day", "ioc"}:
            raise DefinitiveBrokerRejection("submit", "unsupported_time_in_force")
        try:
            tag = intent.client_order_id.encode("ascii")
        except UnicodeEncodeError as exc:
            raise DefinitiveBrokerRejection("submit", "invalid_order_tag") from exc
        if not 1 <= len(tag) <= 20 or any(
            byte < 0x21 or byte > 0x7E for byte in tag
        ):
            raise DefinitiveBrokerRejection("submit", "invalid_order_tag_length_or_charset")

    def _resolve_instrument(
        self,
        intent: BrokerOrderIntent,
        *,
        market_date: date,
        known_at_ns: int,
    ) -> VerifiedInstrumentResolution:
        if type(market_date) is not date or type(known_at_ns) is not int or known_at_ns <= 0:
            raise DefinitiveBrokerRejection("submit", "invalid_identity_context")
        resolver = self._instrument_resolver
        try:
            resolution = resolver.resolve(
                intent.instrument_id,
                market_date=market_date,
                known_at_ns=known_at_ns,
            )
            if not isinstance(resolution, VerifiedInstrumentResolution):
                raise IdentityError("resolver returned an invalid resolution")
            if resolution.registry_revision is not resolver.revision:
                raise IdentityError("resolution belongs to a foreign registry revision")
            verify_resolution_proof(resolution.proof, resolver.revision)
        except DefinitiveBrokerRejection:
            raise
        except Exception as exc:
            raise DefinitiveBrokerRejection(
                "submit", "instrument_resolution_failed"
            ) from exc
        if resolution.canonical_instrument_id != intent.instrument_id:
            raise DefinitiveBrokerRejection("submit", "canonical_instrument_mismatch")
        if (
            type(resolution.market_date) is not date
            or type(resolution.known_at_ns) is not int
            or resolution.known_at_ns <= 0
            or resolution.market_date != market_date
            or resolution.known_at_ns != known_at_ns
        ):
            raise DefinitiveBrokerRejection("submit", "identity_context_mismatch")
        if (
            resolution.venue != "NSE"
            or resolution.proof.segment != "NSE_EQ"
            or resolution.proof.instrument_class != "CASH_EQUITY"
            or resolution.proof.provider != "upstox"
        ):
            raise DefinitiveBrokerRejection("submit", "provider_venue_mismatch")
        if Decimal(intent.quantity) % resolution.lot_size != 0:
            raise DefinitiveBrokerRejection("submit", "quantity_not_lot_aligned")
        token = resolution.provider_token
        if (
            not isinstance(token, str)
            or not token.strip()
            or len(token) > 512
            or any(character.isspace() for character in token)
        ):
            raise DefinitiveBrokerRejection("submit", "invalid_provider_instrument_token")
        tick = resolution.tick_size
        if not isinstance(tick, Decimal) or not tick.is_finite() or tick <= 0:
            raise DefinitiveBrokerRejection("submit", "invalid_tick_size")
        if intent.order_type == "limit":
            price = intent.limit_price
            assert isinstance(price, Decimal)
            aligned = Fraction(price) / Fraction(tick)
            if aligned.denominator != 1:
                raise DefinitiveBrokerRejection("submit", "limit_price_not_tick_aligned")
        return resolution

    def _egress_evidence(self, operation: str, *, now_ns: int) -> NetworkEgressEvidence:
        try:
            evidence = self._egress_authority.current_evidence(now_ns=now_ns)
            if not isinstance(evidence, NetworkEgressEvidence):
                raise ValueError("wrong evidence type")
            if (
                type(now_ns) is not int
                or now_ns <= 0
                or type(evidence.observed_at_ns) is not int
                or type(evidence.expires_at_ns) is not int
                or not 0 < evidence.observed_at_ns <= now_ns < evidence.expires_at_ns
                or not isinstance(evidence.evidence_id, str)
                or not evidence.evidence_id.strip()
            ):
                raise ValueError("stale or invalid evidence")
            source_ip = str(ipaddress.ip_address(evidence.source_ip))
        except Exception as exc:
            raise PreflightDenied(operation, ("network_egress_unverified",)) from exc
        return NetworkEgressEvidence(
            source_ip=source_ip,
            evidence_id=evidence.evidence_id,
            observed_at_ns=evidence.observed_at_ns,
            expires_at_ns=evidence.expires_at_ns,
        )

    def _session_evidence(self, *, now_ns: int) -> TradingSessionEvidence:
        try:
            evidence = self._session_authority.current_session(now_ns=now_ns)
            if not isinstance(evidence, TradingSessionEvidence):
                raise ValueError("wrong evidence type")
            if (
                type(evidence.market_date) is not date
                or type(evidence.valid_from_ns) is not int
                or type(evidence.valid_to_ns) is not int
                or not 0 < evidence.valid_from_ns <= now_ns < evidence.valid_to_ns
                or evidence.status != "NORMAL_OPEN"
                or not isinstance(evidence.session_id, str)
                or not evidence.session_id.strip()
                or not isinstance(evidence.calendar_revision, str)
                or not evidence.calendar_revision.strip()
            ):
                raise ValueError("normal-open session was not established")
        except Exception as exc:
            raise PreflightDenied("submit", ("verified_session_unavailable",)) from exc
        return evidence

    @staticmethod
    def _check_source_ip(
        snapshot: StaticIpSnapshot, evidence: NetworkEgressEvidence
    ) -> bool:
        return evidence.source_ip in snapshot.registered_ips

    @staticmethod
    def _raise_preflight_read_error(
        operation: str, error: UpstoxReadError
    ) -> None:
        reason = f"preflight_{error.operation}_{error.reason_code}"
        status = error.status_code
        if (
            status is not None
            and 400 <= status < 500
            and status not in {408, 409, 425, 429}
        ):
            # Authentication/validation was denied before any write escaped.
            raise DefinitiveBrokerRejection(
                operation, reason, status_code=status
            ) from None
        raise AmbiguousBrokerOutcome(operation, reason, status_code=status) from None

    def submit_preflight(
        self, intent: BrokerOrderIntent, *, now_ns: int
    ) -> SubmitPreflightSnapshot:
        self._validate_intent(intent)
        egress = self._egress_evidence("submit", now_ns=now_ns)
        session = self._session_evidence(now_ns=now_ns)
        try:
            profile = self.get_profile()
            kill_switch = self.get_kill_switch()
            static_ips = self.get_static_ips()
            market_status = self.get_market_status("NSE")
        except UpstoxReadError as exc:
            self._raise_preflight_read_error("submit", exc)
        denials: list[str] = []
        if profile.user_id != self._account_id:
            denials.append("account_identity_mismatch")
        if not profile.is_active:
            denials.append("account_inactive")
        if "NSE" not in profile.exchanges:
            denials.append("nse_not_entitled")
        product_entitlements = {"D"} if intent.product == "D" else {"I"}
        product_entitlements |= {"CNC"} if intent.product == "D" else {"MIS"}
        if profile.products.isdisjoint(product_entitlements):
            denials.append("product_not_entitled")
        order_type = intent.order_type.upper()
        if order_type not in profile.order_types:
            denials.append("order_type_not_entitled")
        kill_segment = kill_switch.segment("NSE_EQ")
        if kill_segment is None:
            denials.append("nse_eq_kill_switch_status_missing")
        else:
            if kill_segment.kill_switch_enabled:
                denials.append("kill_switch_active")
            if kill_segment.segment_status != "ACTIVE":
                denials.append("nse_eq_account_segment_inactive")
        if not self._check_source_ip(static_ips, egress):
            denials.append("source_ip_not_registered")
        if market_status.status != "NORMAL_OPEN":
            denials.append("session_not_normal_open")
        if denials:
            raise PreflightDenied("submit", tuple(denials))
        return SubmitPreflightSnapshot(
            profile, kill_switch, static_ips, market_status, egress, session
        )

    def cancel_preflight(self, *, now_ns: int) -> CancelPreflightSnapshot:
        """Cancel remains available during kill-switch and closed-market states."""

        egress = self._egress_evidence("cancel", now_ns=now_ns)
        try:
            profile = self.get_profile()
            static_ips = self.get_static_ips()
        except UpstoxReadError as exc:
            self._raise_preflight_read_error("cancel", exc)
        denials: list[str] = []
        if profile.user_id != self._account_id:
            denials.append("account_identity_mismatch")
        if not profile.is_active:
            denials.append("account_inactive")
        if not self._check_source_ip(static_ips, egress):
            denials.append("source_ip_not_registered")
        if denials:
            raise PreflightDenied("cancel", tuple(denials))
        return CancelPreflightSnapshot(profile, static_ips, egress)

    def prepare_submission(
        self,
        intent: BrokerOrderIntent,
        *,
        known_at_ns: int,
        now_ns: int,
    ) -> PreparedUpstoxOrder:
        """Perform read-only preflights and construct one immutable request."""

        self._validate_intent(intent)
        preflight = self.submit_preflight(intent, now_ns=now_ns)
        resolution = self._resolve_instrument(
            intent,
            market_date=preflight.session.market_date,
            known_at_ns=known_at_ns,
        )
        price: int | Decimal = 0
        if intent.order_type == "limit":
            assert isinstance(intent.limit_price, Decimal)
            price = intent.limit_price
        body = {
            "quantity": intent.quantity,
            "product": intent.product,
            "validity": {"day": "DAY", "ioc": "IOC"}[intent.time_in_force],
            "price": price,
            "tag": intent.client_order_id,
            "instrument_token": resolution.provider_token,
            "order_type": {"market": "MARKET", "limit": "LIMIT"}[intent.order_type],
            "transaction_type": {"buy": "BUY", "sell": "SELL"}[intent.side],
            "disclosed_quantity": 0,
            "trigger_price": 0,
            "is_amo": False,
            "slice": False,
            "market_protection": self._market_protection,
        }
        return PreparedUpstoxOrder(
            intent=intent,
            resolution=resolution,
            preflight=preflight,
            request_body=body,
            encoded_body=_encode_order_body(body),
            prepared_at_ns=now_ns,
            _capability=_PREPARED_ORDER_CAPABILITY,
        )

    def _submit_authorized(
        self,
        authorization: DispatchAuthorization,
        prepared: PreparedUpstoxOrder,
        *,
        now_ns: int,
    ) -> str:
        """Private write boundary used only by the central outbox dispatcher."""

        if (
            not isinstance(prepared, PreparedUpstoxOrder)
            or prepared._capability is not _PREPARED_ORDER_CAPABILITY
            or type(now_ns) is not int
            or not prepared.prepared_at_ns <= now_ns < prepared.prepared_at_ns + 5_000_000_000
            or now_ns >= prepared.preflight.egress.expires_at_ns
            or not prepared.preflight.session.valid_from_ns
            <= now_ns
            < prepared.preflight.session.valid_to_ns
        ):
            raise DefinitiveBrokerRejection("submit", "stale_or_unverified_prepared_order")
        intent = prepared.intent
        self._validate_intent(intent)
        if prepared.encoded_body != _encode_order_body(prepared.request_body):
            raise DefinitiveBrokerRejection("submit", "prepared_order_encoding_mismatch")
        verify_resolution_proof(
            prepared.resolution.proof, self._instrument_resolver.revision
        )
        order_hash = upstox_order_contract_sha256(intent, account_id=self._account_id)
        verify_dispatch_authorization(
            authorization,
            client_order_id=intent.client_order_id,
            order_contract_sha256=order_hash,
            now_utc_ns=now_ns,
        )
        data = self._write_data(
            "POST",
            "/v3/order/place",
            "submit",
            content=prepared.encoded_body,
        )
        try:
            record = _object(data)
            order_ids = _array(record.get("order_ids"))
            if len(order_ids) != 1:
                raise _PayloadError("single_order_id_required")
            order_id = _identifier(order_ids[0])
        except _PayloadError as exc:
            raise AmbiguousBrokerOutcome("submit", exc.reason_code) from None
        return order_id

    def _cancel_authorized(
        self,
        authorization: DispatchAuthorization,
        intent: BrokerOrderIntent,
        broker_order_id: str,
        *,
        now_ns: int,
    ) -> CancelAcknowledgement:
        """Private cancel boundary bound to the original authorized contract."""

        self._validate_intent(intent)
        order_hash = upstox_order_contract_sha256(intent, account_id=self._account_id)
        verify_dispatch_authorization(
            authorization,
            client_order_id=intent.client_order_id,
            order_contract_sha256=order_hash,
            now_utc_ns=now_ns,
        )
        broker_order_id = self._validate_order_id(broker_order_id, "cancel")
        self.cancel_preflight(now_ns=now_ns)
        path = "/v3/order/cancel?" + urlencode({"order_id": broker_order_id})
        data = self._write_data("DELETE", path, "cancel")
        try:
            record = _object(data)
            acknowledged_id = _identifier(record.get("order_id"))
            if acknowledged_id != broker_order_id:
                raise _PayloadError("cancel_order_id_mismatch")
        except _PayloadError as exc:
            raise AmbiguousBrokerOutcome("cancel", exc.reason_code) from None
        return CancelAcknowledgement(order_id=acknowledged_id)
