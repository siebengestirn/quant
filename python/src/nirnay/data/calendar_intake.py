"""One-way calendar intake from rich documents to verified/engine forms.

A ``CalendarDocument`` (the rich point-in-time contract) is converted into
the date-only verified-calendar manifest+artifact pair consumed by
``verify_session_calendar``, and into the C++ engine calendar envelope.
Anything these date-only forms cannot faithfully represent (special or
early-closure sessions, halts, mixed exchanges/segments, duplicate dates)
is refused instead of being flattened or invented. Building a verified
pair proves internal consistency only; origin authenticity of an actual
exchange capture remains external (TD-041).
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from nirnay.data.exchange_calendar import CalendarDocument, CalendarSession
from nirnay.data.verified_calendar import (
    APPROVED_EXCHANGES,
    KNOWN_TIMEZONES,
    SCHEMA_VERSION,
    VerifiedSessionCalendar,
    verify_session_calendar,
)


def _canonical_bytes(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _trading_sessions(document: CalendarDocument) -> tuple[CalendarSession, ...]:
    if not isinstance(document, CalendarDocument):
        raise ValueError("document must be a CalendarDocument")
    if not document.sessions:
        raise ValueError("calendar document has no sessions")
    exchanges = {session.exchange for session in document.sessions}
    segments = {session.segment for session in document.sessions}
    if len(exchanges) != 1 or len(segments) != 1:
        raise ValueError("calendar document mixes exchanges or segments")
    dates = [session.session_date for session in document.sessions]
    if len(set(dates)) != len(dates):
        raise ValueError("calendar document contains duplicate session dates")
    trading = []
    for session in document.sessions:
        if session.holiday:
            continue
        if session.special_session or session.early_closure or session.halts:
            raise ValueError(
                "date-only calendar intake cannot represent special, "
                "early-closure or halted sessions"
            )
        trading.append(session)
    if not trading:
        raise ValueError("calendar document has no trading sessions")
    return tuple(sorted(trading, key=lambda item: item.session_date))


def verified_inputs_from_document(
    document: CalendarDocument,
    *,
    calendar_id: str,
    effective_version: str,
    timezone: str = "Asia/Kolkata",
    sessions_path: str = "sessions.json",
) -> tuple[dict, bytes]:
    """Build the exact verified-calendar manifest and artifact bytes."""
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        raise ValueError("calendar_id must be a non-empty string")
    if not isinstance(effective_version, str) or not effective_version.strip():
        raise ValueError("effective_version must be a non-empty string")
    if timezone not in KNOWN_TIMEZONES:
        raise ValueError(f"unknown timezone: {timezone!r}")
    trading = _trading_sessions(document)
    exchange = trading[0].exchange
    if exchange not in APPROVED_EXCHANGES:
        raise ValueError(f"unapproved exchange: {exchange!r}")
    all_dates = sorted(session.session_date for session in document.sessions)
    artifact_entries = [
        {"market_date": session.session_date, "session_digest": session.digest}
        for session in trading
    ]
    artifact_bytes = _canonical_bytes(artifact_entries)
    manifest = {
        "calendar_id": calendar_id,
        "exchange": exchange,
        "segment": trading[0].segment,
        "timezone": timezone,
        "market_date_range": [all_dates[0], all_dates[-1]],
        "sessions": [session.session_date for session in trading],
        "source_artifact_digest": hashlib.sha256(artifact_bytes).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "effective_version": effective_version,
        "verification_status": "VERIFIED",
        "sessions_path": sessions_path,
    }
    return manifest, artifact_bytes


def write_verified_calendar(
    document: CalendarDocument,
    out_dir: str | Path,
    *,
    calendar_id: str,
    effective_version: str,
    timezone: str = "Asia/Kolkata",
    sessions_path: str = "sessions.json",
    manifest_name: str = "calendar-manifest.json",
) -> VerifiedSessionCalendar:
    """Write a verified pair under ``out_dir`` and return the verified calendar."""
    root = Path(out_dir)
    if root.is_symlink():
        raise ValueError("calendar output directory must not be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    manifest, artifact_bytes = verified_inputs_from_document(
        document,
        calendar_id=calendar_id,
        effective_version=effective_version,
        timezone=timezone,
        sessions_path=sessions_path,
    )
    artifact_path = root / sessions_path
    manifest_path = root / manifest_name
    if artifact_path.exists() or manifest_path.exists():
        raise ValueError("calendar output already exists; refusing to overwrite")
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(artifact_bytes)
    manifest_path.write_bytes(_canonical_bytes(manifest))
    return verify_session_calendar(manifest_path, root)


def _instant_ms(value: str | None, field: str) -> int:
    if not isinstance(value, str):
        raise ValueError(f"{field} instant is required for engine intake")
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO UTC instant") from exc
    return int(moment.timestamp() * 1000)


def engine_calendar_from_document(
    document: CalendarDocument,
    *,
    calendar_id: str,
    source_class: str,
    timezone: str = "Asia/Kolkata",
) -> dict:
    """Build the C++ engine calendar envelope, refusing non-NSE forms."""
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        raise ValueError("calendar_id must be a non-empty string")
    if source_class not in {"SYNTHETIC_TEST", "EXCHANGE_CAPTURE"}:
        raise ValueError("source_class must be SYNTHETIC_TEST or EXCHANGE_CAPTURE")
    trading = _trading_sessions(document)
    first = trading[0]
    if first.exchange != "NSE" or first.segment != "NSE_EQ" or timezone != "Asia/Kolkata":
        raise ValueError("engine calendar intake supports only NSE_EQ Asia/Kolkata")
    sessions = []
    for session in trading:
        open_ms = _instant_ms(session.market_start, "market_start")
        close_ms = _instant_ms(session.market_end, "market_end")
        if close_ms <= open_ms:
            raise ValueError("market_end must follow market_start")
        sessions.append(
            {
                "session_id": f"NSE_EQ|{session.session_date}|NORMAL_OPEN",
                "market_date": session.session_date,
                "open_ms": open_ms,
                "close_ms": close_ms,
                "status": "NORMAL_OPEN",
            }
        )
    return {
        "schema_version": "exchange-calendar-v1",
        "calendar_id": calendar_id,
        "exchange": "NSE",
        "segment": "NSE_EQ",
        "timezone": "Asia/Kolkata",
        "source_class": source_class,
        "sessions": sessions,
    }
