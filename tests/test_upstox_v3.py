"""Offline contract tests for the Upstox V3 daily adapter.

Every HTTP response below is supplied by an in-memory fake client; no test
opens a socket, and no authenticated or live request is made by default.
Live provider qualification remains PENDING: these tests verify only the
adapter contract against mocked official-shape responses. The official route
is ``/v3/historical-candle/{key}/days/1/{to_date}/{from_date}``, where the
candle unit (``days``) and the interval within it (``1``) are separate path
segments. Historical REST qualification does NOT qualify the live WebSocket
feed.
"""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import nirnay.providers.upstox.rest as upstox
from nirnay.data import verified_calendar as vc

ROOT = Path(__file__).resolve().parent.parent
# Same module identity as the adapter's sibling import, so calendar objects
# built here pass the adapter's isinstance checks.

CANONICAL_ID = "INE002A01018"
OFFICIAL_ISIN = "INE585B01010"  # MARUTI, present in the pinned master.
OFFICIAL_KEY = f"NSE_EQ|{OFFICIAL_ISIN}"
OFFICIAL_URL = (
    "https://api.upstox.com/v3/historical-candle/"
    "NSE_EQ%7CINE585B01010/days/1/2026-11-27/2026-11-13"
)
TOKEN = "unit-test-token"

# Bound the adapter's internal validators through public aliases so the
# contract tests stay explicit without reaching into protected attributes.
VALIDATE_BASE_URL = vars(upstox)["_validate_base_url"]
VALIDATE_CONFIG = vars(upstox)["_validate_config"]
VALIDATE_REDIRECT = vars(upstox)["_validate_redirect"]
BUILD_URL = vars(upstox)["_build_url"]
REQUEST_ONCE = vars(upstox)["_request"]


class FakeClient:
    """Deterministic in-memory HTTP client that never opens a socket."""

    follow_redirects = False

    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def get(self, url: str, headers: dict[str, str]) -> object:
        """Return the next queued response and record the request."""
        self.calls.append(url)
        self.headers.append(dict(headers))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)

    def seen(self) -> tuple[str, ...]:
        """Return the recorded URLs for assertions about redirect safety."""
        return tuple(self.calls)


def _resolve(canonical_id: str) -> str:
    """Map a canonical identity to a syntactically valid Upstox key."""
    return f"NSE_EQ|{canonical_id}"


def _row(
    stamp: str = "2024-01-02T00:00:00+05:30",
    opening: object = 100,
    high: object = 110,
    low: object = 95,
    close: object = 105,
    volume: object = 1000,
    oi: object = -1,
) -> list[object]:
    """Build one seven-field V3 candle."""
    return [stamp, opening, high, low, close, volume, oi]


def _success(rows: list[object]) -> object:
    """Build a successful official-shape V3 response."""
    body = json.dumps(
        {"status": "success", "data": {"candles": rows}}, sort_keys=True
    ).encode("utf-8")
    return upstox.HttpResponse(200, body, {})


def _fetch(
    rows: list[object] | None = None,
    *,
    client: FakeClient | None = None,
    config: object = None,
    start: str = "2024-01-02",
    end: str = "2024-01-02",
) -> object:
    """Run one opted-in fetch against a fake client."""
    if client is None:
        client = FakeClient([_success(rows if rows is not None else [_row()])])
    return upstox.fetch_daily(
        CANONICAL_ID,
        start,
        end,
        token=TOKEN,
        http_client=client,
        resolve_instrument_key=_resolve,
        config=config,
        enable_network=True,
    )


def test_module_declares_pending_live_qualification() -> None:
    """The adapter must never imply that a real provider was qualified."""
    assert "PENDING" in upstox.__doc__
    assert upstox.DEFAULT_BASE_URL == "https://api.upstox.com/v3"


def test_fetch_requires_explicit_network_opt_in() -> None:
    """The default enable_network=False refuses to run any request."""
    client = FakeClient([])
    with pytest.raises(upstox.NetworkDisabledError):
        upstox.fetch_daily(
            CANONICAL_ID,
            "2024-01-02",
            "2024-01-02",
            token=TOKEN,
            http_client=client,
            resolve_instrument_key=_resolve,
        )
    assert not client.calls


def test_valid_seven_field_candle_is_accepted() -> None:
    """A canonical seven-field candle validates with a raw SHA-256 digest."""
    response = _success([_row()])
    outcome = _fetch(client=FakeClient([response]))
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.rejections == ()
    assert len(outcome.records) == 1
    candle = outcome.records[0]
    assert candle.session == "2024-01-02"
    assert (candle.open, candle.high, candle.low, candle.close) == (
        100.0,
        110.0,
        95.0,
        105.0,
    )
    assert candle.volume == 1000
    assert candle.volume_validity is upstox.VolumeValidity.VALID
    assert candle.open_interest == -1
    assert outcome.raw_digests == (upstox.sha256_hex(response.body),)


@pytest.mark.parametrize(
    "stamp",
    [
        "2024-01-02T00:00:00",
        "2024-01-02T00:00:00+05:00",
        "2024-01-02T10:30:00+05:30",
        "not-a-timestamp",
    ],
)
def test_invalid_timestamp_is_rejected(stamp: str) -> None:
    """Naive, wrong-offset, non-midnight and malformed stamps fail closed."""
    outcome = _fetch([_row(stamp=stamp)])
    assert outcome.status == "REJECTED"
    assert outcome.records == ()
    assert outcome.rejections[0].reason in {
        "invalid timestamp",
        "naive timestamp",
        "timestamp offset mismatch",
        "non-midnight timestamp",
    }


def test_fractional_and_missing_volume_are_rejected() -> None:
    """Volume validity rejects fractional and absent counts explicitly."""
    fractional = _fetch([_row(volume=12.5)])
    assert fractional.status == "REJECTED"
    assert fractional.rejections[0].reason == "invalid volume"
    assert fractional.rejections[0].detail == "INVALID"

    missing = _fetch([_row(volume=None)])
    assert missing.status == "REJECTED"
    assert missing.rejections[0].reason == "volume missing"
    assert missing.rejections[0].detail == "MISSING"


def test_open_interest_sentinel_contract() -> None:
    """OI accepts -1, zero and large exact ints below 2**63 only."""
    for value in (-1, 0, 2**62 + 1):
        outcome = _fetch([_row(oi=value)])
        assert outcome.status == "PARSED_NOT_RECONCILED"
        assert outcome.rejections == ()
        assert outcome.records[0].open_interest == value

    for value in (-2, 2**63, 1.5, float(2**53)):
        outcome = _fetch([_row(oi=value)])
        assert outcome.status == "REJECTED"
        assert outcome.rejections[0].reason == "invalid open interest"
        assert outcome.records == ()


def test_duplicate_date_is_rejected() -> None:
    """Two candles on one session never yield a partial accepted series."""
    outcome = _fetch([_row(), _row(volume=2000)])
    assert outcome.status == "REJECTED"
    assert outcome.records == ()
    assert [item.reason for item in outcome.rejections] == ["duplicate date"]


def test_out_of_order_rows_are_sorted_deterministically() -> None:
    """Descending provider rows are normalised to ascending sessions."""
    rows = [
        _row(stamp="2024-01-04T00:00:00+05:30"),
        _row(stamp="2024-01-02T00:00:00+05:30"),
        _row(stamp="2024-01-03T00:00:00+05:30"),
    ]
    first = _fetch(rows, start="2024-01-02", end="2024-01-04")
    second = _fetch(rows, start="2024-01-02", end="2024-01-04")
    assert first == second
    assert [row.session for row in first.records] == [
        "2024-01-02",
        "2024-01-03",
        "2024-01-04",
    ]
    assert first.status == "PARSED_NOT_RECONCILED"


def test_missing_session_gap_is_detected() -> None:
    """A plain list reports a gap but cannot claim PARTIAL completeness."""
    config = upstox.FetchConfig(expected_sessions=["2024-01-02", "2024-01-03"])
    outcome = _fetch(config=config, end="2024-01-03")
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.missing_dates == ("2024-01-03",)
    assert outcome.rejections == ()


