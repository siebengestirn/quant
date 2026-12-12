#!/usr/bin/env python3
"""OFFLINE FYERS historical daily-candle adapter only.

Verification is offline only: no live qualification is claimed. No credential
is bundled, no test in this module contacts a provider, and importing the
module performs no network I/O.
HTTP transport is injected, the token is supplied per call, and network use
requires an explicit ``enable_network=True`` opt-in. Tokens are never stored,
rendered, logged or written to a raw-response manifest.

Scope and separation
--------------------
This module implements the read-only FYERS Historical Data REST contract:
``GET https://api-t1.fyers.in/data/history`` with URL query parameters for
symbol, resolution, date format, date range and continuation/open-interest
flags. There is NO request body. Historical REST is SEPARATE from the live
FYERS Data Socket (the WebSocket market feed in ``fyers_socket.py``). Feed
transport uses a different policy and must NOT reuse this one. This module
has NO order, trade or account capability. Decision: NO TRADE.

Documented request and response contract
----------------------------------------
The FYERS API Standards page documents ``Authorization: app_id:access_token``
and the historical-data page documents GET on ``/data/history``. Query
parameters: ``symbol``, ``resolution="D"``, ``date_format="1"``
(yyyy-mm-dd), ``range_from``, ``range_to``, ``cont_flag="0"`` and
``oi_flag`` (``"0"`` or ``"1"``). Daily requests are limited to 366 days,
Market Data permission is required, and standard/intraday plan entitlements
apply. The response is ``{"s":"ok","code":200,"message":"",
"candles":[[epoch,open,high,low,close,volume], ...]}``; with ``oi_flag=1``
a seventh open-interest value is present. Epochs are Unix seconds and are
normalized to Asia/Kolkata to derive ``market_date``.

Qualification caveats
---------------------
The data host ``api-t1.fyers.in`` is the host stated on the FYERS API page;
it MUST be confirmed against the account entitlement before any live use.
The ``app_id:access_token`` header convention and all entitlement details
are likewise not live-verified here: all evidence is offline against
injected, official-shape responses. Neither the app id nor the token is
stored, logged or echoed.

Outcome status is explicit and only a verified calendar artifact can produce
``PARTIAL`` or ``COMPLETE``. A plain list, a callable or a caller assertion is
not a calendar: such a response is only ``PARSED_NOT_RECONCILED``. ``PARTIAL``
means verified sessions are missing, ``COMPLETE`` means every verified session
is accounted for, and ``REJECTED`` means at least one explicit rejection.
Weekdays are never inferred. A successful HTTP response is not complete
history: no official NSE calendar artifact is shipped with this adapter, and
any calendar used for a completeness claim must be independently verified.

Transport hardening is fail-closed: HTTPS only, the single allowlisted host
``api-t1.fyers.in``, no URL credentials, fragment, traversal or extra port,
no automatic redirect following, per-hop redirect validation, bounded
redirects, timeouts and response sizes, rate-limit handling, and sanitised
transport exceptions that never include the app id, token or headers. Raw
response bytes are preserved exactly and hashed with SHA-256; no SDK object
is ever re-serialized and called raw.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import re
import stat
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

from nirnay.contracts.json_support import reject_duplicate_keys
from nirnay.data import verified_calendar as _verified_calendar

VerifiedSessionCalendar = _verified_calendar.VerifiedSessionCalendar
is_verified_calendar = _verified_calendar.is_verified_calendar
calendar_disposition = _verified_calendar.calendar_disposition
VERIFIED_STATUS = _verified_calendar.VERIFIED
ABSENT_STATUS = _verified_calendar.ABSENT
# Compatibility alias for callers that compare verifier stamps. Replay never
# uses this value to construct authority; it re-runs the artifact verifier.
VERIFIER_TOKEN = _verified_calendar._stamp_verifier()

# The single host stated by the FYERS API page. Confirm it against the
# account entitlement before live use. No wildcard, subdomain, look-alike or
# alternative host is permitted for historical REST.
ALLOWED_HOST = "api-t1.fyers.in"
ALLOWED_HOSTS = frozenset({ALLOWED_HOST})
DEFAULT_BASE_URL = "https://api-t1.fyers.in"
HISTORICAL_PATH = "/data/history"
AUTH_HEADER_NAME = "Authorization"
DEFAULT_RESOLUTION = "D"
VALID_RESOLUTIONS = frozenset({"D"})
DEFAULT_DATE_FORMAT = "1"
DEFAULT_CONT_FLAG = "0"
DEFAULT_OI_FLAG = 0
VALID_OI_FLAGS = frozenset({0, 1})
DEFAULT_MAX_DAYS = 366
DEFAULT_TIMEZONE = "Asia/Kolkata"
DEFAULT_MAX_REQUESTS = 1000
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = DEFAULT_MAX_BYTES
READ_CHUNK_SIZE = 64 * 1024
MAX_REDIRECTS = 3
DEFAULT_RATE_LIMIT_RETRIES = 0
MAX_RATE_LIMIT_RETRIES = 3
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
TRANSPORT_STATUS = 0
TRANSPORT_REASON_HEADER = "X-Quant-Transport-Reason"
TRANSPORT_POLICY_REASON = "automatic redirects cannot be disabled"
REDIRECT_POLICY_KEY = "redirect_policy_enforced"
MANUAL_REDIRECT_CONTROL = "manual"
REDIRECT_CONTROL_ATTRIBUTES = ("follow_redirects", "allow_redirects")
REDIRECT_CONTROL_PARAMETERS = ("follow_redirects", "allow_redirects")
TRANSPORT_REASONS = frozenset(
    {
        "request timed out",
        "connection failed",
        "transport failure",
        "too many redirects",
        "disallowed redirect target",
        TRANSPORT_POLICY_REASON,
        "invalid response body",
        "invalid response stream",
    }
)
MAX_EXACT_DOUBLE_INTEGER = 2**53
MAX_VOLUME = 2**53
MAX_OPEN_INTEREST = 2**63
MIN_EPOCH = 0
MAX_EPOCH = 4102444800  # 2100-01-01T00:00:00Z
DIGEST_ALGORITHM = "sha256"
LEGACY_MANIFEST_VERSION = 1
MANIFEST_VERSION = 2

# Client exception text may contain the token or header values; classify by
# type only and never retain the original message or its cause.
_CLIENT_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    RuntimeError,
    AttributeError,
    KeyError,
    IndexError,
    AssertionError,
    StopIteration,
    ZeroDivisionError,
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,15}:[A-Z0-9][A-Z0-9._:-]*$")
_RAW_NAME_RE = re.compile(r"^[A-Za-z0-9._:-]+_[0-9]{4}_[0-9a-f]{64}\.json$")
_SIZE_REASON_RE = re.compile(r"^response exceeds \d+ bytes$")
_MISSING = object()

_MANIFEST_MEMBERS = frozenset(
    {
        "version",
        "digest_algorithm",
        "canonical_id",
        "provider_instrument_id",
        "base_url",
        "endpoint_path",
        "resolution",
        "date_format",
        "cont_flag",
        "oi_flag",
        "max_days_per_request",
        "exchange_timezone",
        "calendar",
        "max_requests",
        REDIRECT_POLICY_KEY,
        "timeout_seconds",
        "max_bytes",
        "max_rate_limit_retries",
        "requested_start",
        "requested_end",
        "batches",
    }
)
_CALENDAR_MEMBERS = frozenset(
    {
        "calendar_id",
        "exchange",
        "segment",
        "source_artifact_digest",
        "capture_manifest_digest",
        "schema_version",
        "effective_version",
        "market_date_range",
        "timezone",
        "sessions",
        "expected_sessions",
        "verification_status",
    }
)
_CALENDAR_ORIGIN_MEMBERS = frozenset(
    {"source_manifest_path", "source_artifact_root", "source_trust_root"}
)
_BATCH_MEMBERS = frozenset(
    {"index", "start", "end", "status", "digest", "file_name", "retry_after"}
)
_FYERS_REQUEST_MEMBERS = frozenset({"url", "query", "header_names"})

SessionCalendar = Callable[[str, str], Iterable[str]]
CalendarSource = (
    Sequence[str] | SessionCalendar | VerifiedSessionCalendar | None
)
CalendarEvidence = tuple[tuple[str, ...], bool, list[str]]
KeyResolver = Callable[[str], str]


class FailureClass(StrEnum):
    """Fail-closed classification of every rejection reason."""

    NONE = "NONE"
    RATE_LIMIT = "RATE_LIMIT"
    HTTP_ERROR = "HTTP_ERROR"
    TRANSPORT_ERROR = "TRANSPORT_ERROR"
    MALFORMED_RESPONSE = "MALFORMED_RESPONSE"
    SCHEMA_INVALID = "SCHEMA_INVALID"


class OutcomeStatus(StrEnum):
    """Explicit reconciliation state of one fetch or replay outcome."""

    PARSED_NOT_RECONCILED = "PARSED_NOT_RECONCILED"
    PARTIAL = "PARTIAL"
    COMPLETE = "COMPLETE"
    REJECTED = "REJECTED"


class VolumeValidity(StrEnum):
    """Canonical volume validity state shared with the dataset contract."""

    VALID = "VALID"
    MISSING = "MISSING"
    INVALID = "INVALID"


class OpenInterestValidity(StrEnum):
    """OI validity: absent values are never replaced with a fabricated value."""

    VALID = "VALID"
    UNAVAILABLE = "UNAVAILABLE"
    INVALID = "INVALID"


class ConfigError(ValueError):
    """Caller configuration or token failed validation."""


class InstrumentResolutionError(ConfigError):
    """A canonical identity could not be mapped to a valid provider symbol."""


class NetworkDisabledError(RuntimeError):
    """A fetch was attempted without explicit network opt-in."""


class TransportError(ConfigError):
    """A sanitised transport, redirect or size failure without client detail."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TransportPolicyError(TransportError):
    """The injected client cannot be pinned to manual redirect handling."""


