"""Calendar intake builder tests (synthetic documents only)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from nirnay.data.calendar_intake import (
    engine_calendar_from_document,
    verified_inputs_from_document,
    write_verified_calendar,
)
from nirnay.data.exchange_calendar import CalendarDocument, CalendarSession
from nirnay.data.verified_calendar import (
    is_verified_calendar,
    verify_session_calendar,
)


def _session(
    day: str,
    *,
    exchange: str = "NSE",
    segment: str = "NSE_EQ",
    holiday: bool = False,
    special: bool = False,
) -> CalendarSession:
    digest = hashlib.sha256(f"session-{day}-{exchange}".encode()).hexdigest()
    return CalendarSession(
        exchange=exchange,
        segment=segment,
        session_date=day,
        preopen_start=None,
        preopen_end=None,
        market_start=None if holiday else f"{day}T09:15:00Z",
        market_end=None if holiday else f"{day}T15:30:00Z",
        closing_session=None,
        auction_sessions=(),
        special_session=special,
        early_closure=False,
        holiday=holiday,
        halts=(),
        source_reference="synthetic-calendar-fixture",
        captured_at="2026-01-01T00:00:00Z",
        digest=digest,
    )


def _document(sessions: tuple[CalendarSession, ...]) -> CalendarDocument:
    return CalendarDocument(
        schema_version="exchange-calendar-v1",
        source_reference="synthetic-calendar-fixture",
        captured_at="2026-01-01T00:00:00Z",
        digest="d" * 64,
        sessions=sessions,
    )


def _normal_document() -> CalendarDocument:
    return _document(
        (
            _session("2026-01-05"),
            _session("2026-01-06", holiday=True),
            _session("2026-01-07"),
        )
    )


def test_verified_pair_round_trips_and_excludes_holidays(tmp_path: Path):
    calendar = write_verified_calendar(
        _normal_document(),
        tmp_path,
        calendar_id="synthetic-nse-calendar-v1",
        effective_version="2026-v1",
    )
    assert is_verified_calendar(calendar)
    assert calendar.sessions == ("2026-01-05", "2026-01-07")
    assert calendar.market_date_range == ("2026-01-05", "2026-01-07")
    manifest_path = tmp_path / "calendar-manifest.json"
    artifact_path = tmp_path / "sessions.json"
    again = verify_session_calendar(manifest_path, tmp_path)
    assert again.sessions == calendar.sessions
    artifact_path.write_bytes(artifact_path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest|disagree"):
        verify_session_calendar(manifest_path, tmp_path)


def test_verified_inputs_are_exact_and_deterministic():
    manifest, artifact = verified_inputs_from_document(
        _normal_document(),
        calendar_id="synthetic-nse-calendar-v1",
        effective_version="2026-v1",
    )
    assert manifest["sessions"] == ["2026-01-05", "2026-01-07"]
    assert manifest["source_artifact_digest"] == hashlib.sha256(artifact).hexdigest()
    assert set(manifest) == {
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
    entries = json.loads(artifact)
    assert [row["market_date"] for row in entries] == ["2026-01-05", "2026-01-07"]


def test_intake_refuses_unrepresentable_documents():
    special = _document((_session("2026-01-05", special=True),))
    with pytest.raises(ValueError, match="cannot represent"):
        verified_inputs_from_document(
            special, calendar_id="x", effective_version="v1"
        )
    mixed = _document(
        (_session("2026-01-05"), _session("2026-01-06", exchange="BSE", segment="BSE_EQ"))
    )
    with pytest.raises(ValueError, match="mixes exchanges"):
        verified_inputs_from_document(
            mixed, calendar_id="x", effective_version="v1"
        )
    duplicate = _document((_session("2026-01-05"), _session("2026-01-05")))
    with pytest.raises(ValueError, match="duplicate"):
        verified_inputs_from_document(
            duplicate, calendar_id="x", effective_version="v1"
        )
    unapproved = _document((_session("2026-01-05", exchange="MSEI", segment="EQ"),))
    with pytest.raises(ValueError, match="unapproved exchange"):
        verified_inputs_from_document(
            unapproved, calendar_id="x", effective_version="v1"
        )
    holidays_only = _document((_session("2026-01-06", holiday=True),))
    with pytest.raises(ValueError, match="no trading sessions"):
        verified_inputs_from_document(
            holidays_only, calendar_id="x", effective_version="v1"
        )


def test_engine_envelope_matches_cpp_shape():
    envelope = engine_calendar_from_document(
        _normal_document(),
        calendar_id="synthetic-nse-calendar-v1",
        source_class="SYNTHETIC_TEST",
    )
    assert set(envelope) == {
        "schema_version",
        "calendar_id",
        "exchange",
        "segment",
        "timezone",
        "source_class",
        "sessions",
    }
    assert envelope["sessions"][0]["session_id"] == "NSE_EQ|2026-01-05|NORMAL_OPEN"
    assert envelope["sessions"][0]["open_ms"] == 1767604500000
    assert envelope["sessions"][0]["close_ms"] == 1767627000000
    assert all(row["status"] == "NORMAL_OPEN" for row in envelope["sessions"])
    assert len(envelope["sessions"]) == 2
    bse = _document((_session("2026-01-05", exchange="BSE", segment="BSE_EQ"),))
    with pytest.raises(ValueError, match="only NSE_EQ"):
        engine_calendar_from_document(bse, calendar_id="x", source_class="SYNTHETIC_TEST")
    with pytest.raises(ValueError, match="source_class"):
        engine_calendar_from_document(
            _normal_document(), calendar_id="x", source_class="GUESS"
        )
