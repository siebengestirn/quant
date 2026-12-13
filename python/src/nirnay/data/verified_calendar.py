"""Fail-closed verification of session calendars for completeness claims.

A plain Python list of dates, a callable, or a caller assertion is NOT a
verified calendar: any of them can declare an arbitrary single date complete.
A verified calendar exists only after the manifest and the exact artifact
bytes it identifies both pass every check in :func:`verify_session_calendar`.

A digest proves integrity, not origin: matching SHA-256 bytes show only that
the artifact is identical to the copy named by the manifest. They do not
authenticate the exchange or prove that a session list is the official one.

No official NSE calendar artifact is shipped in this release. Every date used
in tests is a labelled SYNTHETIC fixture. Any ``COMPLETE`` claim requires a
verified calendar; without one the honest disposition is ``UNVERIFIED``.

A verifier-only capability is held in a closure and stamped only by
:func:`verify_session_calendar`; direct construction with a ``VERIFIED`` status
and no matching capability is refused. This protects against accidental or
naive callers ONLY. It is NOT a security boundary: arbitrary in-process code
can use reflection or bypass ``__post_init__``. A true boundary requires a
separate verifier process holding the capability and returning only signed,
externally checked decisions.

Consequently ``COMPLETE`` here means "calendar-bound within the offline
adapter", NOT authenticated exchange truth. No adapter result from this build
may be used as provider or exchange qualification evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn

VERIFIED = "VERIFIED"
UNVERIFIED = "UNVERIFIED"
ABSENT = "ABSENT"

# Policy constants: another package may narrow, but never widen implicitly.
APPROVED_EXCHANGES: frozenset[str] = frozenset({"NSE", "BSE"})
KNOWN_TIMEZONES: frozenset[str] = frozenset(
    {"Asia/Kolkata", "Asia/Calcutta", "Etc/UTC", "UTC"}
)
SCHEMA_VERSION = "verified-calendar-v1"


def _build_capability() -> tuple[Any, Any]:
    """Hold the verifier capability in a closure, not a module global."""
    token = secrets.token_hex(16)

    def matches(value: object) -> bool:
        """Compare a candidate capability without raising on odd input."""
        if not isinstance(value, str) or not value.isascii():
            return False
        return secrets.compare_digest(value, token)

    def stamp() -> str:
        """Return the capability for the verifier function only."""
        return token

    return matches, stamp


_token_matches, _stamp_verifier = _build_capability()


_MANIFEST_FIELDS: frozenset[str] = frozenset(
    {
        "calendar_id",
        "exchange",
        "segment",
        "timezone",
        "market_date_range",
        "sessions",
        "source_artifact_digest",
        "schema_version",
        "effective_version",
        "verification_status",
        "sessions_path",
    }
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIMEZONE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+_-]*(?:/[A-Za-z0-9+_-]+)*$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _require_text(label: str, value: object) -> str:
    """Require a non-empty stripped string, returning it unchanged."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _is_iso_date(value: object) -> bool:
    """Return True only for a real ISO `YYYY-MM-DD` calendar date."""
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _require_digest(label: str, value: object) -> str:
    """Require a canonical lowercase 64-hex SHA-256 digest."""
    if not isinstance(value, str) or not _DIGEST_RE.fullmatch(value):
        raise ValueError(f"invalid SHA-256 digest for {label}")
    return value


def _market_range(value: object) -> tuple[str, str]:
    """Validate and return a two-element ISO market date range."""
    if not isinstance(value, tuple) or len(value) != 2:
        raise ValueError("market_date_range must be a (start, end) tuple")
    start, end = value
    if not _is_iso_date(start) or not _is_iso_date(end):
        raise ValueError("market_date_range must contain ISO dates")
    if start > end:
        raise ValueError("market_date_range start is after end")
    return start, end


