"""Tests for fail-closed verified calendars using SYNTHETIC fixtures only.

Every session date below is constructed by this module as a software-test
fixture. No official NSE calendar value is asserted and no network is used.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from nirnay.data import verified_calendar as vc

ROOT = Path(__file__).resolve().parent.parent

SYNTHETIC_SESSIONS: tuple[str, ...] = (
    "2024-01-02",
    "2024-01-03",
    "2024-01-05",
)
SYNTHETIC_RANGE: tuple[str, str] = ("2024-01-01", "2024-01-31")


def _canonical(value: object) -> bytes:
    """Serialize a fixture with sorted keys and no whitespace."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _digest(payload: bytes) -> str:
    """Return the SHA-256 digest of exact fixture bytes."""
    return hashlib.sha256(payload).hexdigest()


def _write_fixture(
    root: Path,
    *,
    sessions: tuple[str, ...] = SYNTHETIC_SESSIONS,
    artifact_bytes: bytes | None = None,
    override: dict[str, object] | None = None,
    artifact_format: str = "json",
) -> tuple[Path, Path]:
    """Write a synthetic manifest/artifact pair and return both locations."""
    trust_root = root / "trusted"
    artifact_root = root / "artifacts"
    trust_root.mkdir(parents=True, exist_ok=True)
    artifact_root.mkdir(parents=True, exist_ok=True)
    if artifact_bytes is None:
        if artifact_format == "jsonl":
            lines = [_canonical({"market_date": item}) for item in sessions]
            artifact_bytes = b"\n".join(lines) + b"\n"
        else:
            artifact_bytes = _canonical(list(sessions))
    artifact_path = artifact_root / "sessions.jsonl"
    artifact_path.write_bytes(artifact_bytes)
    manifest: dict[str, object] = {
        "calendar_id": "SYNTHETIC-CALENDAR-FIXTURE-NOT-NSE",
        "exchange": "NSE",
        "segment": "EQ",
        "timezone": "Asia/Kolkata",
        "market_date_range": list(SYNTHETIC_RANGE),
        "sessions": list(sessions),
        "source_artifact_digest": _digest(artifact_bytes),
        "schema_version": vc.SCHEMA_VERSION,
        "effective_version": "2024-01",
        "verification_status": "VERIFIED",
        "sessions_path": "sessions.jsonl",
    }
    if override:
        manifest.update(override)
    manifest_path = trust_root / "manifest.json"
    manifest_path.write_bytes(_canonical(manifest))
    return manifest_path, artifact_root


def _verified(root: Path) -> vc.VerifiedSessionCalendar:
    """Verify the standard synthetic fixture pair."""
    manifest_path, artifact_root = _write_fixture(root)
    return vc.verify_session_calendar(
        manifest_path, artifact_root, trust_root=manifest_path.parent
    )


def _callable_decoy(start: str, end: str) -> list[str]:
    """A callable that invents one session, like an adapter's old input."""
    return [start] if start == end else []


def test_well_formed_manifest_and_artifact_are_accepted(
    tmp_path: Path,
) -> None:
    """A digest-consistent synthetic fixture yields a verified calendar."""
    manifest_path, artifact_root = _write_fixture(tmp_path)
    calendar = vc.verify_session_calendar(
        manifest_path, artifact_root, trust_root=manifest_path.parent
    )
    assert isinstance(calendar, vc.VerifiedSessionCalendar)
    assert calendar.calendar_id == "SYNTHETIC-CALENDAR-FIXTURE-NOT-NSE"
    assert calendar.exchange == "NSE"
    assert calendar.segment == "EQ"
    assert calendar.timezone == "Asia/Kolkata"
    assert calendar.market_date_range == SYNTHETIC_RANGE
    assert calendar.sessions == SYNTHETIC_SESSIONS
    assert calendar.verification_status == "VERIFIED"
    assert calendar.source_artifact_digest == _digest(
        (artifact_root / "sessions.jsonl").read_bytes()
    )
    assert calendar.capture_manifest_digest == _digest(
        manifest_path.read_bytes()
    )
    assert vc.is_verified_calendar(calendar)
    assert vc.calendar_disposition(calendar) == "VERIFIED"