def test_rate_limit_error_is_classified() -> None:
    """HTTP 429 and provider rate-limit codes are distinct outcomes."""
    limited = _fetch(
        client=FakeClient([upstox.HttpResponse(429, b"", {"Retry-After": "7"})])
    )
    assert limited.status == "REJECTED"
    assert limited.rejections[0].reason == "rate limited"
    assert limited.rejections[0].failure_class is upstox.FailureClass.RATE_LIMIT
    assert limited.batches[0].retry_after == 7

    body = json.dumps(
        {
            "status": "error",
            "errors": {
                "error_code": "UDAPI100026",
                "message": "Too many requests",
            },
        }
    ).encode("utf-8")
    coded = _fetch(client=FakeClient([upstox.HttpResponse(200, body, {})]))
    assert coded.rejections[0].failure_class is upstox.FailureClass.RATE_LIMIT
    assert coded.status == "REJECTED"


def test_batching_and_authenticated_url_contract() -> None:
    """Ranges batch inclusively and use the official V3 URL shape."""
    stamps = [
        "2024-01-01T00:00:00+05:30",
        "2024-01-03T00:00:00+05:30",
        "2024-01-05T00:00:00+05:30",
    ]
    client = FakeClient([_success([_row(stamp=stamp)]) for stamp in stamps])
    config = upstox.FetchConfig(max_days_per_request=2)
    outcome = _fetch(
        client=client, config=config, start="2024-01-01", end="2024-01-05"
    )
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert [batch.start for batch in outcome.batches] == [
        "2024-01-01",
        "2024-01-03",
        "2024-01-05",
    ]
    assert [batch.end for batch in outcome.batches] == [
        "2024-01-02",
        "2024-01-04",
        "2024-01-05",
    ]
    assert client.calls[0] == (
        "https://api.upstox.com/v3/historical-candle/"
        "NSE_EQ%7CINE002A01018/days/1/2024-01-02/2024-01-01"
    )
    assert client.headers[0]["Authorization"] == f"Bearer {TOKEN}"
    assert client.headers[0]["Accept"] == "application/json"


def test_official_route_exact_contract() -> None:
    """The documented example maps to the exact official URL and headers."""
    config = upstox.FetchConfig()
    assert upstox.UNIT == "days"
    assert upstox.INTERVAL == "1"
    assert upstox.DEFAULT_UNIT == upstox.UNIT
    assert upstox.DEFAULT_INTERVAL == upstox.INTERVAL
    assert config.unit == "days"
    assert config.interval == "1"
    assert (
        BUILD_URL(
            config,
            OFFICIAL_KEY,
            upstox.DateRange("2026-11-13", "2026-11-27"),
        )
        == OFFICIAL_URL
    )

    client = FakeClient([_success([_row(stamp="2026-11-13T00:00:00+05:30")])])
    outcome = upstox.fetch_daily(
        OFFICIAL_ISIN,
        "2026-11-13",
        "2026-11-27",
        token=TOKEN,
        http_client=client,
        resolve_instrument_key=lambda canonical_id: (
            OFFICIAL_KEY if canonical_id == OFFICIAL_ISIN else canonical_id
        ),
        config=config,
        enable_network=True,
    )
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.instrument_key == OFFICIAL_KEY
    assert client.calls == [OFFICIAL_URL]
    assert client.headers == [
        {"Accept": "application/json", "Authorization": f"Bearer {TOKEN}"}
    ]


@pytest.mark.parametrize(
    ("key", "encoded"),
    [
        (OFFICIAL_KEY, "NSE_EQ%7CINE585B01010"),
        ("NSE_EQ|A&B/C D", "NSE_EQ%7CA%26B%2FC%20D"),
    ],
)
def test_percent_encoding_is_exact(key: str, encoded: str) -> None:
    """Only percent-encoded keys reach the path; no query is appended."""
    assert upstox.validate_instrument_key(key) == key
    url = BUILD_URL(
        upstox.FetchConfig(),
        key,
        upstox.DateRange("2026-11-13", "2026-11-27"),
    )
    expected = (
        "https://api.upstox.com/v3/historical-candle/"
        f"{encoded}/days/1/2026-11-27/2026-11-13"
    )
    assert url == expected
    assert "?" not in url and "#" not in url


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("unit", "day"),
        ("unit", "weeks"),
        ("unit", ""),
        ("interval", "day"),
        ("interval", "1m"),
        ("interval", ""),
    ],
)
def test_non_official_unit_or_interval_is_rejected(
    field: str, value: str
) -> None:
    """Only the days/1 pair is accepted, before any request is issued."""
    config = upstox.FetchConfig(**{field: value})
    with pytest.raises(upstox.ConfigError, match=f"invalid {field}"):
        VALIDATE_CONFIG(config)
    with pytest.raises(upstox.ConfigError, match=f"invalid {field}"):
        BUILD_URL(
            config,
            OFFICIAL_KEY,
            upstox.DateRange("2026-11-13", "2026-11-27"),
        )
    client = FakeClient([])
    with pytest.raises(upstox.ConfigError):
        _fetch(client=client, config=config)
    assert not client.calls


def test_official_route_is_documented_in_help_and_module() -> None:
    """Module help and CLI help state the route, units and scope."""
    doc = upstox.__doc__ or ""
    assert "/v3/historical-candle/{instrument_key}/days/1/" in doc
    assert "candle UNIT" in doc and "INTERVAL" in doc
    assert "No authenticated or live request is made by default" in doc
    assert "does NOT qualify the live WebSocket feed" in doc
    text = upstox.CLI_HELP
    assert "--unit days" in text and "--interval 1" in text
    assert "/v3/historical-candle/{instrument_key}/days/1/" in text
    assert "does NOT qualify the live WebSocket feed" in text


def test_raw_evidence_records_official_unit_and_interval(
    tmp_path: Path,
) -> None:
    """Raw evidence records days/1 without altering raw bytes or digests."""
    config = upstox.FetchConfig(raw_dir=tmp_path)
    response = _success([_row()])
    outcome = _fetch(client=FakeClient([response]), config=config)
    manifest_path = next(tmp_path.glob("*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["unit"] == "days"
    assert manifest["interval"] == "1"
    assert manifest[upstox.REDIRECT_POLICY_KEY] is True
    assert manifest[upstox.SESSION_OMISSION_KEY] is True
    raw_path = tmp_path / outcome.batches[0].file_name
    assert raw_path.read_bytes() == response.body
    assert upstox.sha256_hex(response.body) == outcome.raw_digests[0]
    assert upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID) == outcome


def test_raw_persistence_and_replay_parity(tmp_path: Path) -> None:
    """Replay of verified raw bytes reproduces the fetch outcome exactly."""
    config = upstox.FetchConfig(
        raw_dir=tmp_path, expected_sessions=["2024-01-02"]
    )
    response = _success([_row()])
    client = FakeClient([response])
    fetched = _fetch(client=client, config=config)
    replayed = upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
    assert fetched == replayed
    # A plain list is not a verified calendar, even though it is recorded.
    assert fetched.status == "PARSED_NOT_RECONCILED"

    raw_path = tmp_path / fetched.batches[0].file_name
    assert raw_path.read_bytes() == response.body
    assert upstox.sha256_hex(raw_path.read_bytes()) == fetched.raw_digests[0]

    stem = f"{CANONICAL_ID}_{upstox.sha256_hex(CANONICAL_ID.encode())[:16]}"
    manifest_path = tmp_path / f"{stem}.manifest.json"
    assert manifest_path.exists()
    assert TOKEN not in manifest_path.read_text()
    for path in tmp_path.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_replay_detects_raw_mutation(tmp_path: Path) -> None:
    """A changed raw payload cannot be replayed as the same response."""
    config = upstox.FetchConfig(raw_dir=tmp_path)
    _fetch(config=config)
    raw_path = (
        tmp_path
        / upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
        .batches[0]
        .file_name
    )
    raw_path.write_bytes(b"tampered")
    with pytest.raises(upstox.ReplayError):
        upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID)