def _checked_sessions(
    value: object, start: str, end: str, label: str
) -> tuple[str, ...]:
    """Require sorted, unique ISO dates, each inside the market range."""
    if not isinstance(value, tuple):
        raise ValueError(f"{label} must be a tuple of dates")
    for index, item in enumerate(value):
        if not _is_iso_date(item):
            raise ValueError(f"{label} contains a non-ISO date at {index}")
        if not start <= item <= end:
            raise ValueError(f"{label} date outside market_date_range: {item}")
        if index and value[index - 1] >= item:
            raise ValueError(
                f"{label} must be sorted and contain no duplicates"
            )
    return value


def _reject_duplicate_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    """Build a JSON object, rejecting duplicate keys instead of overwriting."""
    result: dict[str, object] = {}
    for key, item in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = item
    return result


def _reject_constant(value: str) -> NoReturn:
    """Reject non-finite JSON numbers such as NaN and Infinity."""
    raise ValueError(f"non-finite JSON value: {value}")


def _strict_json(payload: bytes, label: str) -> object:
    """Decode strict UTF-8 JSON with duplicate-key and constant rejection."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} is not UTF-8") from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {label}: {exc}") from exc


@dataclass(frozen=True)
class VerifiedSessionCalendar:
    """Immutable calendar from full manifest and artifact verification."""

    calendar_id: str
    exchange: str
    segment: str
    timezone: str
    market_date_range: tuple[str, str]
    sessions: tuple[str, ...]
    source_artifact_digest: str
    capture_manifest_digest: str
    schema_version: str
    effective_version: str
    verification_status: str = "VERIFIED"
    verification_token: str = ""
    # Origin locations are provenance, not calendar authority. They let an
    # offline replay read and verify the exact original artifacts again instead
    # of treating a serialized calendar block as proof of verification.
    source_manifest_path: Path | None = field(
        default=None, compare=False, repr=False
    )
    source_artifact_root: Path | None = field(
        default=None, compare=False, repr=False
    )
    source_trust_root: Path | None = field(
        default=None, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        """Fail closed on every malformed, unverified or forged field."""
        _require_text("calendar_id", self.calendar_id)
        _require_text("exchange", self.exchange)
        if self.exchange not in APPROVED_EXCHANGES:
            raise ValueError(f"unapproved exchange: {self.exchange!r}")
        _require_text("segment", self.segment)
        _require_text("timezone", self.timezone)
        if (
            not _TIMEZONE_RE.fullmatch(self.timezone)
            or self.timezone not in KNOWN_TIMEZONES
        ):
            raise ValueError(f"invalid or unknown timezone: {self.timezone!r}")
        start, end = _market_range(self.market_date_range)
        _checked_sessions(self.sessions, start, end, "sessions")
        _require_digest("source_artifact_digest", self.source_artifact_digest)
        _require_digest("capture_manifest_digest", self.capture_manifest_digest)
        _require_text("schema_version", self.schema_version)
        _require_text("effective_version", self.effective_version)
        if self.verification_status != VERIFIED:
            raise ValueError("verification_status is not VERIFIED")
        if not isinstance(self.verification_token, str):
            raise ValueError("verification_token must be a string")
        if not _token_matches(self.verification_token):
            raise ValueError("verification token is invalid")
        origins = (
            self.source_manifest_path,
            self.source_artifact_root,
            self.source_trust_root,
        )
        if any(
            item is not None and not isinstance(item, Path) for item in origins
        ):
            raise ValueError("calendar origin paths must be Paths or None")
        if (origins[0] is None) != (origins[1] is None):
            raise ValueError(
                "calendar manifest and artifact origins are paired"
            )
        if origins[0] is None and origins[2] is not None:
            raise ValueError("calendar trust root requires an artifact origin")

    def sessions_between(self, start: str, end: str) -> tuple[str, ...]:
        """Return verified sessions inside the inclusive [start, end] window."""
        if not _is_iso_date(start) or not _is_iso_date(end):
            raise ValueError("sessions_between requires ISO dates")
        if start > end:
            raise ValueError("sessions_between start is after end")
        return tuple(item for item in self.sessions if start <= item <= end)


def _read_bytes(path: Path, label: str) -> bytes:
    """Read exact bytes from disk, converting I/O errors to ValueError."""
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read {label}: {path}") from exc


def _relative_sessions_path(value: object) -> Path:
    """Return a safe POSIX-relative path, rejecting absolute/traversal input."""
    text = _require_text("sessions_path", value)
    if "\\" in text or "\x00" in text or _DRIVE_RE.fullmatch(text):
        raise ValueError(f"unsafe sessions_path: {text!r}")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"absolute or traversal sessions_path: {text!r}")
    return Path(*PurePosixPath(text).parts)


def _contained_path(path: Path, root: Path, label: str) -> Path:
    """Resolve a path and require it to be strictly inside an existing root."""
    try:
        resolved_root = root.resolve(strict=True)
        resolved_path = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot resolve {label}: {path}") from exc
    if resolved_path == resolved_root or not resolved_path.is_relative_to(
        resolved_root
    ):
        raise ValueError(f"{label} is outside its root: {path}")
    return resolved_path


def _manifest_range(value: object) -> tuple[str, str]:
    """Require a JSON two-item list for the manifest market date range."""
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("manifest market_date_range must be a two-item list")
    return _market_range(tuple(value))


def _manifest_sessions(value: object, start: str, end: str) -> tuple[str, ...]:
    """Convert the manifest session list to sorted, unique tuples."""
    if not isinstance(value, list):
        raise ValueError("manifest sessions must be a JSON list")
    return _checked_sessions(tuple(value), start, end, "manifest sessions")


def _manifest_fields(payload: bytes) -> dict[str, Any]:
    """Parse a manifest with exactly the required fields and safe values."""
    document = _strict_json(payload, "manifest")
    if not isinstance(document, dict):
        raise ValueError("manifest must be a JSON object")
    if set(document) != _MANIFEST_FIELDS:
        raise ValueError("manifest fields do not match the required field set")
    if document["verification_status"] != VERIFIED:
        raise ValueError("manifest verification_status is not VERIFIED")
    if (
        not isinstance(document["exchange"], str)
        or document["exchange"] not in APPROVED_EXCHANGES
    ):
        raise ValueError(f"unapproved exchange: {document['exchange']!r}")
    if (
        not isinstance(document["timezone"], str)
        or document["timezone"] not in KNOWN_TIMEZONES
    ):
        raise ValueError(f"unknown timezone: {document['timezone']!r}")
    for key in (
        "calendar_id",
        "exchange",
        "segment",
        "timezone",
        "schema_version",
        "effective_version",
        "verification_status",
    ):
        _require_text(key, document[key])
    start, end = _manifest_range(document["market_date_range"])
    _manifest_sessions(document["sessions"], start, end)
    _require_digest(
        "source_artifact_digest", document["source_artifact_digest"]
    )
    _relative_sessions_path(document["sessions_path"])
    return document


def _entry_date(entry: object, label: str) -> str:
    """Read one artifact entry as a date string or a market_date object."""
    if isinstance(entry, str):
        value = entry
    elif isinstance(entry, Mapping):
        value = entry.get("market_date")
    else:
        raise ValueError(f"unexpected {label} entry: {entry!r}")
    if not _is_iso_date(value):
        raise ValueError(f"invalid market date in {label}: {value!r}")
    return value


def _artifact_entries(payload: bytes) -> list[object]:
    """Parse a JSON list or JSONL artifact into its date-bearing entries."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("session artifact is not UTF-8") from exc
    if not text.strip():
        raise ValueError("session artifact is empty")
    if text.lstrip().startswith("["):
        entries = _strict_json(payload, "session artifact")
        if not isinstance(entries, list):
            raise ValueError("session artifact must be a JSON list or JSONL")
        return entries
    entries = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        entries.append(
            _strict_json(
                line.encode("utf-8"), f"session artifact line {number}"
            )
        )
    return entries