def test_verifier_records_original_artifact_origin_for_replay(
    tmp_path: Path,
) -> None:
    """Replay provenance points to real files, not serialized authority."""
    manifest_path, artifact_root = _write_fixture(tmp_path)
    calendar = vc.verify_session_calendar(
        manifest_path, artifact_root, trust_root=manifest_path.parent
    )
    assert vc.calendar_origin(calendar) == (
        manifest_path.resolve(),
        artifact_root.resolve(),
        manifest_path.parent.resolve(),
    )


def test_jsonl_artifact_with_market_date_objects_is_accepted(
    tmp_path: Path,
) -> None:
    """The real artifact may be JSONL with market_date objects."""
    manifest_path, artifact_root = _write_fixture(
        tmp_path, artifact_format="jsonl"
    )
    calendar = vc.verify_session_calendar(manifest_path, artifact_root)
    assert calendar.sessions == SYNTHETIC_SESSIONS


def test_single_flipped_artifact_byte_is_rejected(tmp_path: Path) -> None:
    """One byte changed in the real artifact breaks its pinned digest."""
    manifest_path, artifact_root = _write_fixture(tmp_path)
    artifact_path = artifact_root / "sessions.jsonl"
    changed = bytearray(artifact_path.read_bytes())
    changed[-2] = ord("X")
    artifact_path.write_bytes(bytes(changed))
    with pytest.raises(ValueError, match="source_artifact_digest"):
        vc.verify_session_calendar(manifest_path, artifact_root)


def test_manifest_sessions_disagreeing_with_artifact_are_rejected(
    tmp_path: Path,
) -> None:
    """A correctly pinned artifact with different declared sessions fails."""
    manifest_path, artifact_root = _write_fixture(
        tmp_path,
        override={"sessions": list(SYNTHETIC_SESSIONS[:-1])},
    )
    with pytest.raises(ValueError, match="disagree"):
        vc.verify_session_calendar(manifest_path, artifact_root)


@pytest.mark.parametrize(
    "bad_sessions",
    [
        ("2024-01-02", "2024-01-02"),
        ("2024-01-03", "2024-01-02"),
        ("2024-01-02", "2024-02-01"),
        ("2024-01-02", "2023-12-31"),
    ],
)
def test_duplicate_unsorted_and_out_of_range_dates_are_rejected(
    tmp_path: Path, bad_sessions: tuple[str, ...]
) -> None:
    """Artifact and manifest must agree on unique, sorted, in-range dates."""
    manifest_path, artifact_root = _write_fixture(
        tmp_path, sessions=bad_sessions
    )
    with pytest.raises(ValueError):
        vc.verify_session_calendar(manifest_path, artifact_root)


@pytest.mark.parametrize(
    "bad_path",
    [
        "/etc/passwd",
        "../outside.json",
        "nested/../../outside.json",
        "C:\\temp\\sessions.json",
        "./sessions.jsonl",
    ],
)
def test_absolute_and_traversal_sessions_paths_are_rejected(
    tmp_path: Path, bad_path: str
) -> None:
    """Only contained relative artifact paths are ever opened."""
    manifest_path, artifact_root = _write_fixture(
        tmp_path, override={"sessions_path": bad_path}
    )
    with pytest.raises(ValueError, match="sessions_path"):
        vc.verify_session_calendar(manifest_path, artifact_root)


def test_manifest_outside_trust_root_is_rejected(tmp_path: Path) -> None:
    """A trusted manifest must be physically contained under trust_root."""
    manifest_path, artifact_root = _write_fixture(tmp_path)
    wrong_root = tmp_path / "trusted" / "sub"
    wrong_root.mkdir()
    with pytest.raises(ValueError, match="manifest_path"):
        vc.verify_session_calendar(
            manifest_path, artifact_root, trust_root=wrong_root
        )