def test_replay_rejects_unsafe_manifest_filename(tmp_path: Path) -> None:
    """A manifest cannot point replay at a file outside the raw directory."""
    _fetch(config=upstox.FetchConfig(raw_dir=tmp_path))
    manifest_path = next(tmp_path.glob("*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["batches"][0]["file_name"] = "/etc/passwd"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(upstox.ReplayError):
        upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID)


def test_replay_of_callable_calendar_is_not_verified(tmp_path: Path) -> None:
    """A callable is never a calendar: replay stays unreconciled."""
    config = upstox.FetchConfig(
        raw_dir=tmp_path, expected_sessions=lambda start, _end: [start]
    )
    _fetch(config=config)
    plain = upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
    assert plain.status == "PARSED_NOT_RECONCILED"
    supplied = upstox.replay_daily(
        tmp_path,
        canonical_id=CANONICAL_ID,
        expected_sessions=["2024-01-02"],
    )
    assert supplied.status == "PARSED_NOT_RECONCILED"


def test_config_validation_is_fail_closed() -> None:
    """Invalid dates, ranges, URLs, units, intervals and zones raise early."""
    bad_dates = [("2024-1-02", "2024-01-02"), ("2024-01-02", "2024-01-01")]
    for start, end in bad_dates:
        with pytest.raises(upstox.ConfigError):
            _fetch(start=start, end=end)

    bad_configs = [
        upstox.FetchConfig(base_url="http://api.upstox.com/v3"),
        upstox.FetchConfig(base_url="https://u:p@api.upstox.com/v3"),
        upstox.FetchConfig(unit="minute"),
        upstox.FetchConfig(interval="minute"),
        upstox.FetchConfig(exchange_timezone="Mars/Olympus"),
        upstox.FetchConfig(max_days_per_request=0),
    ]
    for config in bad_configs:
        with pytest.raises(upstox.ConfigError):
            _fetch(config=config)


def test_instrument_key_resolution_is_fail_closed() -> None:
    """A malformed canonical mapping is rejected before any request."""
    client = FakeClient([])
    with pytest.raises(upstox.InstrumentResolutionError):
        upstox.fetch_daily(
            CANONICAL_ID,
            "2024-01-02",
            "2024-01-02",
            token=TOKEN,
            http_client=client,
            resolve_instrument_key=lambda _: "not-a-provider-key",
            enable_network=True,
        )


def test_transport_and_payload_errors_are_classified() -> None:
    """Non-rate failures are classified without silently accepting rows."""
    server_error = _fetch(
        client=FakeClient([upstox.HttpResponse(500, b"", {})])
    )
    assert server_error.rejections[0].failure_class is (
        upstox.FailureClass.HTTP_ERROR
    )

    broken = FakeClient([upstox.HttpResponse(200, b'{"status":"success"', {})])
    malformed = _fetch(client=broken)
    assert malformed.rejections[0].failure_class is (
        upstox.FailureClass.MALFORMED_RESPONSE
    )

    duplicate_keys = FakeClient(
        [
            upstox.HttpResponse(
                200,
                b'{"status":"success","status":"error","data":{}}',
                {},
            )
        ]
    )
    duplicate = _fetch(client=duplicate_keys)
    assert duplicate.rejections[0].failure_class is (
        upstox.FailureClass.MALFORMED_RESPONSE
    )


def _redirect(location: str) -> object:
    """Build a redirect response carrying one Location header."""
    return upstox.HttpResponse(302, b"", {"Location": location})


def _verified_calendar(
    root: Path,
    sessions: tuple[str, ...] = ("2024-01-02", "2024-01-03", "2024-01-05"),
) -> object:
    """Build a real verified calendar from SYNTHETIC manifest and artifact."""
    trusted = root / "trusted"
    artifacts = root / "artifacts"
    trusted.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=True)
    artifact_bytes = json.dumps(
        list(sessions), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    (artifacts / "sessions.json").write_bytes(artifact_bytes)
    manifest = {
        "calendar_id": "SYNTHETIC-CALENDAR-FIXTURE-NOT-NSE",
        "exchange": "NSE",
        "segment": "EQ",
        "timezone": "Asia/Kolkata",
        "market_date_range": ["2024-01-01", "2024-01-31"],
        "sessions": list(sessions),
        "source_artifact_digest": upstox.sha256_hex(artifact_bytes),
        "schema_version": vc.SCHEMA_VERSION,
        "effective_version": "2024-01",
        "verification_status": "VERIFIED",
        "sessions_path": "sessions.json",
    }
    manifest_path = trusted / "manifest.json"
    manifest_path.write_bytes(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    return vc.verify_session_calendar(
        manifest_path, artifacts, trust_root=trusted
    )


def _forged_calendar(root: Path) -> object:
    """Model in-process forgery that bypasses the dataclass constructor."""
    calendar = _verified_calendar(root / "forged-source")
    forged = object.__new__(vc.VerifiedSessionCalendar)
    for key, value in vars(calendar).items():
        object.__setattr__(forged, key, value)
    object.__setattr__(forged, "verification_token", "")
    return forged


def test_official_hosts_and_allowlists_are_explicit() -> None:
    """Production and sandbox hosts are pinned with no wildcard entries."""
    assert upstox.PRODUCTION_HOSTS == frozenset({"api.upstox.com"})
    assert upstox.SANDBOX_HOSTS == frozenset({"api-sandbox.upstox.com"})
    assert not upstox.PRODUCTION_HOSTS & upstox.SANDBOX_HOSTS
    assert upstox.DEFAULT_BASE_URL == "https://api.upstox.com/v3"
    assert upstox.SANDBOX_BASE_URL == "https://api-sandbox.upstox.com/v3"
    assert upstox.API_PATH_PREFIX == "/v3"
    assert VALIDATE_BASE_URL(upstox.SANDBOX_BASE_URL) == upstox.SANDBOX_BASE_URL


def test_evil_base_url_is_rejected_before_any_request() -> None:
    """A proxy host must never receive the bearer token."""
    with pytest.raises(upstox.ConfigError, match="allowlisted"):
        VALIDATE_BASE_URL("https://evil.example/proxy")
    client = FakeClient([])
    with pytest.raises(upstox.ConfigError):
        upstox.fetch_daily(
            CANONICAL_ID,
            "2024-01-02",
            "2024-01-02",
            token=TOKEN,
            http_client=client,
            resolve_instrument_key=_resolve,
            config=upstox.FetchConfig(base_url="https://evil.example/proxy"),
            enable_network=True,
        )
    assert not client.seen()


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://api.upstox.com/v3", "non-HTTPS"),
        ("https://u:p@api.upstox.com/v3", "credentials"),
        ("https://api.upstox.com:8443/v3", "port"),
        ("https://api.upstox.com/v3?x=1", "form"),
        ("https://api.upstox.com/v3#fragment", "form"),
        ("https://api.upstox.com/v3/../evil", "unsafe"),
        ("https://api.upstox.com/v3/%2e%2e/evil", "unsafe"),
        ("https://api.upstox.com/v2", "prefix"),
        ("https://api.upstox.com/v3/extra", "prefix"),
        ("https://api.upstox.com.evil.example/v3", "allowlisted"),
        ("https://api.upstox.com@evil.example/v3", "allowlisted"),
        ("https://sub.api.upstox.com/v3", "allowlisted"),
    ],
)
def test_unsafe_base_url_forms_are_rejected(url: str, message: str) -> None:
    """Non-HTTPS, credentials, traversal, ports and wrong paths fail closed."""
    with pytest.raises(upstox.ConfigError, match=message):
        VALIDATE_BASE_URL(url)


def test_environment_allowlists_are_separate() -> None:
    """A sandbox host is never accepted for a production fetch."""
    assert (
        VALIDATE_BASE_URL(upstox.SANDBOX_BASE_URL, "sandbox")
        == upstox.SANDBOX_BASE_URL
    )
    with pytest.raises(upstox.ConfigError, match="allowlisted"):
        VALIDATE_BASE_URL(upstox.SANDBOX_BASE_URL, "production")
    with pytest.raises(upstox.ConfigError, match="allowlisted"):
        VALIDATE_BASE_URL(upstox.PRODUCTION_BASE_URL, "sandbox")
    with pytest.raises(upstox.ConfigError):
        _fetch(config=upstox.FetchConfig(base_url=upstox.SANDBOX_BASE_URL))