class ReplayError(ValueError):
    """Stored raw responses could not be verified or replayed."""


class _RowError(ValueError):
    """One rejected candle row, with its session when it was readable."""

    def __init__(
        self, reason: str, session: str | None = None, detail: str = ""
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.session = session
        self.detail = detail


@dataclass(frozen=True)
class HttpResponse:
    """Minimal transport result returned by an injected HTTP client."""

    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DateRange:
    """One inclusive request window."""

    start: str
    end: str


@dataclass(frozen=True)
class FetchConfig:
    """Non-secret configuration for a fetch or a deterministic replay."""

    base_url: str = DEFAULT_BASE_URL
    endpoint_path: str = HISTORICAL_PATH
    resolution: str = DEFAULT_RESOLUTION
    oi_flag: int = DEFAULT_OI_FLAG
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_bytes: int = DEFAULT_MAX_BYTES
    max_rate_limit_retries: int = DEFAULT_RATE_LIMIT_RETRIES
    max_days_per_request: int = DEFAULT_MAX_DAYS
    exchange_timezone: str = DEFAULT_TIMEZONE
    expected_sessions: CalendarSource = None
    raw_dir: Path | None = None
    max_requests: int = DEFAULT_MAX_REQUESTS


@dataclass(frozen=True)
class RequestRecord:
    """Non-secret metadata for the request that produced one raw response."""

    url: str
    query: str
    header_names: tuple[str, ...]


@dataclass(frozen=True)
class BatchRecord:
    """Auditable metadata for one persisted raw response."""

    index: int
    start: str
    end: str
    status: int
    digest: str
    file_name: str
    request: RequestRecord
    retry_after: int | None = None


@dataclass(frozen=True)
class DailyCandle:
    """One validated daily observation with exact volume and explicit OI."""

    market_date: str
    epoch: int
    open: float
    high: float
    low: float
    close: float
    volume: int
    volume_validity: VolumeValidity
    open_interest: int | None
    open_interest_validity: OpenInterestValidity


@dataclass(frozen=True)
class Rejection:
    """A structured, non-silent rejection with no token material."""

    reason: str
    failure_class: FailureClass = FailureClass.SCHEMA_INVALID
    batch_index: int | None = None
    row_index: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class FetchOutcome:
    """Structured result of a fetch or a deterministic replay.

    ``status`` is one of :class:`OutcomeStatus`. ``COMPLETE`` and ``PARTIAL``
    require a caller-supplied verified session calendar; a parsed response
    with no such calendar is only ``PARSED_NOT_RECONCILED``. Weekdays are
    never inferred. Any explicit rejection yields ``REJECTED``.
    """

    status: str
    canonical_id: str
    provider_instrument_id: str
    requested_start: str
    requested_end: str
    batches: tuple[BatchRecord, ...]
    records: tuple[DailyCandle, ...]
    rejections: tuple[Rejection, ...]
    missing_dates: tuple[str, ...]
    raw_digests: tuple[str, ...]
    raw_bodies: tuple[bytes, ...]

    def __post_init__(self) -> None:
        if self.status not in tuple(item.value for item in OutcomeStatus):
            raise ValueError("invalid outcome status")


@dataclass(frozen=True)
class _BatchResult:
    """One batch's request metadata and exact response."""

    batch: DateRange
    request: RequestRecord
    response: HttpResponse


def sha256_hex(content: bytes) -> str:
    """Return the lowercase hex SHA-256 of exact bytes."""
    return hashlib.sha256(content).hexdigest()


def _is_date(value: object) -> bool:
    """Return True only for a real ISO calendar date."""
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        return False
    try:
        return date.fromisoformat(value) is not None
    except ValueError:
        return False


def _validate_date(value: object, name: str) -> str:
    """Validate and return one canonical ISO date."""
    if not _is_date(value):
        raise ConfigError(f"invalid {name}")
    return value


def _parse_secure_url(
    value: object, label: str, *, allow_query: bool = False
) -> tuple[str, str, str]:
    """Validate HTTPS, host, credentials, port and URL extras; return parts."""
    if (
        not isinstance(value, str)
        or not value
        or any(
            char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
            for char in value
        )
    ):
        raise ConfigError(f"invalid {label}")
    try:
        parts = urlsplit(value)
    except ValueError:
        raise ConfigError(f"invalid {label}") from None
    if parts.scheme != "https":
        raise ConfigError(f"non-HTTPS {label}")
    host = parts.hostname
    if host is None or host.lower() not in ALLOWED_HOSTS:
        raise ConfigError(f"host not allowlisted in {label}")
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
    ):
        raise ConfigError(f"{label} credentials are not allowed")
    try:
        port = parts.port
    except ValueError:
        raise ConfigError(f"unexpected {label} port") from None
    if port not in (None, 443):
        raise ConfigError(f"unexpected {label} port")
    if parts.fragment or "#" in value:
        raise ConfigError(f"unexpected {label} form")
    if not allow_query and (parts.query or "?" in value):
        raise ConfigError(f"unexpected {label} form")
    path = unquote(parts.path)
    if "\\" in path or ".." in path.split("/"):
        raise ConfigError(f"unsafe {label} path")
    return host.lower(), parts.path, parts.query


def _validate_base_url(base_url: object) -> str:
    """Validate the one documented HTTPS base URL; no extra path allowed."""
    host, path, _query = _parse_secure_url(base_url, "base_url")
    if path.rstrip("/") not in ("",):
        raise ConfigError("unexpected base_url path")
    return f"https://{host}"


def _validate_redirect(location: object, current_url: str) -> str:
    """Permit only a return to the exact already-approved GET target."""
    if not isinstance(location, str) or not location:
        raise TransportError("disallowed redirect target")
    try:
        target = urljoin(current_url, location)
        host, path, _query = _parse_secure_url(
            target, "redirect target", allow_query=True
        )
    except ConfigError:
        raise TransportError("disallowed redirect target") from None
    if host != ALLOWED_HOST or path != HISTORICAL_PATH:
        raise TransportError("disallowed redirect target")
    if target != current_url:
        raise TransportError("disallowed redirect target")
    return target


def _header(headers: object, name: str) -> str | None:
    """Return one header value case-insensitively without echoing headers."""
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    for key, value in items():
        if (
            isinstance(key, str)
            and key.lower() == name.lower()
            and isinstance(value, str)
        ):
            return value
    return None


def _transport_reason(exc: object) -> str:
    """Classify a client failure by type only, never by its message."""
    if isinstance(exc, TimeoutError):
        return "request timed out"
    if isinstance(exc, ConnectionError):
        return "connection failed"
    return "transport failure"