def test_unapproved_exchange_is_rejected(tmp_path: Path) -> None:
    """Only exchanges on the approved list may produce a verified calendar."""
    manifest_path, artifact_root = _write_fixture(
        tmp_path, override={"exchange": "SYNTHETIC-EXCHANGE"}
    )
    with pytest.raises(ValueError, match="unapproved exchange"):
        vc.verify_session_calendar(manifest_path, artifact_root)


@pytest.mark.parametrize(
    "bad_override",
    [
        {"timezone": "Not/AZone"},
        {"timezone": "not-an-iana-zone"},
        {"source_artifact_digest": "0" * 64},
        {"source_artifact_digest": "xyz"},
        {"verification_status": "UNVERIFIED"},
    ],
)
def test_bad_timezone_digest_and_unverified_status_are_rejected(
    tmp_path: Path, bad_override: dict[str, object]
) -> None:
    """Unknown zones, bad digests and unverified manifests fail closed."""
    manifest_path, artifact_root = _write_fixture(
        tmp_path, override=bad_override
    )
    with pytest.raises(ValueError):
        vc.verify_session_calendar(manifest_path, artifact_root)


def test_duplicate_manifest_json_keys_are_rejected(tmp_path: Path) -> None:
    """Strict JSON rejects duplicate keys instead of silently overwriting."""
    manifest_path, artifact_root = _write_fixture(tmp_path)
    payload = manifest_path.read_text(encoding="utf-8")
    tampered = payload.replace(
        '"calendar_id"', '"calendar_id": "x", "calendar_id"', 1
    )
    manifest_path.write_text(tampered, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        vc.verify_session_calendar(manifest_path, artifact_root)


def test_artifact_entries_with_bad_dates_are_rejected(
    tmp_path: Path,
) -> None:
    """Bad JSONL entries cannot be laundered by manifest declarations."""
    artifact = _canonical({"market_date": "2024-01-02"}) + b"\n"
    artifact += _canonical({"market_date": "not-a-date"}) + b"\n"
    manifest_path, artifact_root = _write_fixture(
        tmp_path, artifact_bytes=artifact
    )
    with pytest.raises(ValueError, match="market date"):
        vc.verify_session_calendar(manifest_path, artifact_root)


def test_sessions_between_is_inclusive_and_bounded(tmp_path: Path) -> None:
    """Range queries return only verified sessions inside the window."""
    calendar = _verified(tmp_path)
    assert calendar.sessions_between("2024-01-03", "2024-01-05") == (
        "2024-01-03",
        "2024-01-05",
    )
    assert calendar.sessions_between("2023-01-01", "2023-12-31") == ()
    assert calendar.sessions_between("2024-02-01", "2025-01-01") == ()
    with pytest.raises(ValueError):
        calendar.sessions_between("2024-01-05", "2024-01-02")
    with pytest.raises(ValueError):
        calendar.sessions_between("2024/01/02", "2024-01-05")


def test_list_callable_and_plain_dataclass_are_not_verified_calendars(
    tmp_path: Path,
) -> None:
    """Only the verified type with VERIFIED status passes the predicate."""

    @dataclass(frozen=True)
    class PlainCalendar:
        """A look-alike object with no verification behind it."""

        sessions: tuple[str, ...]

    plain = PlainCalendar(SYNTHETIC_SESSIONS)
    for candidate in (
        list(SYNTHETIC_SESSIONS),
        _callable_decoy,
        plain,
        "2024-01-02",
    ):
        assert not vc.is_verified_calendar(candidate)
        assert vc.calendar_disposition(candidate) == "UNVERIFIED"
    assert vc.calendar_disposition(None) == "ABSENT"
    assert vc.is_verified_calendar(_verified(tmp_path))


@pytest.mark.parametrize(
    "bad_field",
    [
        {"calendar_id": ""},
        {"exchange": ""},
        {"segment": ""},
        {"timezone": "Mars/Olympus"},
        {"market_date_range": ("2024-01-31", "2024-01-01")},
        {"sessions": ("2024-01-02", "2024-01-02")},
        {"sessions": ("2024-02-01",)},
        {"source_artifact_digest": "0" * 63},
        {"capture_manifest_digest": "not-a-digest"},
        {"schema_version": ""},
        {"effective_version": ""},
        {"verification_status": "UNVERIFIED"},
        {"exchange": "NYSE"},
        {"verification_token": ""},
        {"verification_token": "0" * 32},
        {"verification_token": "é" * 32},
        {"verification_token": None},
    ],
)
def test_verified_dataclass_rejects_forged_fields(
    tmp_path: Path, bad_field: dict[str, object]
) -> None:
    """Direct construction must pass every field validation, token included."""
    calendar = _verified(tmp_path)
    fields: dict[str, object] = {
        "calendar_id": calendar.calendar_id,
        "exchange": calendar.exchange,
        "segment": calendar.segment,
        "timezone": calendar.timezone,
        "market_date_range": calendar.market_date_range,
        "sessions": calendar.sessions,
        "source_artifact_digest": calendar.source_artifact_digest,
        "capture_manifest_digest": calendar.capture_manifest_digest,
        "schema_version": calendar.schema_version,
        "effective_version": calendar.effective_version,
        "verification_token": vc._stamp_verifier(),
    }
    fields.update(bad_field)
    with pytest.raises(ValueError):
        vc.VerifiedSessionCalendar(**fields)


def test_capability_token_is_private_and_only_verifier_stamps_it(
    tmp_path: Path,
) -> None:
    """The capability is closure-held, not a readable module global.

    This protects against naive construction only; arbitrary in-process
    reflection can still bypass it. Production qualification needs an external
    verifier process, which this release does not provide.
    """
    assert not hasattr(vc, "_CALENDAR_VERIFIER_TOKEN")
    token = vc._stamp_verifier()
    assert isinstance(token, str) and len(token) == 32
    assert all(char in "0123456789abcdef" for char in token)

    calendar = _verified(tmp_path)
    assert calendar.verification_token == token
    assert vc.is_verified_calendar(calendar)

    fields = {
        "calendar_id": calendar.calendar_id,
        "exchange": calendar.exchange,
        "segment": calendar.segment,
        "timezone": calendar.timezone,
        "market_date_range": calendar.market_date_range,
        "sessions": calendar.sessions,
        "source_artifact_digest": calendar.source_artifact_digest,
        "capture_manifest_digest": calendar.capture_manifest_digest,
        "schema_version": calendar.schema_version,
        "effective_version": calendar.effective_version,
    }
    with pytest.raises(ValueError, match="verification token"):
        vc.VerifiedSessionCalendar(**fields)
    with pytest.raises(ValueError, match="verification token"):
        vc.VerifiedSessionCalendar(**fields, verification_token="0" * 32)


def test_bypassed_dataclass_and_lookalikes_are_not_verified(
    tmp_path: Path,
) -> None:
    """Even an object __post_init__ never saw fails the capability check."""
    calendar = _verified(tmp_path)
    forged = object.__new__(vc.VerifiedSessionCalendar)
    for key, value in vars(calendar).items():
        object.__setattr__(forged, key, value)
    object.__setattr__(forged, "verification_token", "")
    assert not vc.is_verified_calendar(forged)
    assert vc.calendar_disposition(forged) == "UNVERIFIED"

    for candidate in ([], lambda _s, _e: [], forged):
        assert not vc.is_verified_calendar(candidate)


def test_no_official_calendar_artifact_is_shipped() -> None:
    """This release ships no official NSE session calendar artifact."""
    found: list[Path] = []
    for base in (ROOT / "data", ROOT / "reference-data", ROOT / "evidence"):
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if (
                path.is_file()
                and "calendar" in path.name.lower()
                and path.suffix.lower() in {".json", ".jsonl", ".csv", ".txt"}
            ):
                found.append(path)
    assert found == []