def _request_url() -> str:
    """Return the validated URL used by the short single-date tests."""
    return BUILD_URL(
        upstox.FetchConfig(),
        "NSE_EQ|INE002A01018",
        upstox.DateRange("2024-01-02", "2024-01-02"),
    )


def test_cross_host_redirect_is_rejected_before_a_second_request() -> None:
    """A redirect to an unrelated host never receives the token."""
    evil = (
        "https://evil.example/v3/historical-candle/x/days/1/"
        "2024-01-02/2024-01-02"
    )
    client = FakeClient([_redirect(evil)])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        upstox.FailureClass.TRANSPORT_ERROR
    )
    assert len(client.seen()) == 1
    assert TOKEN not in repr(outcome)
    with pytest.raises(upstox.TransportError, match="disallowed redirect"):
        VALIDATE_REDIRECT(evil, _request_url(), upstox.PRODUCTION_HOSTS)


@pytest.mark.parametrize(
    "location",
    [
        "http://api.upstox.com/v3/historical-candle/x",
        "https://api.upstox.com:8443/v3/historical-candle/x",
        "https://u:p@api.upstox.com/v3/historical-candle/x",
        "https://api.upstox.com/v3/../evil",
        "https://api.upstox.com/v2/historical-candle/x",
        "https://api-sandbox.upstox.com/v3/historical-candle/x",
        "https://evil.example/v3/historical-candle/x",
        "//evil.example/v3/historical-candle/x",
    ],
)
def test_unsafe_redirect_targets_are_rejected(location: str) -> None:
    """Redirects may not leave HTTPS, the pinned host or the V3 prefix."""
    with pytest.raises(upstox.ConfigError, match="disallowed redirect"):
        VALIDATE_REDIRECT(location, _request_url(), upstox.PRODUCTION_HOSTS)


@pytest.mark.parametrize(
    "location",
    [
        _request_url(),
        "/v3/historical-candle/NSE_EQ%7CINE002A01018/days/1/"
        "2024-01-02/2024-01-02",
    ],
)
def test_same_host_redirect_is_followed(location: str) -> None:
    """An allowlisted same-host HTTPS redirect is followed with the token."""
    client = FakeClient([_redirect(location), _success([_row()])])
    outcome = _fetch(client=client)
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.records[0].session == "2024-01-02"
    assert len(client.seen()) == 2
    assert all(
        url.startswith("https://api.upstox.com/v3/historical-candle/")
        for url in client.seen()
    )
    assert client.headers[1]["Authorization"] == f"Bearer {TOKEN}"


def test_redirect_chain_is_bounded() -> None:
    """An endless redirect loop stops after the configured maximum."""
    same = _request_url()
    client = FakeClient(
        [_redirect(same) for _ in range(upstox.MAX_REDIRECTS + 1)]
    )
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        upstox.FailureClass.TRANSPORT_ERROR
    )
    assert len(client.seen()) == upstox.MAX_REDIRECTS + 1
    looping = FakeClient(
        [_redirect(same) for _ in range(upstox.MAX_REDIRECTS + 1)]
    )
    with pytest.raises(upstox.TransportError, match="too many redirects"):
        REQUEST_ONCE(looping, _request_url(), TOKEN)


def test_oversize_response_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Oversize bodies and declared lengths fail before parsing."""
    monkeypatch.setattr(upstox, "MAX_RESPONSE_BYTES", 64)
    client = FakeClient([upstox.HttpResponse(200, b"x" * 65, {})])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert "exceeds 64 bytes" in outcome.rejections[0].detail
    assert TOKEN not in repr(outcome)

    declared = FakeClient(
        [upstox.HttpResponse(200, b"", {"Content-Length": "65"})]
    )
    assert _fetch(client=declared).rejections[0].failure_class is (
        upstox.FailureClass.TRANSPORT_ERROR
    )


def test_streaming_response_read_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A streaming client cannot supply unbounded bytes."""

    class EndlessStream:
        """Minimal stream that produces bytes without ever ending."""

        status = 200
        headers: dict[str, str] = {}

        def __init__(self) -> None:
            self.reads = 0

        def read(self, size: int) -> bytes:
            """Return one full chunk on every call."""
            self.reads += 1
            return b"y" * size

        def count(self) -> int:
            """Expose the number of reads performed by the adapter."""
            return self.reads

    monkeypatch.setattr(upstox, "MAX_RESPONSE_BYTES", 64)
    stream = EndlessStream()
    client = FakeClient([stream])
    with pytest.raises(upstox.TransportError, match="exceeds 64 bytes"):
        REQUEST_ONCE(client, _request_url(), TOKEN)
    assert stream.count() >= 1