def _signature_parameters(
    callable_obj: object,
) -> Mapping[str, inspect.Parameter]:
    """Return inspectable parameters, or an empty mapping when unavailable."""
    try:
        return inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return {}


def _has_attribute(client: object, name: str) -> bool:
    """Return True only when an attribute can be read without side effects."""
    try:
        return getattr(client, name, _MISSING) is not _MISSING
    except _CLIENT_ERRORS:
        return False


def _redirect_attribute_disabled(client: object, name: str) -> bool:
    """Disable one auto-redirect flag and verify its resulting value."""
    try:
        current = getattr(client, name, _MISSING)
    except _CLIENT_ERRORS:
        return False
    if current is _MISSING:
        return False
    if current is False:
        return True
    if current is not True:
        return False
    try:
        setattr(client, name, False)
        return getattr(client, name) is False
    except _CLIENT_ERRORS:
        return False


def _max_redirects_disabled(client: object) -> bool:
    """Disable a client redirect budget, leaving zero further hops."""
    try:
        client.max_redirects = 0
        return client.max_redirects == 0
    except _CLIENT_ERRORS:
        return False


def _redirect_parameter(post: object) -> str | None:
    """Name the keyword that disables redirect following in a client call."""
    parameters = _signature_parameters(post)
    for name in REDIRECT_CONTROL_PARAMETERS:
        parameter = parameters.get(name)
        if parameter is not None and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return name
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    ):
        return "allow_redirects"
    return None


def enforce_transport_policy(http_client: object) -> str:
    """Pin automatic redirects off before any token-bearing request.

    The returned value names the call keyword that must be forced to False,
    or ``MANUAL_REDIRECT_CONTROL`` when the client declares manual handling.
    A client that advertises auto-following but cannot be configured, and a
    client that exposes no redirect control at all, are rejected before a
    token is sent. This policy is for historical REST only: the live Data
    Socket must use its own WebSocket policy.
    """
    get = getattr(http_client, "get", None)
    if not callable(get):
        raise ConfigError("http_client.get(url, headers) is required")
    declared = False
    for name in REDIRECT_CONTROL_ATTRIBUTES:
        if _has_attribute(http_client, name):
            declared = True
            if not _redirect_attribute_disabled(http_client, name):
                raise TransportPolicyError(TRANSPORT_POLICY_REASON)
    if _has_attribute(http_client, "max_redirects"):
        declared = True
        if not _max_redirects_disabled(http_client):
            raise TransportPolicyError(TRANSPORT_POLICY_REASON)
    parameter = _redirect_parameter(get)
    if parameter is not None:
        return parameter
    if declared:
        return MANUAL_REDIRECT_CONTROL
    raise TransportPolicyError(TRANSPORT_POLICY_REASON)


# Explicit alias for callers that describe the step as a check.
check_transport_policy = enforce_transport_policy


def _check_no_auto_follow(requested_url: str, result: object) -> None:
    """Reject a client result that already followed to a different URL."""
    try:
        history = getattr(result, "history", ())
    except _CLIENT_ERRORS:
        history = ()
    if history:
        raise TransportError(TRANSPORT_POLICY_REASON)
    try:
        final_url = getattr(result, "url", None)
    except _CLIENT_ERRORS:
        final_url = None
    if final_url is not None and str(final_url) != requested_url:
        raise TransportError(TRANSPORT_POLICY_REASON)


def _check_declared_size(headers: object, max_bytes: int) -> None:
    """Fail early when a response declares an oversized body."""
    declared = _header(headers, "content-length")
    if declared is not None and declared.strip().isdigit():
        if int(declared.strip()) > max_bytes:
            raise TransportError(f"response exceeds {max_bytes} bytes")


def _check_body_size(body: object, max_bytes: int) -> None:
    """Reject an already-materialised body that exceeds the byte limit."""
    if not isinstance(body, (bytes, bytearray)):
        raise TransportError("invalid response body")
    if len(body) > max_bytes:
        raise TransportError(f"response exceeds {max_bytes} bytes")


def _read_limited(handle: object, max_bytes: int) -> bytes:
    """Stream at most max_bytes from an injected response handle."""
    read = getattr(handle, "read", None)
    if not callable(read):
        raise TransportError("invalid response stream")
    payload = bytearray()
    while chunk := read(READ_CHUNK_SIZE):
        if not isinstance(chunk, (bytes, bytearray)):
            raise TransportError("invalid response stream")
        if len(payload) + len(chunk) > max_bytes:
            raise TransportError(f"response exceeds {max_bytes} bytes")
        payload.extend(chunk)
    return bytes(payload)


def _coerce_response(result: object, max_bytes: int) -> HttpResponse:
    """Convert an injected result to a bounded HttpResponse."""
    if isinstance(result, HttpResponse):
        _check_declared_size(result.headers, max_bytes)
        _check_body_size(result.body, max_bytes)
        return result
    headers = getattr(result, "headers", {})
    if not callable(getattr(headers, "items", None)):
        raise ConfigError("http_client.get must return HttpResponse")
    _check_declared_size(headers, max_bytes)
    body = _read_limited(result, max_bytes)
    status = getattr(result, "status", 200)
    if isinstance(status, bool) or not isinstance(status, int):
        raise ConfigError("http_client.get must return HttpResponse")
    return HttpResponse(status, body, headers)


def _call_get(
    get: Callable[..., object],
    url: str,
    headers: dict[str, str],
    timeout: float,
    redirect_control: str | None = None,
) -> object:
    """Use bounded timeouts and force automatic redirects off when accepted."""
    parameters = _signature_parameters(get)
    accepts_timeout = "timeout" in parameters or any(
        value.kind is inspect.Parameter.VAR_KEYWORD
        for value in parameters.values()
    )
    options: dict[str, object] = {}
    if accepts_timeout:
        options["timeout"] = timeout
    if redirect_control in REDIRECT_CONTROL_PARAMETERS:
        options[redirect_control] = False
    keyword_headers = "headers" in parameters or any(
        value.kind is inspect.Parameter.VAR_KEYWORD
        for value in parameters.values()
    )
    if keyword_headers:
        options["headers"] = headers
        return get(url, **options)
    return get(url, headers, **options)


def _build_query(config: FetchConfig, symbol: str, batch: DateRange) -> str:
    """Build the documented query string with exact percent-encoding."""
    params = (
        ("symbol", symbol),
        ("resolution", config.resolution),
        ("date_format", DEFAULT_DATE_FORMAT),
        ("range_from", batch.start),
        ("range_to", batch.end),
        ("cont_flag", DEFAULT_CONT_FLAG),
        ("oi_flag", str(config.oi_flag)),
    )
    return urlencode(params, quote_via=quote, safe="")


def _build_url(config: FetchConfig) -> str:
    """Build the one documented historical REST endpoint, without query."""
    return f"{config.base_url}{config.endpoint_path}"


def _build_request_url(
    config: FetchConfig, symbol: str, batch: DateRange
) -> str:
    """Build the exact GET target for one inclusive window."""
    return f"{_build_url(config)}?{_build_query(config, symbol, batch)}"


def _auth_headers(app_id: str, token: str) -> dict[str, str]:
    """Build a fresh ``app_id:access_token`` header, never stored or logged."""
    return {
        "Accept": "application/json",
        AUTH_HEADER_NAME: f"{app_id}:{token}",
    }


def _validate_app_id(app_id: object) -> str:
    """Validate the caller-supplied FYERS app id without echoing it."""
    if not isinstance(app_id, str) or not app_id or app_id != app_id.strip():
        raise ConfigError("app_id must be a non-empty string")
    if any(
        ord(char) < 0x20 or ord(char) == 0x7F or char.isspace() or char == ":"
        for char in app_id
    ):
        raise ConfigError("app_id contains invalid characters")
    return app_id


def _validate_token(token: object) -> str:
    """Validate the caller-supplied access token without echoing it."""
    if not isinstance(token, str) or not token or token != token.strip():
        raise ConfigError("token must be a non-empty string")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in token):
        raise ConfigError("token contains control characters")
    return token