def _artifact_sessions(payload: bytes, start: str, end: str) -> tuple[str, ...]:
    """Extract and validate session dates present in the real artifact."""
    entries = _artifact_entries(payload)
    dates = tuple(_entry_date(entry, "session artifact") for entry in entries)
    return _checked_sessions(dates, start, end, "artifact sessions")


def verify_session_calendar(
    manifest_path: Path,
    artifact_root: Path,
    *,
    trust_root: Path | None = None,
) -> VerifiedSessionCalendar:
    """Verify a manifest against its artifact; return a calendar or fail."""
    if not isinstance(manifest_path, Path) or not isinstance(
        artifact_root, Path
    ):
        raise ValueError("manifest_path and artifact_root must be Paths")
    if trust_root is not None and not isinstance(trust_root, Path):
        raise ValueError("trust_root must be a Path or None")
    if trust_root is not None:
        _contained_path(manifest_path, trust_root, "manifest_path")
    manifest_bytes = _read_bytes(manifest_path, "manifest")
    document = _manifest_fields(manifest_bytes)
    relative = _relative_sessions_path(document["sessions_path"])
    artifact_path = _contained_path(
        artifact_root / relative, artifact_root, "sessions_path"
    )
    artifact_bytes = _read_bytes(artifact_path, "session artifact")
    artifact_digest = hashlib.sha256(artifact_bytes).hexdigest()
    if artifact_digest != document["source_artifact_digest"]:
        raise ValueError("source_artifact_digest does not match artifact bytes")
    start, end = _manifest_range(document["market_date_range"])
    artifact_sessions = _artifact_sessions(artifact_bytes, start, end)
    manifest_sessions = _manifest_sessions(document["sessions"], start, end)
    if artifact_sessions != manifest_sessions:
        raise ValueError("artifact sessions disagree with manifest sessions")
    return VerifiedSessionCalendar(
        calendar_id=document["calendar_id"],
        exchange=document["exchange"],
        segment=document["segment"],
        timezone=document["timezone"],
        market_date_range=_manifest_range(document["market_date_range"]),
        sessions=manifest_sessions,
        source_artifact_digest=document["source_artifact_digest"],
        capture_manifest_digest=hashlib.sha256(manifest_bytes).hexdigest(),
        schema_version=document["schema_version"],
        effective_version=document["effective_version"],
        verification_status=VERIFIED,
        verification_token=_stamp_verifier(),
        source_manifest_path=manifest_path.resolve(strict=True),
        source_artifact_root=artifact_root.resolve(strict=True),
        source_trust_root=(
            trust_root.resolve(strict=True) if trust_root is not None else None
        ),
    )