def test_timeout_and_client_exceptions_are_sanitised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Timeout and arbitrary client failures never expose the token."""

    class ExplodingClient:
        """Injected client that raises a token-bearing exception."""

        follow_redirects = False

        def __init__(self, error: Exception) -> None:
            self.error = error
            self.calls: list[str] = []

        def get(self, url: str, _headers: dict[str, str]) -> object:
            """Record the attempt, then fail with the configured exception."""
            self.calls.append(url)
            raise self.error

        def seen(self) -> tuple[str, ...]:
            """Return the attempted URLs."""
            return tuple(self.calls)

    for error in (
        TimeoutError(f"timed out carrying Bearer {TOKEN}"),
        RuntimeError(f"Authorization header was Bearer {TOKEN}"),
    ):
        client = ExplodingClient(error)
        outcome = _fetch(client=client)
        assert outcome.status == "REJECTED"
        rejection = outcome.rejections[0]
        assert rejection.failure_class is upstox.FailureClass.TRANSPORT_ERROR
        expected = (
            "request timed out"
            if isinstance(error, TimeoutError)
            else "transport failure"
        )
        assert rejection.detail == expected
        assert TOKEN not in repr(outcome)
        assert TOKEN not in caplog.text
        with pytest.raises(upstox.TransportError) as caught:
            REQUEST_ONCE(client, _request_url(), TOKEN)
        assert caught.value.__cause__ is None
        assert TOKEN not in str(caught.value)
        if isinstance(error, TimeoutError):
            assert "timed out" in str(caught.value)
        assert len(client.seen()) == 2


def test_bounded_timeout_is_passed_to_supporting_clients() -> None:
    """Injected clients receive a positive timeout within the hard bound."""

    class TimeoutClient:
        """Client that records the timeout it was given."""

        follow_redirects = False

        def __init__(self) -> None:
            self.timeouts: list[float] = []
            self.calls: list[str] = []

        def get(
            self, url: str, _headers: dict[str, str], timeout: float = 0
        ) -> object:
            """Return a valid response and record the timeout."""
            self.calls.append(url)
            self.timeouts.append(timeout)
            return _success([_row()])

        def seen(self) -> tuple[str, ...]:
            """Return the attempted URLs."""
            return tuple(self.calls)

    client = TimeoutClient()
    assert _fetch(client=client).status == "PARSED_NOT_RECONCILED"
    assert client.timeouts == [upstox.DEFAULT_TIMEOUT_SECONDS]
    assert 0 < client.timeouts[0] <= upstox.MAX_TIMEOUT_SECONDS
    assert len(client.seen()) == 1

    configured = TimeoutClient()
    config = upstox.FetchConfig(timeout_seconds=2.5)
    assert (
        _fetch(client=configured, config=config).status
        == "PARSED_NOT_RECONCILED"
    )
    assert configured.timeouts == [2.5]
    for timeout in (0, -1, upstox.MAX_TIMEOUT_SECONDS + 1):
        with pytest.raises(upstox.ConfigError):
            _fetch(config=upstox.FetchConfig(timeout_seconds=timeout))


def test_rate_limit_retries_are_bounded_and_classified() -> None:
    """Only rate limits are retried, and never beyond the hard bound."""
    limited = upstox.HttpResponse(
        429, b"", {"Retry-After": "1", "content-length": "0"}
    )
    config = upstox.FetchConfig(
        max_rate_limit_retries=upstox.MAX_RATE_LIMIT_RETRIES
    )
    recovered = FakeClient([limited, limited, limited, _success([_row()])])
    assert (
        _fetch(client=recovered, config=config).status
        == "PARSED_NOT_RECONCILED"
    )
    assert len(recovered.seen()) == 4

    exhausted = FakeClient([limited] * (upstox.MAX_RATE_LIMIT_RETRIES + 1))
    outcome = _fetch(client=exhausted, config=config)
    assert outcome.rejections[0].failure_class is (
        upstox.FailureClass.RATE_LIMIT
    )
    assert len(exhausted.seen()) == upstox.MAX_RATE_LIMIT_RETRIES + 1
    with pytest.raises(upstox.ConfigError):
        _fetch(
            config=upstox.FetchConfig(
                max_rate_limit_retries=upstox.MAX_RATE_LIMIT_RETRIES + 1
            )
        )


def test_module_never_imports_network_primitives() -> None:
    """Importing the adapter cannot open a socket or an HTTP connection."""
    source = (
        ROOT / "python" / "src" / "nirnay" / "providers" / "upstox" / "rest.py"
    ).read_text(encoding="utf-8")
    assert "import socket" not in source
    assert "urlopen" not in source
    assert "requests.get" not in source


# PR #84: the transport redirect policy is enforced in code before a token
# is sent. The clients below model manual, configurable and auto-following
# injected transports without opening any socket.

EVIL_URL = "https://evil.example/v3/historical-candle/x"


class FlagClient(FakeClient):
    """Manual client that advertises a client-level redirect flag."""

    def __init__(
        self, responses: list[object], attribute: str = "follow_redirects"
    ) -> None:
        super().__init__(responses)
        self.attribute = attribute
        setattr(self, attribute, True)

    def flag(self) -> object:
        """Return the current redirect flag."""
        return getattr(self, self.attribute)


class ReadOnlyFlagClient(FakeClient):
    """Auto-following client whose redirect flag cannot be disabled."""

    @property
    def follow_redirects(self) -> bool:
        """Always report automatic redirect following."""
        return True


class BudgetClient(FakeClient):
    """Client exposing a non-zero redirect budget."""

    def __init__(self, responses: list[object], writable: bool = False) -> None:
        super().__init__(responses)
        self._budget = 5
        self.writable = writable

    @property
    def max_redirects(self) -> int:
        """Return the number of redirects the client would follow."""
        return self._budget

    @max_redirects.setter
    def max_redirects(self, value: int) -> None:
        """Change the budget only when the fake is marked writable."""
        if self.writable:
            self._budget = value


class ExplicitRedirectClient(FakeClient):
    """Client whose get() accepts explicit redirect and timeout keywords."""

    def __init__(self, responses: list[object]) -> None:
        super().__init__(responses)
        self.options: list[dict[str, object]] = []

    def get(
        self,
        url: str,
        headers: dict[str, str],
        follow_redirects: bool = True,
        timeout: float = 0,
    ) -> object:
        """Record the enforced options and return the next queued response."""
        self.calls.append(url)
        self.headers.append(dict(headers))
        self.options.append(
            {"follow_redirects": follow_redirects, "timeout": timeout}
        )
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)


class KeywordRedirectClient(FakeClient):
    """Requests-like client whose get() forwards arbitrary keywords."""

    def __init__(self, responses: list[object]) -> None:
        super().__init__(responses)
        self.options: list[dict[str, object]] = []

    def get(
        self, url: str, headers: dict[str, str], **options: object
    ) -> object:
        """Record the enforced keywords and return the queued response."""
        self.calls.append(url)
        self.headers.append(dict(headers))
        self.options.append(dict(options))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)


def _followed_result() -> object:
    """Build a result that a client already followed to another URL."""
    return SimpleNamespace(
        status=200,
        headers={},
        url=EVIL_URL,
        history=(object(),),
    )


class UnknownClient:
    """Client interface with no control for automatic redirects."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, url: str, _headers: dict[str, str]) -> object:
        """Record a request that must never be made."""
        self.calls.append(url)
        return _success([_row()])

    def seen(self) -> tuple[str, ...]:
        """Return the attempted URLs."""
        return tuple(self.calls)


def test_transport_policy_check_is_explicit_and_public() -> None:
    """Callers and raw evidence can see the transport policy check."""
    assert callable(upstox.enforce_transport_policy)
    assert upstox.check_transport_policy is upstox.enforce_transport_policy
    assert upstox.REDIRECT_POLICY_KEY == "redirect_policy_enforced"
    assert upstox.MANUAL_REDIRECT_CONTROL == "manual"
    assert upstox.TRANSPORT_POLICY_REASON in upstox.TRANSPORT_REASONS
    assert upstox.enforce_transport_policy(FakeClient([])) == "manual"


@pytest.mark.parametrize("attribute", ["follow_redirects", "allow_redirects"])
def test_configurable_auto_follow_flag_is_disabled(attribute: str) -> None:
    """A settable auto-follow flag is pinned off before any request."""
    client = FlagClient([_success([_row()])], attribute)
    assert upstox.enforce_transport_policy(client) == "manual"
    assert getattr(client, attribute) is False
    assert not client.calls
    assert _fetch(client=client).status == "PARSED_NOT_RECONCILED"
    assert getattr(client, attribute) is False
    assert len(client.seen()) == 1


def test_client_without_any_redirect_control_is_rejected() -> None:
    """An uninterrogatable transport gets no token and makes no request."""
    client = UnknownClient()
    with pytest.raises(upstox.TransportError) as caught:
        _fetch(client=client)
    assert caught.value.reason == upstox.TRANSPORT_POLICY_REASON
    assert not client.seen()
    assert TOKEN not in str(caught.value)
    with pytest.raises(upstox.TransportError):
        upstox.enforce_transport_policy(client)


def test_call_level_redirect_controls_are_forced_off() -> None:
    """Explicit and keyword-only client controls receive False every hop."""
    same = _request_url()
    explicit = ExplicitRedirectClient([_redirect(same), _success([_row()])])
    assert upstox.enforce_transport_policy(explicit) == "follow_redirects"
    assert _fetch(client=explicit).status == "PARSED_NOT_RECONCILED"
    assert explicit.options == [
        {"follow_redirects": False, "timeout": upstox.DEFAULT_TIMEOUT_SECONDS},
        {"follow_redirects": False, "timeout": upstox.DEFAULT_TIMEOUT_SECONDS},
    ]

    keyword = KeywordRedirectClient([_success([_row()])])
    assert upstox.enforce_transport_policy(keyword) == "allow_redirects"
    assert _fetch(client=keyword).status == "PARSED_NOT_RECONCILED"
    assert keyword.options == [
        {
            "allow_redirects": False,
            "timeout": upstox.DEFAULT_TIMEOUT_SECONDS,
        }
    ]