def _validate_bounds(config: FetchConfig) -> None:
    """Validate request-count, byte, retry and timeout bounds."""
    for name in ("max_days_per_request", "max_requests"):
        value = getattr(config, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"invalid {name}")
    if config.max_days_per_request > DEFAULT_MAX_DAYS:
        raise ConfigError("max_days_per_request is too large")
    if isinstance(config.max_bytes, bool) or not isinstance(
        config.max_bytes, int
    ):
        raise ConfigError("invalid max_bytes")
    if not 1 <= config.max_bytes <= MAX_RESPONSE_BYTES:
        raise ConfigError("invalid max_bytes")
    retries = config.max_rate_limit_retries
    if (
        isinstance(retries, bool)
        or not isinstance(retries, int)
        or not 0 <= retries <= MAX_RATE_LIMIT_RETRIES
    ):
        raise ConfigError("invalid max_rate_limit_retries")
    if (
        isinstance(config.timeout_seconds, bool)
        or not isinstance(config.timeout_seconds, (int, float))
        or not math.isfinite(config.timeout_seconds)
        or not 0 < config.timeout_seconds <= MAX_TIMEOUT_SECONDS
    ):
        raise ConfigError("invalid timeout_seconds")


def _validate_config(config: FetchConfig) -> FetchConfig:
    """Validate configuration and return its normalised copy."""
    if not isinstance(config, FetchConfig):
        raise ConfigError("config must be a FetchConfig")
    base_url = _validate_base_url(config.base_url)
    if config.endpoint_path != HISTORICAL_PATH:
        raise ConfigError("invalid endpoint_path")
    if config.resolution not in VALID_RESOLUTIONS:
        raise ConfigError("invalid resolution")
    if isinstance(config.oi_flag, bool) or config.oi_flag not in VALID_OI_FLAGS:
        raise ConfigError("invalid oi_flag")
    _validate_bounds(config)
    if config.exchange_timezone != DEFAULT_TIMEZONE:
        raise ConfigError("invalid exchange_timezone")
    source = config.expected_sessions
    if source is not None and not callable(source):
        if not is_verified_calendar(source) and (
            isinstance(source, (str, bytes)) or not isinstance(source, Sequence)
        ):
            raise ConfigError("invalid expected_sessions")
    if config.raw_dir is not None and not isinstance(config.raw_dir, Path):
        raise ConfigError("raw_dir must be a Path")
    retries = config.max_rate_limit_retries
    return FetchConfig(
        base_url=base_url,
        endpoint_path=config.endpoint_path,
        resolution=config.resolution,
        oi_flag=config.oi_flag,
        timeout_seconds=float(config.timeout_seconds),
        max_bytes=config.max_bytes,
        max_rate_limit_retries=retries,
        max_days_per_request=config.max_days_per_request,
        exchange_timezone=config.exchange_timezone,
        expected_sessions=config.expected_sessions,
        raw_dir=config.raw_dir,
        max_requests=config.max_requests,
    )


def iter_batches(start: str, end: str, max_days: int) -> tuple[DateRange, ...]:
    """Split an inclusive ISO date range into non-overlapping windows."""
    first = date.fromisoformat(_validate_date(start, "start"))
    last = date.fromisoformat(_validate_date(end, "end"))
    if first > last:
        raise ConfigError("start is after end")
    if (
        isinstance(max_days, bool)
        or not isinstance(max_days, int)
        or max_days < 1
    ):
        raise ConfigError("invalid max_days")
    batches: list[DateRange] = []
    cursor = first
    while cursor <= last:
        stop = min(cursor + timedelta(days=max_days - 1), last)
        batches.append(DateRange(cursor.isoformat(), stop.isoformat()))
        cursor = stop + timedelta(days=1)
    return tuple(batches)


def validate_instrument_id(value: object) -> str:
    """Validate an EXCHANGE:SYMBOL provider symbol, syntactically only."""
    if not isinstance(value, str) or _SYMBOL_RE.fullmatch(value) is None:
        raise InstrumentResolutionError("invalid provider instrument id")
    return value


def _resolve_instrument(resolver: KeyResolver, canonical_id: str) -> str:
    """Resolve a canonical identity through the caller-supplied callback."""
    if not callable(resolver):
        raise ConfigError("instrument resolver must be callable")
    if (
        not isinstance(canonical_id, str)
        or not canonical_id
        or canonical_id != canonical_id.strip()
    ):
        raise ConfigError("invalid canonical id")
    return validate_instrument_id(resolver(canonical_id))


def _request(
    http_client: object,
    url: str,
    config: FetchConfig,
    symbol: str,
    batch: DateRange,
    app_id: str,
    token: str,
    redirect_control: str | None = None,
) -> tuple[HttpResponse, RequestRecord]:
    """Issue one authenticated GET with redirect and transport safeguards."""
    get = getattr(http_client, "get", None)
    if not callable(get):
        raise ConfigError("http_client.get(url, headers) is required")
    host, path, _query = _parse_secure_url(url, "request url", allow_query=True)
    if host != ALLOWED_HOST or path != config.endpoint_path:
        raise TransportError("disallowed redirect target")
    expected_url = _build_request_url(config, symbol, batch)
    if url != expected_url:
        raise TransportError("disallowed redirect target")
    requester = _validate_app_id(app_id)
    secret = _validate_token(token)
    control = (
        enforce_transport_policy(http_client)
        if redirect_control is None
        else redirect_control
    )
    query = _build_query(config, symbol, batch)
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        headers = _auth_headers(requester, secret)
        try:
            result = _call_get(
                get, current, headers, config.timeout_seconds, control
            )
            _check_no_auto_follow(current, result)
            response = _coerce_response(result, config.max_bytes)
        except TransportError:
            raise
        except _CLIENT_ERRORS as exc:
            # Suppress the original exception: its message may contain the
            # app id, token or Authorization header supplied by the caller.
            raise TransportError(_transport_reason(exc)) from None
        if response.status not in REDIRECT_STATUSES:
            record = RequestRecord(current, query, tuple(sorted(headers)))
            return response, record
        location = _header(response.headers, "location")
        if location is None:
            record = RequestRecord(current, query, tuple(sorted(headers)))
            return response, record
        current = _validate_redirect(location, current)
    raise TransportError("too many redirects")


def _safe_transport_reason(reason: object) -> str:
    """Allow only adapter-authored reasons to travel with a failure."""
    if not isinstance(reason, str):
        return "transport failure"
    if reason in TRANSPORT_REASONS or _SIZE_REASON_RE.fullmatch(reason):
        return reason
    return "transport failure"


def _transport_response(reason: str) -> HttpResponse:
    """Represent a sanitised transport failure without client-supplied data."""
    safe = _safe_transport_reason(reason)
    return HttpResponse(TRANSPORT_STATUS, b"", {TRANSPORT_REASON_HEADER: safe})


def _fetch_batch(
    http_client: object,
    url: str,
    config: FetchConfig,
    symbol: str,
    batch: DateRange,
    app_id: str,
    token: str,
    redirect_control: str,
) -> tuple[HttpResponse, RequestRecord]:
    """Fetch one URL with bounded, rate-limit-only retries."""
    attempts = 0
    while True:
        try:
            response, request = _request(
                http_client,
                url,
                config,
                symbol,
                batch,
                app_id,
                token,
                redirect_control,
            )
        except TransportError as exc:
            request = RequestRecord(
                url, _build_query(config, symbol, batch), ("Accept",)
            )
            return _transport_response(exc.reason), request
        failure = _classify_response(response)
        if failure is None or failure[0] is not FailureClass.RATE_LIMIT:
            return response, request
        if attempts >= config.max_rate_limit_retries:
            return response, request
        attempts += 1


def _retry_after(headers: Mapping[str, str]) -> int | None:
    """Parse a non-negative Retry-After header when present."""
    raw = headers.get("Retry-After", headers.get("retry-after"))
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _strict_json_loads(text: str) -> object:
    """Parse JSON, rejecting duplicate object keys at every level."""
    return json.loads(text, object_pairs_hook=reject_duplicate_keys)


def _error_fields(body: bytes) -> tuple[int | None, str]:
    """Extract a provider code and message without leaking headers."""
    try:
        payload = _strict_json_loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, ""
    if not isinstance(payload, dict):
        return None, ""
    code = payload.get("code")
    message = payload.get("message")
    return (
        code if isinstance(code, int) and not isinstance(code, bool) else None,
        message.lower() if isinstance(message, str) else "",
    )