def calendar_origin(
    value: object,
) -> tuple[Path, Path, Path | None] | None:
    """Return artifact locations recorded by the verifier, when available.

    These locations are only hints for another full verification pass. They
    are deliberately excluded from calendar equality and are never sufficient
    to establish verification by themselves.
    """
    if not is_verified_calendar(value):
        return None
    manifest_path = value.source_manifest_path  # type: ignore[union-attr]
    artifact_root = value.source_artifact_root  # type: ignore[union-attr]
    trust_root = value.source_trust_root  # type: ignore[union-attr]
    if not isinstance(manifest_path, Path) or not isinstance(
        artifact_root, Path
    ):
        return None
    if trust_root is not None and not isinstance(trust_root, Path):
        return None
    return manifest_path, artifact_root, trust_root


def is_verified_calendar(value: object) -> bool:
    """Return True only for a stamped, approved, VERIFIED calendar.

    Direct construction cannot pass this predicate: the capability token is
    stamped only by verify_session_calendar. This is a naive-forgery barrier,
    not an in-process security boundary; see the module docstring.
    """
    if not isinstance(value, VerifiedSessionCalendar):
        return False
    if value.verification_status != VERIFIED:
        return False
    if value.exchange not in APPROVED_EXCHANGES:
        return False
    return _token_matches(value.verification_token)


def calendar_disposition(value: object) -> str:
    """Classify a calendar value as VERIFIED, UNVERIFIED or ABSENT."""
    if value is None:
        return ABSENT
    if is_verified_calendar(value):
        return VERIFIED
    return UNVERIFIED