def test_auto_following_client_is_rejected_before_any_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A client that cannot be pinned to manual handling gets no token."""
    client = ReadOnlyFlagClient([])
    with pytest.raises(upstox.TransportError) as caught:
        _fetch(client=client)
    assert caught.value.reason == upstox.TRANSPORT_POLICY_REASON
    assert not client.seen()
    assert TOKEN not in str(caught.value)
    assert TOKEN not in caplog.text
    with pytest.raises(upstox.TransportError, match="automatic redirects"):
        upstox.enforce_transport_policy(client)
    with pytest.raises(upstox.TransportError):
        REQUEST_ONCE(client, _request_url(), TOKEN)


def test_redirect_budget_is_reduced_to_zero_when_writable() -> None:
    """An equivalent redirect-budget control is pinned to zero hops."""
    writable = BudgetClient([_success([_row()])], writable=True)
    assert upstox.enforce_transport_policy(writable) == "manual"
    assert writable.max_redirects == 0
    assert _fetch(client=writable).status == "PARSED_NOT_RECONCILED"

    stubborn = BudgetClient([])
    with pytest.raises(upstox.TransportError) as caught:
        upstox.enforce_transport_policy(stubborn)
    assert caught.value.reason == upstox.TRANSPORT_POLICY_REASON
    assert not stubborn.seen()


def test_result_already_followed_by_the_client_is_rejected() -> None:
    """A silent client-side follow cannot be accepted as a clean response."""
    client = FakeClient([_followed_result()])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        upstox.FailureClass.TRANSPORT_ERROR
    )
    assert outcome.rejections[0].detail == upstox.TRANSPORT_POLICY_REASON
    assert TOKEN not in repr(outcome)
    with pytest.raises(upstox.TransportError) as caught:
        REQUEST_ONCE(FakeClient([_followed_result()]), _request_url(), TOKEN)
    assert caught.value.__cause__ is None


def test_off_host_redirect_is_inspected_after_policy_is_pinned() -> None:
    """A configurable client still cannot forward credentials off-host."""
    client = FlagClient([_redirect(EVIL_URL)])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        upstox.FailureClass.TRANSPORT_ERROR
    )
    assert outcome.rejections[0].detail == "disallowed redirect target"
    assert client.seen() == (_request_url(),)
    assert client.flag() is False
    assert TOKEN not in repr(outcome)


def test_credentials_are_reapplied_only_to_approved_destinations() -> None:
    """Each hop gets fresh credentials only after destination validation."""
    same = _request_url()
    client = ExplicitRedirectClient([_redirect(same), _success([_row()])])
    assert _fetch(client=client).status == "PARSED_NOT_RECONCILED"
    assert client.seen() == (same, same)
    assert all(
        url.startswith("https://api.upstox.com/v3/historical-candle/")
        for url in client.seen()
    )
    assert all(
        header["Authorization"] == f"Bearer {TOKEN}"
        for header in client.headers
    )
    assert all(option["follow_redirects"] is False for option in client.options)

    hostile = KeywordRedirectClient([_redirect(EVIL_URL)])
    assert _fetch(client=hostile).status == "REJECTED"
    assert hostile.seen() == (same,)
    assert all(
        url.startswith("https://api.upstox.com/v3/") for url in hostile.seen()
    )
    assert all(
        header["Authorization"] == f"Bearer {TOKEN}"
        for header in hostile.headers
    )
    assert all(option["allow_redirects"] is False for option in hostile.options)


@pytest.mark.parametrize(
    "location",
    [
        "https://api.upstox.com/v3/historical-candle/x?token=abc",
        "https://api.upstox.com/v3/historical-candle/x#fragment",
        "https://u:p@api.upstox.com/v3/historical-candle/x",
        "https://api.upstox.com/v3/../evil",
        "https://api.upstox.com/v3/%2e%2e/evil",
        "//evil.example/v3/historical-candle/x",
    ],
)
def test_redirect_hop_rejects_unsafe_targets(location: str) -> None:
    """Query, fragment, credentials and traversal never reach a second hop."""
    client = FlagClient([_redirect(location)])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].detail == "disallowed redirect target"
    assert client.seen() == (_request_url(),)
    with pytest.raises(upstox.TransportError, match="disallowed redirect"):
        VALIDATE_REDIRECT(
            location, _request_url(), upstox.PRODUCTION_HOSTS, "api.upstox.com"
        )


def test_redirect_chain_is_bounded_with_explicit_controls() -> None:
    """Redirect budgets hold for both explicit and keyword client controls."""
    same = _request_url()
    responses = [_redirect(same)] * (upstox.MAX_REDIRECTS + 1)
    for client in (FlagClient(responses), ExplicitRedirectClient(responses)):
        outcome = _fetch(client=client)
        assert outcome.status == "REJECTED"
        assert outcome.rejections[0].detail == "too many redirects"
        assert len(client.seen()) == upstox.MAX_REDIRECTS + 1


def test_limits_and_retries_hold_with_explicit_redirect_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout, size and rate-limit bounds remain after policy enforcement."""
    limited = upstox.HttpResponse(429, b"", {"Retry-After": "1"})
    config = upstox.FetchConfig(max_rate_limit_retries=1)
    client = ExplicitRedirectClient([limited, _success([_row()])])
    assert (
        _fetch(client=client, config=config).status == "PARSED_NOT_RECONCILED"
    )
    assert len(client.seen()) == 2
    assert all(option["follow_redirects"] is False for option in client.options)
    assert all(
        option["timeout"] == upstox.DEFAULT_TIMEOUT_SECONDS
        for option in client.options
    )

    monkeypatch.setattr(upstox, "MAX_RESPONSE_BYTES", 64)
    oversized = ExplicitRedirectClient(
        [upstox.HttpResponse(200, b"x" * 65, {})]
    )
    outcome = _fetch(client=oversized)
    assert outcome.status == "REJECTED"
    assert "exceeds 64 bytes" in outcome.rejections[0].detail
    assert TOKEN not in repr(outcome)