def _is_rate_limit(
    status: int, code: int | None, message: str, retry_after: int | None
) -> bool:
    """Classify transport and provider signals as rate limiting."""
    words = ("rate limit", "too many requests", "throttl")
    return (
        status == 429
        or code == 429
        or any(word in message for word in words)
        or (
            retry_after is not None
            and (status >= 400 or code not in (None, 200))
        )
    )


def _classify_response(
    response: HttpResponse,
) -> tuple[FailureClass, str] | None:
    """Classify a failed response; return None for a successful one."""
    if response.status == TRANSPORT_STATUS:
        detail = _header(response.headers, TRANSPORT_REASON_HEADER)
        return (
            FailureClass.TRANSPORT_ERROR,
            _safe_transport_reason(detail) if detail else "transport failure",
        )
    retry = _retry_after(response.headers)
    code, message = _error_fields(response.body)
    if _is_rate_limit(response.status, code, message, retry):
        detail = f"http {response.status}; rate limited"
        return FailureClass.RATE_LIMIT, detail
    if not 200 <= response.status < 300:
        return FailureClass.HTTP_ERROR, f"http {response.status}"
    return None


def _extract_candles(payload: object) -> tuple[list[object], str]:
    """Extract the candle array from a successful FYERS payload."""
    if not isinstance(payload, dict):
        return [], "response is not an object"
    if payload.get("s") != "ok":
        return [], "response status is not ok"
    code = payload.get("code")
    if isinstance(code, bool) or not isinstance(code, int) or code != 200:
        return [], "response code is not 200"
    candles = payload.get("candles")
    if not isinstance(candles, list) or not candles:
        return [], "no candles"
    return candles, ""


def _market_date(raw: object, tz: ZoneInfo) -> tuple[int, str | None, str]:
    """Validate a Unix epoch and normalise it to an Asia/Kolkata date."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0, None, "invalid epoch"
    if not MIN_EPOCH <= raw <= MAX_EPOCH:
        return 0, None, "invalid epoch"
    try:
        datetime.fromtimestamp(raw, tz=UTC)
        local = datetime.fromtimestamp(raw, tz=tz)
    except (ValueError, OSError, OverflowError):
        return 0, None, "invalid epoch"
    return raw, local.date().isoformat(), ""


def _valid_price(raw: object) -> float | None:
    """Return a finite price, rejecting booleans and non-numeric values."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None


def classify_volume(raw: object) -> tuple[int | None, VolumeValidity]:
    """Validate volume as an exact non-negative count."""
    if raw is None:
        return None, VolumeValidity.MISSING
    if isinstance(raw, bool):
        return None, VolumeValidity.INVALID
    if isinstance(raw, int):
        if 0 <= raw <= MAX_VOLUME:
            return raw, VolumeValidity.VALID
        return None, VolumeValidity.INVALID
    if isinstance(raw, float):
        if (
            math.isfinite(raw)
            and 0 <= raw < MAX_EXACT_DOUBLE_INTEGER
            and raw.is_integer()
        ):
            return int(raw), VolumeValidity.VALID
    return None, VolumeValidity.INVALID


def classify_open_interest(
    raw: object, oi_flag: int
) -> tuple[int | None, OpenInterestValidity]:
    """Classify OI without ever fabricating an unavailable observation.

    With ``oi_flag=0`` no value is requested, so OI stays unavailable (None).
    With ``oi_flag=1`` a -1 sentinel is unavailable; other negative values,
    fractional values, booleans and values at or above 2**63 are invalid.
    The sentinel convention is documented but not live-verified.
    """
    if oi_flag == 0:
        validity = (
            OpenInterestValidity.UNAVAILABLE
            if raw is None
            else OpenInterestValidity.INVALID
        )
        return None, validity
    if raw is None or (
        isinstance(raw, (int, float))
        and not isinstance(raw, bool)
        and math.isfinite(raw)
        and raw == -1
    ):
        return None, OpenInterestValidity.UNAVAILABLE
    if isinstance(raw, bool):
        return None, OpenInterestValidity.INVALID
    if isinstance(raw, int) and 0 <= raw < MAX_OPEN_INTEREST:
        return raw, OpenInterestValidity.VALID
    if (
        isinstance(raw, float)
        and math.isfinite(raw)
        and 0 <= raw < MAX_EXACT_DOUBLE_INTEGER
        and raw.is_integer()
    ):
        return int(raw), OpenInterestValidity.VALID
    return None, OpenInterestValidity.INVALID


def _parse_row(
    row: object, config: FetchConfig, tz: ZoneInfo
) -> tuple[DailyCandle, str]:
    """Validate one candle row without dropping malformed rows silently."""
    width = 6 if config.oi_flag == 0 else 7
    if not isinstance(row, (list, tuple)) or len(row) != width:
        raise _RowError("row width mismatch")
    epoch, market_date, error = _market_date(row[0], tz)
    if error:
        raise _RowError(error)
    prices: list[float] = []
    for raw in row[1:5]:
        price = _valid_price(raw)
        if price is None:
            raise _RowError("invalid price", market_date)
        prices.append(price)
    opening, high, low, close = (prices[0], prices[1], prices[2], prices[3])
    if (
        low <= 0
        or close <= 0
        or high < low
        or low > min(opening, close)
        or max(opening, close) > high
    ):
        raise _RowError("invalid OHLC relationship", market_date)
    volume, volume_validity = classify_volume(row[5])
    if volume_validity is not VolumeValidity.VALID:
        reason = (
            "volume missing"
            if volume_validity is VolumeValidity.MISSING
            else "invalid volume"
        )
        raise _RowError(reason, market_date, volume_validity.value)
    oi, oi_validity = classify_open_interest(
        row[6] if width == 7 else None, config.oi_flag
    )
    if oi_validity is OpenInterestValidity.INVALID:
        raise _RowError("invalid open interest", market_date)
    candle = DailyCandle(
        market_date,  # type: ignore[arg-type]
        epoch,
        opening,
        high,
        low,
        close,
        volume,  # type: ignore[arg-type]
        volume_validity,
        oi,
        oi_validity,
    )
    return candle, market_date  # type: ignore[return-value]


def _resolve_expected(
    source: CalendarSource,
    start: str,
    end: str,
) -> tuple[tuple[str, ...], bool, list[str]]:
    """Return (expected dates, calendar_verified, errors).

    Only a ``VerifiedSessionCalendar`` whose verified artifact covers the
    requested window may set ``calendar_verified=True``. A plain sequence or
    callable is accepted for missing-date reporting only and is never a
    completeness claim. Weekdays are never inferred.
    """
    if is_verified_calendar(source):
        low, high = source.market_date_range  # type: ignore[union-attr]
        if not low <= start <= end <= high:
            return (), False, ["verified calendar does not cover range"]
        try:
            sessions = source.sessions_between(  # type: ignore[union-attr]
                start, end
            )
        except (ValueError, TypeError):
            return (), False, ["invalid verified calendar"]
        return sessions, True, []
    if source is None:
        return (), False, []
    values = source(start, end) if callable(source) else source
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        return (), False, ["invalid expected sessions"]
    errors: list[str] = []
    sessions_list: list[str] = []
    for value in values:
        if not _is_date(value) or not start <= value <= end:
            errors.append("invalid expected session")
            continue
        sessions_list.append(value)
    if len(set(sessions_list)) != len(sessions_list):
        errors.append("duplicate expected sessions")
    return tuple(sorted(set(sessions_list))), False, errors