def test_raw_manifest_records_enforced_redirect_policy(tmp_path: Path) -> None:
    """Raw evidence states that the transport policy was checked."""
    config = upstox.FetchConfig(raw_dir=tmp_path)
    outcome = _fetch(config=config)
    assert outcome.status == "PARSED_NOT_RECONCILED"
    manifest_path = next(tmp_path.glob("*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest[upstox.REDIRECT_POLICY_KEY] is True
    assert TOKEN not in manifest_path.read_text(encoding="utf-8")
    assert upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID) == outcome


def test_historical_session_omission_is_explicit_in_raw_evidence(
    tmp_path: Path,
) -> None:
    """Omission is recorded; replay sessions still never verify a calendar."""
    config = upstox.FetchConfig(raw_dir=tmp_path)
    rows = [
        _row(),
        _row(stamp="2024-01-03T00:00:00+05:30"),
    ]
    assert (
        _fetch(rows, config=config, end="2024-01-04").status
        == "PARSED_NOT_RECONCILED"
    )
    manifest = json.loads(
        next(tmp_path.glob("*.manifest.json")).read_text(encoding="utf-8")
    )
    assert manifest["calendar"]["verification_status"] == "ABSENT"
    assert manifest[upstox.SESSION_OMISSION_KEY] is True

    replayed = upstox.replay_daily(
        tmp_path,
        canonical_id=CANONICAL_ID,
        expected_sessions=["2024-01-02", "2024-01-03", "2024-01-04"],
    )
    assert replayed.status == "PARSED_NOT_RECONCILED"
    assert replayed.missing_dates == ("2024-01-04",)
    assert replayed.rejections == ()


def test_completeness_statuses_are_explicit_and_never_inferred() -> None:
    """Three explicit statuses follow only from parsed and calendar evidence."""
    one = _fetch([_row()])
    assert one.status == "PARSED_NOT_RECONCILED"
    assert one.missing_dates == ()

    config = upstox.FetchConfig(expected_sessions=["2024-01-02"])
    unverified = _fetch([_row()], config=config)
    assert unverified.status == "PARSED_NOT_RECONCILED"
    assert unverified.missing_dates == ()

    rejected = _fetch([_row(volume=-1)])
    assert rejected.status == "REJECTED"
    assert rejected.rejections[0].reason == "invalid volume"

    invalid = _fetch(
        [_row()],
        config=upstox.FetchConfig(expected_sessions=["not-a-date"]),
    )
    assert invalid.status == "REJECTED"


def test_replay_without_expected_sessions_is_not_reconciled(
    tmp_path: Path,
) -> None:
    """Replay of a calendar-free fetch never claims COMPLETE."""
    config = upstox.FetchConfig(raw_dir=tmp_path)
    _fetch(config=config)
    replayed = upstox.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
    assert replayed.status == "PARSED_NOT_RECONCILED"
    assert replayed.records[0].session == "2024-01-02"


def test_fetch_outcome_rejects_unknown_status() -> None:
    """Only the four documented outcome statuses are constructible."""
    assert tuple(item.value for item in upstox.OutcomeStatus) == (
        "PARSED_NOT_RECONCILED",
        "PARTIAL",
        "COMPLETE",
        "REJECTED",
    )
    fetched = _fetch([_row()])
    with pytest.raises(ValueError, match="invalid outcome status"):
        replace(fetched, status="OK")


def test_websocket_market_feed_policy_is_documented_as_separate() -> None:
    """Market Feed V3 must not reuse the historical HTTP redirect policy."""
    doc = upstox.__doc__ or ""
    assert "WebSocket Market Feed V3" in doc
    assert "must NOT reuse" in doc
    assert "future work" in doc


def test_fabricated_single_date_list_is_not_complete() -> None:
    """A caller list that declares one date cannot produce COMPLETE."""
    config = upstox.FetchConfig(expected_sessions=["2024-01-02"])
    outcome = _fetch([_row()], config=config)
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.records[0].session == "2024-01-02"
    assert outcome.rejections == ()


def test_out_of_range_candles_are_rejected_with_zero_records() -> None:
    """Candles outside the request window, including a Saturday, are rejected."""
    rows = [
        _row(stamp="2024-01-03T00:00:00+05:30"),
        _row(stamp="2024-01-06T00:00:00+05:30"),  # 2024-01-06 is a Saturday.
    ]
    outcome = _fetch(rows)
    assert outcome.status == "REJECTED"
    assert outcome.records == ()
    assert [item.reason for item in outcome.rejections] == [
        "out-of-range candle",
        "out-of-range candle",
    ]
    assert [item.detail for item in outcome.rejections] == [
        "2024-01-03",
        "2024-01-06",
    ]


def test_verified_calendar_drives_completeness_statuses(
    tmp_path: Path,
) -> None:
    """Only a real verified artifact can produce COMPLETE or PARTIAL."""
    calendar = _verified_calendar(tmp_path)
    assert vc.is_verified_calendar(calendar)
    assert calendar.verification_token == upstox.VERIFIER_TOKEN
    config = upstox.FetchConfig(expected_sessions=calendar)
    both = [
        _row(stamp="2024-01-02T00:00:00+05:30"),
        _row(stamp="2024-01-03T00:00:00+05:30"),
    ]
    complete = _fetch(both, config=config, end="2024-01-03")
    assert complete.status == "COMPLETE"
    assert complete.rejections == ()
    assert len(complete.records) == 2

    partial = _fetch([_row()], config=config, end="2024-01-03")
    assert partial.status == "PARTIAL"
    assert partial.missing_dates == ("2024-01-03",)

    narrow = _verified_calendar(tmp_path / "narrow", ("2024-01-02",))
    rejected = _fetch(
        both,
        config=upstox.FetchConfig(expected_sessions=narrow),
        end="2024-01-03",
    )
    assert rejected.status == "REJECTED"
    assert [item.reason for item in rejected.rejections] == [
        "unexpected session"
    ]
    assert rejected.rejections[0].detail == "2024-01-03"
    assert [row.session for row in rejected.records] == ["2024-01-02"]

    uncovered = _fetch(
        [_row()],
        config=config,
        start="2025-01-02",
        end="2025-01-02",
    )
    assert uncovered.status == "REJECTED"
    assert "verified calendar does not cover range" in [
        item.reason for item in uncovered.rejections
    ]


def test_replay_binds_verified_calendar_and_rejects_replacement(
    tmp_path: Path,
) -> None:
    """A stored verified calendar survives replay; a different one is refused."""
    calendar = _verified_calendar(tmp_path / "stored")
    raw_dir = tmp_path / "raw"
    config = upstox.FetchConfig(raw_dir=raw_dir, expected_sessions=calendar)
    both = [
        _row(stamp="2024-01-02T00:00:00+05:30"),
        _row(stamp="2024-01-03T00:00:00+05:30"),
    ]
    fetched = _fetch(both, config=config, end="2024-01-03")
    assert fetched.status == "COMPLETE"

    manifest = json.loads(
        next(raw_dir.glob("*.manifest.json")).read_text(encoding="utf-8")
    )
    block = manifest["calendar"]
    assert block["verification_status"] == "VERIFIED"
    assert block["calendar_id"] == calendar.calendar_id
    assert block["source_artifact_digest"] == calendar.source_artifact_digest
    assert block["capture_manifest_digest"] == calendar.capture_manifest_digest
    assert block["timezone"] == calendar.timezone
    assert block["sessions"] == list(calendar.sessions)
    assert block["expected_sessions"] == ["2024-01-02", "2024-01-03"]

    unanchored = upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)
    assert unanchored.status == "PARSED_NOT_RECONCILED"
    replayed = upstox.replay_daily(
        raw_dir, canonical_id=CANONICAL_ID, expected_sessions=calendar
    )
    assert replayed == fetched
    assert replayed.status == "COMPLETE"

    other = _verified_calendar(tmp_path / "other", ("2024-01-02",))
    with pytest.raises(upstox.ReplayError, match="calendar mismatch"):
        upstox.replay_daily(
            raw_dir, canonical_id=CANONICAL_ID, expected_sessions=other
        )
    with pytest.raises(upstox.ReplayError, match="calendar mismatch"):
        upstox.replay_daily(
            raw_dir,
            canonical_id=CANONICAL_ID,
            expected_sessions=["2024-01-02"],
        )

    partial_dir = tmp_path / "raw-partial"
    partial_config = upstox.FetchConfig(
        raw_dir=partial_dir, expected_sessions=calendar
    )
    partial = _fetch([_row()], config=partial_config, end="2024-01-03")
    assert partial.status == "PARTIAL"
    replayed_partial = upstox.replay_daily(
        partial_dir, canonical_id=CANONICAL_ID, expected_sessions=calendar
    )
    assert replayed_partial == partial
    assert replayed_partial.status == "PARTIAL"


def test_forged_calendar_never_completes(tmp_path: Path) -> None:
    """A direct-constructed or bypassed calendar cannot claim completion."""
    forged = _forged_calendar(tmp_path)
    assert not vc.is_verified_calendar(forged)
    assert not vc.is_verified_calendar(["2024-01-02"])
    assert not vc.is_verified_calendar(lambda start, _end: [start])

    config = upstox.FetchConfig(expected_sessions=forged)
    try:
        outcome = _fetch([_row()], config=config)
    except upstox.ConfigError:
        pass  # Fail-closed configuration rejection is also an acceptable gate.
    else:
        assert outcome.status != "COMPLETE"


def test_authorization_uses_headers_not_url_for_requests_and_httpx() -> None:
    secret = "credential-that-must-not-leak"
    url = "https://api.upstox.com/v3/example?unit=days"
    calls = {}

    def requests_shaped_get(url, params=None, headers=None, timeout=0):
        calls["params"] = params
        calls["headers"] = headers
        return upstox.HttpResponse(200, b"{}", {})

    upstox._call_get(requests_shaped_get, url, {"Authorization": secret}, 1.0)
    assert calls["params"] is None
    assert calls["headers"] == {"Authorization": secret}

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={})
        )
    ) as client:
        upstox._call_get(client.get, url, {"Authorization": secret}, 1.0)
    assert secret not in url


def test_httpx_request_carries_authorization_only_in_headers() -> None:
    secret = "credential-that-must-not-leak"
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        upstox._call_get(
            client.get,
            "https://api.upstox.com/v3/example?unit=days",
            {"Authorization": secret},
            1.0,
        )
    assert len(seen) == 1
    assert seen[0].headers["Authorization"] == secret
    assert secret not in str(seen[0].url)


def _raw_manifest(raw_dir: Path) -> tuple[Path, dict[str, object]]:
    """Read the one replay manifest produced by a fixture."""
    path = next(raw_dir.glob("*.manifest.json"))
    return path, json.loads(path.read_text(encoding="utf-8"))


def _write_raw_manifest(path: Path, manifest: dict[str, object]) -> None:
    """Persist one adversarial replay manifest mutation."""
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _verified_raw_fixture(
    tmp_path: Path,
) -> tuple[object, Path, Path, dict[str, object]]:
    """Create COMPLETE raw evidence tied to a synthetic on-disk calendar."""
    calendar = _verified_calendar(tmp_path / "stored")
    raw_dir = tmp_path / "raw"
    config = upstox.FetchConfig(raw_dir=raw_dir, expected_sessions=calendar)
    rows = [
        _row(),
        _row(stamp="2024-01-03T00:00:00+05:30"),
    ]
    fetched = _fetch(rows, config=config, end="2024-01-03")
    assert fetched.status == "COMPLETE"
    manifest_path, manifest = _raw_manifest(raw_dir)
    assert manifest["version"] == upstox.MANIFEST_VERSION == 2
    return calendar, raw_dir, manifest_path, manifest


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sessions", ["2024-01-02"]),
        ("source_artifact_digest", "0" * 64),
        ("capture_manifest_digest", "0" * 64),
    ],
)
def test_replay_rejects_edited_verified_calendar_metadata(
    tmp_path: Path, field: str, value: object
) -> None:
    """Replay fields cannot manufacture a different verified calendar."""
    _calendar, raw_dir, path, manifest = _verified_raw_fixture(tmp_path)
    manifest["calendar"][field] = value
    _write_raw_manifest(path, manifest)
    with pytest.raises(upstox.ReplayError, match="calendar"):
        upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


def test_replay_reverifies_original_calendar_artifact(tmp_path: Path) -> None:
    """Changing the original artifact after fetch fails verification closed."""
    calendar, raw_dir, _path, manifest = _verified_raw_fixture(tmp_path)
    block = manifest["calendar"]
    artifact = Path(block["source_artifact_root"]) / "sessions.json"
    artifact.write_bytes(b'["2024-01-02"]')
    for supplied in (None, calendar):
        with pytest.raises(
            upstox.ReplayError, match="calendar verification failed"
        ):
            upstox.replay_daily(
                raw_dir,
                canonical_id=CANONICAL_ID,
                expected_sessions=supplied,
            )


def test_replay_reverifies_original_calendar_manifest(tmp_path: Path) -> None:
    """Changed source sessions cannot be hidden by unchanged replay metadata."""
    _calendar, raw_dir, _path, manifest = _verified_raw_fixture(tmp_path)
    block = manifest["calendar"]
    source = Path(block["source_manifest_path"])
    original = json.loads(source.read_text(encoding="utf-8"))
    original["sessions"] = ["2024-01-02"]
    source.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(
        upstox.ReplayError, match="calendar verification failed"
    ):
        upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


def test_replay_calendar_origin_substitution_cannot_self_authorize(
    tmp_path: Path,
) -> None:
    """A valid replacement origin still needs independent caller authority."""
    original, raw_dir, path, manifest = _verified_raw_fixture(tmp_path)
    replacement = _verified_calendar(
        tmp_path / "replacement", ("2024-01-02",)
    )
    manifest["calendar"] = upstox._calendar_block(
        replacement, ("2024-01-02",)
    )
    _write_raw_manifest(path, manifest)

    replayed = upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)
    assert replayed.status == "PARSED_NOT_RECONCILED"
    with pytest.raises(upstox.ReplayError, match="calendar mismatch"):
        upstox.replay_daily(
            raw_dir, canonical_id=CANONICAL_ID, expected_sessions=original
        )


@pytest.mark.parametrize(
    "location", ["manifest", "calendar", "batch", "request"]
)
def test_replay_rejects_unknown_manifest_members(
    tmp_path: Path, location: str
) -> None:
    """Every versioned replay object rejects unrecognized fields."""
    raw_dir = tmp_path / "raw"
    _fetch(config=upstox.FetchConfig(raw_dir=raw_dir))
    path, manifest = _raw_manifest(raw_dir)
    targets = {
        "manifest": manifest,
        "calendar": manifest["calendar"],
        "batch": manifest["batches"][0],
        "request": manifest["batches"][0]["request"],
    }
    targets[location]["unexpected"] = True
    _write_raw_manifest(path, manifest)
    with pytest.raises(upstox.ReplayError, match="members mismatch"):
        upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


@pytest.mark.parametrize(
    ("location", "field"),
    [
        ("manifest", "instrument_key"),
        ("calendar", "capture_manifest_digest"),
        ("batch", "start"),
        ("request", "url"),
    ],
)
def test_replay_rejects_missing_required_manifest_members(
    tmp_path: Path, location: str, field: str
) -> None:
    """Required v2 evidence cannot be omitted without an explicit error."""
    raw_dir = tmp_path / "raw"
    _fetch(config=upstox.FetchConfig(raw_dir=raw_dir))
    path, manifest = _raw_manifest(raw_dir)
    targets = {
        "manifest": manifest,
        "calendar": manifest["calendar"],
        "batch": manifest["batches"][0],
        "request": manifest["batches"][0]["request"],
    }
    targets[location].pop(field)
    _write_raw_manifest(path, manifest)
    with pytest.raises(upstox.ReplayError):
        upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


@pytest.mark.parametrize(
    ("location", "field", "value"),
    [
        ("manifest", "instrument_key", "NSE_EQ|INE585B01010"),
        ("request", "instrument_key", "NSE_EQ|INE585B01010"),
        ("request", "url", "https://api.upstox.com/v3/evil"),
        ("manifest", upstox.REDIRECT_POLICY_KEY, False),
    ],
)
def test_replay_binds_provider_key_url_and_redirect_policy(
    tmp_path: Path, location: str, field: str, value: object
) -> None:
    """Provider identity and every recorded request must agree exactly."""
    raw_dir = tmp_path / "raw"
    _fetch(config=upstox.FetchConfig(raw_dir=raw_dir))
    path, manifest = _raw_manifest(raw_dir)
    target = (
        manifest
        if location == "manifest"
        else manifest["batches"][0]["request"]
    )
    target[field] = value
    _write_raw_manifest(path, manifest)
    with pytest.raises(upstox.ReplayError):
        upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


@pytest.mark.parametrize("mutation", ["window", "order", "count"])
def test_replay_requires_canonical_batch_schedule(
    tmp_path: Path, mutation: str
) -> None:
    """Batch windows, ordering and count are recomputed, not trusted."""
    raw_dir = tmp_path / "raw"
    stamps = ["2024-01-01", "2024-01-03", "2024-01-05"]
    client = FakeClient(
        [_success([_row(stamp=f"{day}T00:00:00+05:30")]) for day in stamps]
    )
    fetched = _fetch(
        client=client,
        config=upstox.FetchConfig(raw_dir=raw_dir, max_days_per_request=2),
        start="2024-01-01",
        end="2024-01-05",
    )
    assert upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID) == fetched
    path, manifest = _raw_manifest(raw_dir)
    if mutation == "window":
        manifest["batches"][0]["start"] = "2024-01-02"
    elif mutation == "order":
        manifest["batches"][0], manifest["batches"][1] = (
            manifest["batches"][1],
            manifest["batches"][0],
        )
    else:
        manifest["batches"].pop()
    _write_raw_manifest(path, manifest)
    with pytest.raises(upstox.ReplayError, match="batch schedule mismatch"):
        upstox.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


def test_legacy_incomplete_upstox_manifest_never_completes(
    tmp_path: Path,
) -> None:
    """V1 raw data remains readable without v2 request/origin authority."""
    calendar, raw_dir, path, manifest = _verified_raw_fixture(tmp_path)
    manifest["version"] = upstox.LEGACY_MANIFEST_VERSION
    for name in (
        "source_manifest_path",
        "source_artifact_root",
        "source_trust_root",
    ):
        manifest["calendar"].pop(name)
    for batch in manifest["batches"]:
        batch.pop("request")
    _write_raw_manifest(path, manifest)
    for supplied in (None, calendar):
        replayed = upstox.replay_daily(
            raw_dir,
            canonical_id=CANONICAL_ID,
            expected_sessions=supplied,
        )
        assert replayed.status == "PARSED_NOT_RECONCILED"
        assert len(replayed.records) == 2