def _collect_records(
    results: Sequence[_BatchResult],
    config: FetchConfig,
    tz: ZoneInfo,
    *,
    start: str,
    end: str,
    verified_sessions: frozenset[str] | None = None,
) -> tuple[list[DailyCandle], list[str], list[Rejection]]:
    """Validate all raw responses and collect explicit rejections.

    A candle outside its batch window or the overall request window is never
    accepted. With a verified calendar in effect, a candle outside the
    verified session set is also rejected.
    """
    records: list[DailyCandle] = []
    sessions: list[str] = []
    rejections: list[Rejection] = []
    last_epoch: int | None = None
    for batch_index, result in enumerate(results):
        failure = _classify_response(result.response)
        if failure is not None:
            failure_class, detail = failure
            if failure_class is FailureClass.RATE_LIMIT:
                reason = "rate limited"
            elif failure_class is FailureClass.TRANSPORT_ERROR:
                reason = "transport error"
            else:
                reason = "http error"
            rejections.append(
                Rejection(
                    reason,
                    failure_class,
                    batch_index=batch_index,
                    detail=detail,
                )
            )
            continue
        try:
            payload = _strict_json_loads(result.response.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            rejections.append(
                Rejection(
                    "malformed response",
                    FailureClass.MALFORMED_RESPONSE,
                    batch_index=batch_index,
                )
            )
            continue
        candles, error = _extract_candles(payload)
        if error:
            rejections.append(Rejection(error, batch_index=batch_index))
            continue
        for row_index, row in enumerate(candles):
            try:
                candle, session = _parse_row(row, config, tz)
            except _RowError as exc:
                rejections.append(
                    Rejection(
                        exc.reason,
                        batch_index=batch_index,
                        row_index=row_index,
                        detail=exc.detail,
                    )
                )
                if exc.session is not None:
                    sessions.append(exc.session)
                continue
            if last_epoch is not None and candle.epoch <= last_epoch:
                rejections.append(
                    Rejection(
                        "non-chronological candles",
                        batch_index=batch_index,
                        row_index=row_index,
                        detail=str(candle.epoch),
                    )
                )
                sessions.append(session)
                continue
            if not (
                result.batch.start <= session <= result.batch.end
                and start <= session <= end
            ):
                rejections.append(
                    Rejection(
                        "out-of-range candle",
                        batch_index=batch_index,
                        row_index=row_index,
                        detail=session,
                    )
                )
                continue
            if (
                verified_sessions is not None
                and session not in verified_sessions
            ):
                rejections.append(
                    Rejection(
                        "unexpected session",
                        batch_index=batch_index,
                        row_index=row_index,
                        detail=session,
                    )
                )
                continue
            last_epoch = candle.epoch
            sessions.append(session)
            records.append(candle)
    return records, sessions, rejections


def _safe_name(canonical_id: str) -> str:
    """Build a deterministic, collision-resistant file stem."""
    cleaned = re.sub(r"[^A-Za-z0-9._:-]", "_", canonical_id) or "UNKNOWN_ID"
    suffix = sha256_hex(canonical_id.encode("utf-8"))[:16]
    return f"{cleaned}_{suffix}"


def _raw_name(canonical_id: str, index: int, digest: str) -> str:
    """Build the deterministic raw response filename."""
    return f"{_safe_name(canonical_id)}_{index:04d}_{digest}.json"


def _manifest_name(canonical_id: str) -> str:
    """Build the deterministic manifest filename."""
    return f"{_safe_name(canonical_id)}.manifest.json"


def _digest_name(file_name: str, canonical_id: str) -> str:
    """Extract the digest embedded in a raw filename."""
    prefix = f"{_safe_name(canonical_id)}_"
    if not file_name.startswith(prefix) or not file_name.endswith(".json"):
        raise ReplayError("invalid raw filename")
    return file_name[len(prefix) : -len(".json")].rsplit("_", 1)[-1]


def _assemble_outcome(
    *,
    canonical_id: str,
    provider_instrument_id: str,
    start: str,
    end: str,
    config: FetchConfig,
    results: Sequence[_BatchResult],
    evidence: CalendarEvidence | None = None,
) -> FetchOutcome:
    """Assemble one deterministic outcome shared by fetch and replay."""
    tz = ZoneInfo(config.exchange_timezone)
    if evidence is None:
        evidence = _resolve_expected(config.expected_sessions, start, end)
    expected, calendar_verified, errors = evidence
    records, sessions, rejections = _collect_records(
        results,
        config,
        tz,
        start=start,
        end=end,
        verified_sessions=(frozenset(expected) if calendar_verified else None),
    )
    counts = Counter(sessions)
    for session in sorted(counts):
        if counts[session] > 1:
            rejections.append(Rejection("duplicate date", detail=session))
    accepted = tuple(
        sorted(
            (row for row in records if counts[row.market_date] == 1),
            key=lambda row: row.market_date,
        )
    )
    rejections.extend(Rejection(error) for error in errors)
    missing = tuple(sorted(set(expected) - set(sessions)))
    if rejections:
        status = OutcomeStatus.REJECTED.value
    elif not calendar_verified:
        # A plain list or callable is not a calendar. No weekday or single
        # date assertion may ever be promoted to COMPLETE or PARTIAL.
        status = OutcomeStatus.PARSED_NOT_RECONCILED.value
    elif missing:
        status = OutcomeStatus.PARTIAL.value
    else:
        status = OutcomeStatus.COMPLETE.value
    batches = tuple(
        BatchRecord(
            index=index,
            start=result.batch.start,
            end=result.batch.end,
            status=result.response.status,
            digest=sha256_hex(result.response.body),
            file_name=_raw_name(
                canonical_id, index, sha256_hex(result.response.body)
            ),
            request=result.request,
            retry_after=_retry_after(result.response.headers),
        )
        for index, result in enumerate(results)
    )
    return FetchOutcome(
        status=status,
        canonical_id=canonical_id,
        provider_instrument_id=provider_instrument_id,
        requested_start=start,
        requested_end=end,
        batches=batches,
        records=accepted,
        rejections=tuple(rejections),
        missing_dates=missing,
        raw_digests=tuple(batch.digest for batch in batches),
        raw_bodies=tuple(result.response.body for result in results),
    )


def _open_root(directory: Path) -> int:
    """Open a raw directory as a pinned descriptor without symlinks."""
    try:
        return os.open(
            directory,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError as exc:
        raise ReplayError("raw directory unavailable") from exc


def _write_object(root_fd: int, name: str, content: bytes) -> None:
    """Write and sync one raw object inside the pinned directory."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(name, flags, 0o600, dir_fd=root_fd)
    try:
        view = memoryview(content)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_object(root_fd: int, name: str) -> bytes:
    """Read one regular raw object through the pinned descriptor."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(name, flags, dir_fd=root_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ReplayError("raw object is not a regular file")
        payload = bytearray()
        while chunk := os.read(fd, READ_CHUNK_SIZE):
            if len(payload) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ReplayError("raw object is too large")
            payload.extend(chunk)
        return bytes(payload)
    finally:
        os.close(fd)


def _calendar_block(source: CalendarSource, expected: tuple[str, ...]) -> dict:
    """Record calendar provenance, or an explicit ABSENT disposition."""
    if is_verified_calendar(source):
        origin = _verified_calendar.calendar_origin(source)
        return {
            "calendar_id": source.calendar_id,  # type: ignore[union-attr]
            "exchange": source.exchange,  # type: ignore[union-attr]
            "segment": source.segment,  # type: ignore[union-attr]
            "source_artifact_digest": (
                source.source_artifact_digest  # type: ignore[union-attr]
            ),
            "capture_manifest_digest": (
                source.capture_manifest_digest  # type: ignore[union-attr]
            ),
            "schema_version": source.schema_version,  # type: ignore[union-attr]
            "effective_version": (
                source.effective_version  # type: ignore[union-attr]
            ),
            "market_date_range": list(
                source.market_date_range  # type: ignore[union-attr]
            ),
            "timezone": source.timezone,  # type: ignore[union-attr]
            "sessions": list(source.sessions),  # type: ignore[union-attr]
            "expected_sessions": list(expected),
            "source_manifest_path": str(origin[0]) if origin else None,
            "source_artifact_root": str(origin[1]) if origin else None,
            "source_trust_root": str(origin[2])
            if origin and origin[2]
            else None,
            "verification_status": VERIFIED_STATUS,
        }
    return {
        "calendar_id": None,
        "exchange": None,
        "segment": None,
        "source_artifact_digest": None,
        "capture_manifest_digest": None,
        "schema_version": None,
        "effective_version": None,
        "market_date_range": None,
        "timezone": None,
        "sessions": [],
        "expected_sessions": list(expected),
        "source_manifest_path": None,
        "source_artifact_root": None,
        "source_trust_root": None,
        "verification_status": ABSENT_STATUS,
    }


def _manifest_payload(
    canonical_id: str,
    provider_instrument_id: str,
    config: FetchConfig,
    start: str,
    end: str,
    outcome: FetchOutcome,
    evidence: CalendarEvidence,
) -> dict:
    """Build the non-secret manifest used for deterministic replay."""
    expected, _verified, _errors = evidence
    return {
        "version": MANIFEST_VERSION,
        "digest_algorithm": DIGEST_ALGORITHM,
        "canonical_id": canonical_id,
        "provider_instrument_id": provider_instrument_id,
        "base_url": config.base_url,
        "endpoint_path": config.endpoint_path,
        "resolution": config.resolution,
        "date_format": DEFAULT_DATE_FORMAT,
        "cont_flag": DEFAULT_CONT_FLAG,
        "oi_flag": config.oi_flag,
        "max_days_per_request": config.max_days_per_request,
        "exchange_timezone": config.exchange_timezone,
        "calendar": _calendar_block(config.expected_sessions, expected),
        "max_requests": config.max_requests,
        REDIRECT_POLICY_KEY: True,
        "timeout_seconds": config.timeout_seconds,
        "max_bytes": config.max_bytes,
        "max_rate_limit_retries": config.max_rate_limit_retries,
        "requested_start": start,
        "requested_end": end,
        "batches": [
            {
                **asdict(batch),
                "request": {
                    "url": batch.request.url,
                    "query": batch.request.query,
                    "header_names": list(batch.request.header_names),
                },
            }
            for batch in outcome.batches
        ],
    }


def _persist_response(
    raw_dir: Path, canonical_id: str, index: int, body: bytes
) -> None:
    """Persist exact response bytes with a digest-bearing filename."""
    digest = sha256_hex(body)
    root_fd = _open_root(raw_dir)
    try:
        _write_object(root_fd, _raw_name(canonical_id, index, digest), body)
    finally:
        os.close(root_fd)


def fetch_daily(
    canonical_id: str,
    start: str,
    end: str,
    *,
    app_id: str,
    token: str,
    http_client: object,
    resolve_instrument_id: KeyResolver,
    config: FetchConfig | None = None,
    enable_network: bool = False,
) -> FetchOutcome:
    """Fetch and validate daily candles through an injected HTTP client.

    This is a read-only historical REST operation. ``app_id`` and ``token``
    are caller-supplied, used only to build the ``app_id:access_token``
    header, and never stored. There is no order, trade or account capability
    and no live provider is qualified by this call.
    """
    if enable_network is not True:
        raise NetworkDisabledError(
            "network access is disabled; set enable_network=True"
        )
    cfg = _validate_config(config if config is not None else FetchConfig())
    requester = _validate_app_id(app_id)
    secret = _validate_token(token)
    control = enforce_transport_policy(http_client)
    batches = iter_batches(start, end, cfg.max_days_per_request)
    if len(batches) > cfg.max_requests:
        raise ConfigError("too many batches requested")
    provider_id = _resolve_instrument(resolve_instrument_id, canonical_id)
    results: list[_BatchResult] = []
    for index, batch in enumerate(batches):
        url = _build_request_url(cfg, provider_id, batch)
        response, request = _fetch_batch(
            http_client,
            url,
            cfg,
            provider_id,
            batch,
            requester,
            secret,
            control,
        )
        if cfg.raw_dir is not None:
            cfg.raw_dir.mkdir(parents=True, exist_ok=True)
            _persist_response(cfg.raw_dir, canonical_id, index, response.body)
        results.append(_BatchResult(batch, request, response))
    evidence = _resolve_expected(cfg.expected_sessions, start, end)
    outcome = _assemble_outcome(
        canonical_id=canonical_id,
        provider_instrument_id=provider_id,
        start=start,
        end=end,
        config=cfg,
        results=results,
        evidence=evidence,
    )
    if cfg.raw_dir is not None:
        manifest = _manifest_payload(
            canonical_id, provider_id, cfg, start, end, outcome, evidence
        )
        content = (
            json.dumps(manifest, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8")
        root_fd = _open_root(cfg.raw_dir)
        try:
            _write_object(root_fd, _manifest_name(canonical_id), content)
        finally:
            os.close(root_fd)
    return outcome


def _require_members(
    value: Mapping[str, object],
    required: frozenset[str],
    label: str,
    optional: frozenset[str] = frozenset(),
) -> None:
    """Reject missing and unknown members in one versioned JSON object."""
    members = set(value)
    if not required <= members or not members <= required | optional:
        raise ReplayError(f"{label} members mismatch")


def _validate_manifest_members(entry: Mapping[str, object]) -> None:
    """Validate the exact top-level and calendar schema for this version."""
    _require_members(entry, _MANIFEST_MEMBERS, "manifest")
    block = entry.get("calendar")
    if not isinstance(block, dict):
        raise ReplayError("invalid calendar block")
    origins = (
        _CALENDAR_ORIGIN_MEMBERS
        if entry.get("version") == MANIFEST_VERSION
        else frozenset()
    )
    _require_members(block, _CALENDAR_MEMBERS | origins, "calendar")
    if not isinstance(block.get("expected_sessions"), list) or not all(
        isinstance(item, str) for item in block["expected_sessions"]
    ):
        raise ReplayError("invalid calendar expected sessions")


def _same_calendar(
    left: VerifiedSessionCalendar, right: VerifiedSessionCalendar
) -> bool:
    """Compare every authority-bearing field, excluding origin and token."""
    fields = (
        "calendar_id",
        "exchange",
        "segment",
        "timezone",
        "market_date_range",
        "sessions",
        "source_artifact_digest",
        "capture_manifest_digest",
        "schema_version",
        "effective_version",
        "verification_status",
    )
    return all(getattr(left, name) == getattr(right, name) for name in fields)


def _calendar_matches_block(
    calendar: VerifiedSessionCalendar, block: Mapping[str, object]
) -> bool:
    """Require an exact binding between verified artifacts and replay claims."""
    try:
        return (
            calendar.calendar_id == block["calendar_id"]
            and calendar.exchange == block["exchange"]
            and calendar.segment == block["segment"]
            and calendar.timezone == block["timezone"]
            and calendar.market_date_range == tuple(block["market_date_range"])
            and calendar.sessions == tuple(block["sessions"])
            and calendar.source_artifact_digest
            == block["source_artifact_digest"]
            and calendar.capture_manifest_digest
            == block["capture_manifest_digest"]
            and calendar.schema_version == block["schema_version"]
            and calendar.effective_version == block["effective_version"]
            and calendar.verification_status == block["verification_status"]
        )
    except (KeyError, TypeError):
        return False


def _verify_calendar_block(
    block: Mapping[str, object],
) -> VerifiedSessionCalendar:
    """Re-read and re-verify original artifacts; never stamp replay fields."""
    manifest_path = block.get("source_manifest_path")
    artifact_root = block.get("source_artifact_root")
    trust_root = block.get("source_trust_root")
    if (
        not isinstance(manifest_path, str)
        or not manifest_path
        or not isinstance(artifact_root, str)
        or not artifact_root
        or (trust_root is not None and not isinstance(trust_root, str))
    ):
        raise ReplayError("calendar artifact origin is incomplete")
    try:
        calendar = _verified_calendar.verify_session_calendar(
            Path(manifest_path),
            Path(artifact_root),
            trust_root=Path(trust_root) if trust_root is not None else None,
        )
    except (OSError, TypeError, ValueError) as exc:
        raise ReplayError("calendar verification failed") from exc
    if not _calendar_matches_block(calendar, block):
        raise ReplayError("calendar binding mismatch")
    return calendar


def _replay_calendar(
    entry: Mapping[str, object],
    expected_sessions: object,
    start: str,
    end: str,
) -> tuple[CalendarSource, CalendarEvidence]:
    """Re-verify calendar artifacts and reject replacements or downgrades."""
    block = entry.get("calendar")
    if not isinstance(block, dict):
        raise ReplayError("invalid calendar block")
    status = block.get("verification_status")
    version = entry.get("version")
    if status == VERIFIED_STATUS:
        calendar: VerifiedSessionCalendar | None = None
        if version == MANIFEST_VERSION:
            calendar = _verify_calendar_block(block)
        elif is_verified_calendar(
            expected_sessions
        ) and _calendar_matches_block(expected_sessions, block):
            # FYERS v1 already has exact query/URL evidence. An independently
            # supplied calendar can bind that evidence only after its own
            # original artifacts pass another full verification pass.
            origin = _verified_calendar.calendar_origin(expected_sessions)
            if origin is not None:
                try:
                    calendar = _verified_calendar.verify_session_calendar(
                        origin[0], origin[1], trust_root=origin[2]
                    )
                except (OSError, TypeError, ValueError) as exc:
                    raise ReplayError("calendar verification failed") from exc
                if not _same_calendar(
                    calendar, expected_sessions
                ) or not _calendar_matches_block(calendar, block):
                    raise ReplayError("calendar binding mismatch")
        elif is_verified_calendar(expected_sessions):
            raise ReplayError("calendar mismatch")
        if calendar is not None:
            evidence = _resolve_expected(calendar, start, end)
            if (
                not evidence[1]
                or tuple(block["expected_sessions"]) != evidence[0]
            ):
                raise ReplayError("stored calendar does not match replay range")
            if expected_sessions is None:
                # Origin paths in a mutable manifest are evidence, not an
                # independent trust anchor. Keep self-contained replay readable
                # without letting a substituted source mint completeness.
                return calendar, (evidence[0], False, evidence[2])
            if not is_verified_calendar(expected_sessions):
                raise ReplayError("calendar mismatch")
            if not _same_calendar(expected_sessions, calendar):
                raise ReplayError("calendar mismatch")
            return calendar, evidence
        # Without an original origin or an exact independently verified
        # calendar, legacy raw data remains readable but unreconciled.
        legacy_source = (
            expected_sessions
            if expected_sessions is not None
            else tuple(block["expected_sessions"])
        )
        legacy = _resolve_expected(legacy_source, start, end)
        return legacy_source, (legacy[0], False, legacy[2])
    if status == ABSENT_STATUS:
        if version == MANIFEST_VERSION and any(
            block.get(name) is not None for name in _CALENDAR_ORIGIN_MEMBERS
        ):
            raise ReplayError("invalid absent calendar origin")
        if is_verified_calendar(expected_sessions):
            raise ReplayError("calendar mismatch")
        evidence = (
            _resolve_expected(expected_sessions, start, end)
            if expected_sessions is not None
            else ((), False, [])
        )
        return expected_sessions, evidence
    raise ReplayError("invalid calendar disposition")


def _config_from_manifest(
    entry: object,
    raw_dir: Path,
    expected_sessions: object,
    start: str,
    end: str,
) -> tuple[FetchConfig, CalendarEvidence]:
    """Reconstruct validation parameters from a verified manifest."""
    if not isinstance(entry, dict):
        raise ReplayError("invalid manifest")
    resolved, evidence = _replay_calendar(entry, expected_sessions, start, end)
    try:
        config = FetchConfig(
            base_url=entry["base_url"],
            endpoint_path=entry["endpoint_path"],
            resolution=entry["resolution"],
            oi_flag=entry["oi_flag"],
            max_days_per_request=entry["max_days_per_request"],
            exchange_timezone=entry["exchange_timezone"],
            expected_sessions=resolved,
            raw_dir=raw_dir,
            max_requests=entry["max_requests"],
            timeout_seconds=entry["timeout_seconds"],
            max_bytes=entry["max_bytes"],
            max_rate_limit_retries=entry["max_rate_limit_retries"],
        )
    except (KeyError, TypeError) as exc:
        raise ReplayError("incomplete manifest") from exc
    return _validate_config(config), evidence


def _replay_batch(
    root_fd: int,
    canonical_id: str,
    index: int,
    entry: object,
    config: FetchConfig,
    symbol: str,
    expected_batch: DateRange,
    version: int,
) -> _BatchResult:
    """Verify one response and its canonical query/URL/window binding."""
    if not isinstance(entry, dict):
        raise ReplayError("invalid batch entry")
    optional = (
        frozenset()
        if version == MANIFEST_VERSION
        else frozenset({"retry_after"})
    )
    _require_members(
        entry,
        (_BATCH_MEMBERS | frozenset({"request"})) - optional,
        "batch",
        optional,
    )
    if (
        type(entry.get("index")) is not int
        or entry.get("index") != index
        or entry.get("start") != expected_batch.start
        or entry.get("end") != expected_batch.end
    ):
        raise ReplayError("batch schedule mismatch")
    status = entry.get("status")
    retry = entry.get("retry_after")
    if type(status) is not int or (
        retry is not None and (type(retry) is not int or retry < 0)
    ):
        raise ReplayError("invalid batch metadata")
    request_entry = entry.get("request")
    if not isinstance(request_entry, dict):
        raise ReplayError("invalid request metadata")
    _require_members(request_entry, _FYERS_REQUEST_MEMBERS, "request")
    query = request_entry.get("query")
    if not isinstance(query, str):
        raise ReplayError("invalid request metadata")
    expected_query = _build_query(config, symbol, expected_batch)
    if query != expected_query:
        raise ReplayError("request query mismatch")
    header_names = request_entry.get("header_names")
    if not isinstance(header_names, list) or not all(
        isinstance(item, str) for item in header_names
    ):
        raise ReplayError("invalid request metadata")
    if tuple(sorted(header_names)) != ("Accept", AUTH_HEADER_NAME):
        raise ReplayError("request header mismatch")
    url = request_entry.get("url")
    if url != _build_request_url(config, symbol, expected_batch):
        raise ReplayError("request url mismatch")
    name = entry.get("file_name")
    if not isinstance(name, str) or _RAW_NAME_RE.fullmatch(name) is None:
        raise ReplayError("invalid raw filename")
    try:
        body = _read_object(root_fd, name)
    except OSError as exc:
        raise ReplayError("raw response is unreadable") from exc
    digest = sha256_hex(body)
    if digest != entry.get("digest") or name != _raw_name(
        canonical_id, index, digest
    ):
        raise ReplayError("raw digest mismatch")
    headers = {"Retry-After": str(retry)} if retry is not None else {}
    record = RequestRecord(url, query, tuple(sorted(header_names)))
    return _BatchResult(
        expected_batch, record, HttpResponse(status, body, headers)
    )


def replay_daily(
    raw_dir: Path,
    *,
    canonical_id: str,
    expected_sessions: CalendarSource = None,
) -> FetchOutcome:
    """Replay raw bytes only after manifest and artifact integrity checks."""
    if not isinstance(raw_dir, Path):
        raise ReplayError("raw_dir must be a Path")
    if not isinstance(canonical_id, str) or not canonical_id:
        raise ReplayError("invalid canonical id")
    root_fd = _open_root(raw_dir)
    try:
        try:
            manifest = _strict_json_loads(
                _read_object(root_fd, _manifest_name(canonical_id)).decode(
                    "utf-8"
                )
            )
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ReplayError("manifest is unreadable") from exc
        if not isinstance(manifest, dict):
            raise ReplayError("invalid manifest")
        version = manifest.get("version")
        if (
            type(version) is not int
            or version not in (LEGACY_MANIFEST_VERSION, MANIFEST_VERSION)
            or manifest.get("digest_algorithm") != DIGEST_ALGORITHM
            or manifest.get("canonical_id") != canonical_id
            or manifest.get(REDIRECT_POLICY_KEY) is not True
            or manifest.get("date_format") != DEFAULT_DATE_FORMAT
            or manifest.get("cont_flag") != DEFAULT_CONT_FLAG
        ):
            raise ReplayError("manifest identity mismatch")
        _validate_manifest_members(manifest)
        try:
            start = _validate_date(
                manifest.get("requested_start"), "requested_start"
            )
            end = _validate_date(manifest.get("requested_end"), "requested_end")
            symbol = validate_instrument_id(
                manifest.get("provider_instrument_id")
            )
        except ConfigError as exc:
            raise ReplayError("invalid manifest request identity") from exc
        config, evidence = _config_from_manifest(
            manifest, raw_dir, expected_sessions, start, end
        )
        entries = manifest.get("batches")
        if not isinstance(entries, list):
            raise ReplayError("invalid manifest batches")
        try:
            schedule = iter_batches(start, end, config.max_days_per_request)
        except ConfigError as exc:
            raise ReplayError("invalid batch schedule") from exc
        if len(schedule) > config.max_requests or len(entries) != len(schedule):
            raise ReplayError("batch schedule mismatch")
        results = [
            _replay_batch(
                root_fd,
                canonical_id,
                index,
                entry,
                config,
                symbol,
                schedule[index],
                version,
            )
            for index, entry in enumerate(entries)
        ]
    finally:
        os.close(root_fd)
    return _assemble_outcome(
        canonical_id=canonical_id,
        provider_instrument_id=symbol,
        start=start,
        end=end,
        config=config,
        results=results,
        evidence=evidence,
    )
