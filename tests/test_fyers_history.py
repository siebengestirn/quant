"""Offline contract tests for the FYERS historical daily adapter.

Every HTTP response below is supplied by an in-memory fake client; no test
opens a socket or contacts a provider. Live entitlement and qualification
remain PENDING. The documented GET query contract and the
``app_id:access_token`` header convention are not live-verified behaviours.
"""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

import nirnay.providers.fyers.history as fyers
from nirnay.data import verified_calendar as vc

ROOT = Path(__file__).resolve().parent.parent
# Same module identity as the adapter's sibling import, so calendar objects
# built here pass the adapter's isinstance checks.

CANONICAL_ID = "INE002A01018"
SYMBOL = "NSE:SBIN-EQ"
APP_ID = "unit-test-app-id"
TOKEN = "unit-test-token"
NO_OI = object()
DEFAULT_EPOCH = object()

# Public aliases keep the contract tests explicit without reaching into
# protected module internals.
VALIDATE_BASE_URL = vars(fyers)["_validate_base_url"]
VALIDATE_REDIRECT = vars(fyers)["_validate_redirect"]
BUILD_URL = vars(fyers)["_build_url"]
BUILD_REQUEST_URL = vars(fyers)["_build_request_url"]
BUILD_QUERY = vars(fyers)["_build_query"]
REQUEST_ONCE = vars(fyers)["_request"]


class FakeClient:
    """Deterministic in-memory HTTP client that never opens a socket."""

    follow_redirects = False

    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def get(self, url: str, headers: dict[str, str]) -> object:
        """Return the next queued response and record the GET request."""
        self.calls.append(url)
        self.headers.append(dict(headers))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)

    def seen(self) -> tuple[str, ...]:
        """Return recorded URLs for assertions about redirect safety."""
        return tuple(self.calls)


def _epoch(day: str = "2024-01-02") -> int:
    """Return the Unix epoch for midnight in Asia/Kolkata."""
    local = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    return int(local.timestamp())


def _row(
    epoch: object = DEFAULT_EPOCH,
    opening: object = 100,
    high: object = 110,
    low: object = 95,
    close: object = 105,
    volume: object = 1000,
    oi: object = NO_OI,
) -> list[object]:
    """Build one six- or seven-field FYERS candle."""
    row: list[object] = [
        _epoch() if epoch is DEFAULT_EPOCH else epoch,
        opening,
        high,
        low,
        close,
        volume,
    ]
    if oi is not NO_OI:
        row.append(oi)
    return row


def _success(
    rows: list[object] | None = None,
    *,
    status: str = "ok",
    code: object = 200,
) -> object:
    """Build a successful official-shape FYERS response."""
    body = json.dumps(
        {
            "s": status,
            "code": code,
            "message": "",
            "candles": _row() if rows is None else rows,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return fyers.HttpResponse(200, body, {})


def _expected_query(
    start: str = "2024-01-02", end: str = "2024-01-02", oi_flag: int = 0
) -> str:
    """Build the exact expected percent-encoded GET query string."""
    return (
        f"symbol=NSE%3ASBIN-EQ&resolution=D&date_format=1"
        f"&range_from={start}&range_to={end}&cont_flag=0&oi_flag={oi_flag}"
    )


def _expected_url(
    start: str = "2024-01-02", end: str = "2024-01-02", oi_flag: int = 0
) -> str:
    """Build the exact documented GET target."""
    return f"https://api-t1.fyers.in/data/history?{_expected_query(start, end, oi_flag)}"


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
        client = FakeClient([_success(rows)])
    return fyers.fetch_daily(
        CANONICAL_ID,
        start,
        end,
        app_id=APP_ID,
        token=TOKEN,
        http_client=client,
        resolve_instrument_id=lambda _: SYMBOL,
        config=config,
        enable_network=True,
    )


def _request_url() -> str:
    """Return the validated URL used by the short single-date tests."""
    return BUILD_REQUEST_URL(
        fyers.FetchConfig(),
        SYMBOL,
        fyers.DateRange("2024-01-02", "2024-01-02"),
    )


def _redirect(location: str) -> object:
    """Build a redirect response carrying one Location header."""
    return fyers.HttpResponse(302, b"", {"Location": location})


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
        "source_artifact_digest": fyers.sha256_hex(artifact_bytes),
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


def test_module_declares_offline_scope_and_no_trading() -> None:
    """The adapter must never imply live qualification or trading support."""
    doc = fyers.__doc__ or ""
    assert "OFFLINE" in doc
    assert "NO TRADE" in doc
    assert "Data Socket" in doc
    assert "no live qualification" in doc
    assert fyers.DEFAULT_BASE_URL == "https://api-t1.fyers.in"
    assert fyers.ALLOWED_HOSTS == frozenset({"api-t1.fyers.in"})
    assert fyers.HISTORICAL_PATH == "/data/history"
    assert fyers.AUTH_HEADER_NAME == "Authorization"
    assert "GET" in doc and "app_id:access_token" in doc
    assert "entitlement" in doc
    assert fyers.DEFAULT_RESOLUTION == "D"
    assert fyers.DEFAULT_OI_FLAG == 0


def test_no_network_primitives_or_feed_or_trading_interfaces() -> None:
    """Import cannot open a socket, use the feed endpoint or place orders."""
    source = (
        ROOT
        / "python"
        / "src"
        / "nirnay"
        / "providers"
        / "fyers"
        / "history.py"
    ).read_text(encoding="utf-8")
    for forbidden in (
        "import socket",
        "urlopen",
        "requests.get",
        "urllib.request",
        "wss://",
        "datastream.fyers.in",
        "dataSock",
        "place_order",
        "cancel_order",
        "Bearer",
        "Content-Type",
        "body_b64",
        "http_client.post",
    ):
        assert forbidden not in source
    names = tuple(vars(fyers))
    assert not any(
        "order" in name.lower() or "trade" in name.lower() for name in names
    )


def test_fetch_requires_explicit_network_opt_in() -> None:
    """The default enable_network=False refuses to run any request."""
    client = FakeClient([])
    with pytest.raises(fyers.NetworkDisabledError):
        fyers.fetch_daily(
            CANONICAL_ID,
            "2024-01-02",
            "2024-01-02",
            app_id=APP_ID,
            token=TOKEN,
            http_client=client,
            resolve_instrument_id=lambda _: SYMBOL,
        )
    assert not client.seen()


def test_valid_candle_is_accepted_with_exact_raw_bytes() -> None:
    """A canonical six-field candle validates with exact bytes and digest."""
    response = _success([_row()])
    outcome = _fetch(client=FakeClient([response]))
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.rejections == ()
    assert outcome.provider_instrument_id == SYMBOL
    assert len(outcome.records) == 1
    candle = outcome.records[0]
    assert candle.market_date == "2024-01-02"
    assert candle.epoch == _epoch()
    assert (candle.open, candle.high, candle.low, candle.close) == (
        100.0,
        110.0,
        95.0,
        105.0,
    )
    assert candle.volume == 1000
    assert candle.volume_validity is fyers.VolumeValidity.VALID
    assert candle.open_interest is None
    assert candle.open_interest_validity is (
        fyers.OpenInterestValidity.UNAVAILABLE
    )
    assert outcome.raw_bodies == (response.body,)
    assert outcome.raw_digests == (fyers.sha256_hex(response.body),)
    assert TOKEN not in repr(outcome)
    assert APP_ID not in repr(outcome)


def test_exact_get_url_query_and_header_contract() -> None:
    """The documented GET target, query string and header value are exact."""
    client = FakeClient([_success([_row()])])
    assert _fetch(client=client).status == "PARSED_NOT_RECONCILED"
    assert client.calls == [_expected_url()]
    assert client.calls[0].startswith("https://api-t1.fyers.in/data/history?")
    assert client.headers[0] == {
        "Accept": "application/json",
        "Authorization": f"{APP_ID}:{TOKEN}",
    }
    metadata = (
        _fetch(client=FakeClient([_success([_row()])])).batches[0].request
    )
    assert metadata.url == _expected_url()
    assert metadata.query == _expected_query()
    assert metadata.header_names == ("Accept", "Authorization")
    assert (
        BUILD_QUERY(
            fyers.FetchConfig(),
            SYMBOL,
            fyers.DateRange("2024-01-02", "2024-01-02"),
        )
        == _expected_query()
    )
    assert BUILD_URL(fyers.FetchConfig()) == (
        "https://api-t1.fyers.in/data/history"
    )


def test_bearer_and_json_body_contract_is_gone() -> None:
    """No Bearer scheme, request body or configurable auth convention remains."""
    client = FakeClient([_success([_row()])])
    outcome = _fetch(client=client)
    assert TOKEN not in repr(outcome)
    assert "Bearer" not in repr(outcome)
    assert "Content-Type" not in client.headers[0]
    assert not hasattr(fyers.FetchConfig(), "auth_scheme")
    assert not hasattr(fyers.FetchConfig(), "auth_header_name")
    source = (
        ROOT
        / "python"
        / "src"
        / "nirnay"
        / "providers"
        / "fyers"
        / "history.py"
    ).read_text(encoding="utf-8")
    assert "Bearer" not in source
    assert "body_b64" not in source
    assert "json.dumps(payload" not in source


def test_app_id_and_token_are_validated_without_echo() -> None:
    """Neither credential is echoed, stored, or sent when malformed."""
    for name, value in (
        ("app_id", ""),
        ("app_id", " bad-id"),
        ("app_id", "a:b"),
        ("app_id", "bad\nid"),
        ("token", ""),
        ("token", "bad\nid"),
    ):
        client = FakeClient([])
        credentials = {"app_id": APP_ID, "token": TOKEN}
        credentials[name] = value
        with pytest.raises(fyers.ConfigError) as caught:
            fyers.fetch_daily(
                CANONICAL_ID,
                "2024-01-02",
                "2024-01-02",
                http_client=client,
                resolve_instrument_id=lambda _: SYMBOL,
                enable_network=True,
                **credentials,
            )
        if value:
            assert value not in str(caught.value)
        assert not client.seen()


def test_oi_flag_one_accepts_seventh_field_without_fabrication() -> None:
    """With oi_flag=1 real OI is recorded and the sentinel stays unavailable."""
    config = fyers.FetchConfig(oi_flag=1)
    client = FakeClient([_success([_row(oi=1234)])])
    outcome = _fetch(client=client, config=config)
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.records[0].open_interest == 1234
    assert outcome.records[0].open_interest_validity is (
        fyers.OpenInterestValidity.VALID
    )
    assert client.calls[0] == _expected_url(oi_flag=1)

    sentinel = _fetch(
        client=FakeClient([_success([_row(oi=-1)])]), config=config
    )
    assert sentinel.status == "PARSED_NOT_RECONCILED"
    assert sentinel.records[0].open_interest is None
    assert sentinel.records[0].open_interest_validity is (
        fyers.OpenInterestValidity.UNAVAILABLE
    )


@pytest.mark.parametrize("value", [-2, -100, 2**63, 1.5, True, "12"])
def test_invalid_open_interest_is_rejected(value: object) -> None:
    """Negative sentinels other than -1, fractions and bounds fail closed."""
    config = fyers.FetchConfig(oi_flag=1)
    outcome = _fetch(
        client=FakeClient([_success([_row(oi=value)])]), config=config
    )
    assert outcome.status == "REJECTED"
    assert outcome.records == ()
    assert outcome.rejections[0].reason == "invalid open interest"


def test_oi_flag_and_row_width_must_agree() -> None:
    """A seventh field without oi_flag=1, or a missing one with it, is rejected."""
    wider = _fetch(client=FakeClient([_success([_row(oi=5)])]))
    narrower = _fetch(
        client=FakeClient([_success([_row()])]),
        config=fyers.FetchConfig(oi_flag=1),
    )
    for outcome in (wider, narrower):
        assert outcome.status == "REJECTED"
        assert outcome.rejections[0].reason == "row width mismatch"


@pytest.mark.parametrize("volume", [12.5, -1, None, "1000", True, 2**60])
def test_bad_volume_is_rejected_with_explicit_validity(volume: object) -> None:
    """Fractional, absent, negative and oversized volumes are never accepted."""
    outcome = _fetch(client=FakeClient([_success([_row(volume=volume)])]))
    assert outcome.status == "REJECTED"
    assert outcome.records == ()
    assert outcome.rejections[0].reason in ("invalid volume", "volume missing")
    assert outcome.rejections[0].detail in ("INVALID", "MISSING")


@pytest.mark.parametrize("epoch", ["1704131400", True, -1, 2**63, 1.5, None])
def test_bad_epoch_is_rejected(epoch: object) -> None:
    """Non-integral, boolean, out-of-range and textual epochs fail closed."""
    outcome = _fetch(client=FakeClient([_success([_row(epoch=epoch)])]))
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].reason == "invalid epoch"


def test_epoch_is_normalized_to_asia_kolkata_market_date() -> None:
    """A UTC date of 2024-01-01 maps to the 2024-01-02 Indian market date."""
    midnight_ist = int(datetime(2024, 1, 1, 18, 30, tzinfo=UTC).timestamp())
    assert midnight_ist == _epoch("2024-01-02")
    assert datetime.fromtimestamp(midnight_ist, UTC).date().isoformat() == (
        "2024-01-01"
    )
    outcome = _fetch(client=FakeClient([_success([_row(epoch=midnight_ist)])]))
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.records[0].market_date == "2024-01-02"


@pytest.mark.parametrize(
    "overrides",
    [
        {"opening": 0},
        {"low": -1},
        {"high": float("nan")},
        {"close": float("inf")},
        {"high": 90, "low": 95},
        {"opening": 120, "high": 110},
        {"close": 90, "low": 95},
    ],
)
def test_invalid_ohlc_is_rejected(overrides: dict[str, object]) -> None:
    """Non-positive, non-finite and internally inconsistent prices fail."""
    outcome = _fetch(client=FakeClient([_success([_row(**overrides)])]))
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].reason in (
        "invalid price",
        "invalid OHLC relationship",
    )


@pytest.mark.parametrize("row", [[1, 2, 3], "not-a-row", {"epoch": 1}])
def test_wrong_candle_shape_is_rejected(row: object) -> None:
    """Only exact six-field arrays are accepted with oi_flag=0."""
    outcome = _fetch(client=FakeClient([_success([row])]))
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].reason == "row width mismatch"


@pytest.mark.parametrize(
    ("status", "code"), [("error", 200), ("ok", 202), ("ok", "200")]
)
def test_unknown_status_or_code_is_rejected(status: str, code: object) -> None:
    """Provider status and code must both be exactly successful."""
    outcome = _fetch(
        client=FakeClient([_success([_row()], status=status, code=code)])
    )
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].reason in (
        "response status is not ok",
        "response code is not 200",
    )


def test_no_candles_is_rejected() -> None:
    """An empty provider array is never treated as an accepted empty series."""
    body = json.dumps({"s": "ok", "code": 200, "message": "", "candles": []})
    outcome = _fetch(
        client=FakeClient([fyers.HttpResponse(200, body.encode(), {})])
    )
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].reason == "no candles"


def test_duplicate_json_keys_are_rejected() -> None:
    """Duplicate keys anywhere in the response are malformed evidence."""
    body = b'{"s":"ok","s":"error","code":200,"candles":[]}'
    outcome = _fetch(client=FakeClient([fyers.HttpResponse(200, body, {})]))
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        fyers.FailureClass.MALFORMED_RESPONSE
    )


def test_duplicates_and_out_of_order_rows_are_rejected() -> None:
    """Chronological order and uniqueness are validated, not silently fixed."""
    duplicate = _fetch(client=FakeClient([_success([_row(), _row()])]))
    assert duplicate.status == "REJECTED"
    reasons = [item.reason for item in duplicate.rejections]
    assert "non-chronological candles" in reasons

    reversed_rows = [
        _row(epoch=_epoch("2024-01-03")),
        _row(epoch=_epoch("2024-01-02")),
    ]
    reversed_outcome = _fetch(
        client=FakeClient([_success(reversed_rows)]), end="2024-01-03"
    )
    assert reversed_outcome.status == "REJECTED"
    assert any(
        item.reason == "non-chronological candles"
        for item in reversed_outcome.rejections
    )


def test_batching_and_exact_request_bodies() -> None:
    """Inclusive windows never exceed the 366-day provider limit."""
    stamps = ["2024-01-01", "2024-01-03", "2024-01-05"]
    client = FakeClient([_success([_row(epoch=_epoch(day))]) for day in stamps])
    outcome = _fetch(
        client=client,
        config=fyers.FetchConfig(max_days_per_request=2),
        start="2024-01-01",
        end="2024-01-05",
    )
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert [batch.start for batch in outcome.batches] == stamps
    assert [batch.end for batch in outcome.batches] == [
        "2024-01-02",
        "2024-01-04",
        "2024-01-05",
    ]
    assert client.calls == [
        _expected_url("2024-01-01", "2024-01-02"),
        _expected_url("2024-01-03", "2024-01-04"),
        _expected_url("2024-01-05", "2024-01-05"),
    ]
    assert fyers.DEFAULT_MAX_DAYS == 366


def test_raw_persistence_and_replay_parity(tmp_path: Path) -> None:
    """Replay of verified raw bytes reproduces the fetch outcome exactly."""
    config = fyers.FetchConfig(
        raw_dir=tmp_path, expected_sessions=["2024-01-02"]
    )
    response = _success([_row()])
    fetched = _fetch(client=FakeClient([response]), config=config)
    replayed = fyers.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
    assert fetched == replayed
    # A plain list is not a verified calendar, even though it is recorded.
    assert fetched.status == "PARSED_NOT_RECONCILED"

    raw_path = tmp_path / fetched.batches[0].file_name
    assert raw_path.read_bytes() == response.body
    assert fyers.sha256_hex(raw_path.read_bytes()) == fetched.raw_digests[0]

    stem = f"{CANONICAL_ID}_{fyers.sha256_hex(CANONICAL_ID.encode())[:16]}"
    manifest_path = tmp_path / f"{stem}.manifest.json"
    manifest_text = manifest_path.read_text(encoding="utf-8")
    assert TOKEN not in manifest_text
    assert APP_ID not in manifest_text
    assert "Bearer" not in manifest_text
    assert "body_b64" not in manifest_text
    assert "Authorization" in manifest_text
    manifest = json.loads(manifest_text)
    assert manifest["calendar"]["verification_status"] == "ABSENT"
    assert manifest["calendar"]["expected_sessions"] == ["2024-01-02"]
    assert manifest["calendar"]["calendar_id"] is None
    assert "CALLER_SUPPLIED" not in manifest_text
    assert manifest["batches"][0]["request"]["query"] == _expected_query()
    assert manifest["batches"][0]["request"]["url"] == _expected_url()
    for path in tmp_path.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_replay_detects_raw_mutation(tmp_path: Path) -> None:
    """A changed raw payload cannot be replayed as the same response."""
    _fetch(
        client=FakeClient([_success([_row()])]),
        config=fyers.FetchConfig(raw_dir=tmp_path),
    )
    raw_path = (
        tmp_path
        / fyers.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
        .batches[0]
        .file_name
    )
    raw_path.write_bytes(b"tampered")
    with pytest.raises(fyers.ReplayError):
        fyers.replay_daily(tmp_path, canonical_id=CANONICAL_ID)


def test_replay_rejects_unsafe_manifest_filename(tmp_path: Path) -> None:
    """A manifest cannot point replay at a file outside the raw directory."""
    _fetch(
        client=FakeClient([_success([_row()])]),
        config=fyers.FetchConfig(raw_dir=tmp_path),
    )
    manifest_path = next(tmp_path.glob("*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["batches"][0]["file_name"] = "/etc/passwd"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(fyers.ReplayError):
        fyers.replay_daily(tmp_path, canonical_id=CANONICAL_ID)


def test_replay_detects_request_query_tampering(tmp_path: Path) -> None:
    """A manifest query that disagrees with the GET contract is rejected."""
    _fetch(
        client=FakeClient([_success([_row()])]),
        config=fyers.FetchConfig(raw_dir=tmp_path),
    )
    manifest_path = next(tmp_path.glob("*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["batches"][0]["request"]["query"] = "symbol=evil"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(fyers.ReplayError, match="request query mismatch"):
        fyers.replay_daily(tmp_path, canonical_id=CANONICAL_ID)


def test_replay_of_callable_calendar_is_not_verified(tmp_path: Path) -> None:
    """A callable is never a calendar: replay stays unreconciled."""
    config = fyers.FetchConfig(
        raw_dir=tmp_path, expected_sessions=lambda start, _end: [start]
    )
    _fetch(client=FakeClient([_success([_row()])]), config=config)
    plain = fyers.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
    assert plain.status == "PARSED_NOT_RECONCILED"
    supplied = fyers.replay_daily(
        tmp_path,
        canonical_id=CANONICAL_ID,
        expected_sessions=["2024-01-02"],
    )
    assert supplied.status == "PARSED_NOT_RECONCILED"


@pytest.mark.parametrize(
    "url",
    [
        "http://api-t1.fyers.in",
        "https://u:p@api-t1.fyers.in",
        "https://api-t1.fyers.in:8443",
        "https://api-t1.fyers.in?x=1",
        "https://api-t1.fyers.in#fragment",
        "https://api-t1.fyers.in/../evil",
        "https://api-t1.fyers.in/%2e%2e/evil",
        "https://api-t1.fyers.in/data/history",
        "https://api.fyers.in",
        "https://evil.example",
        "https://api-t1.fyers.in.evil.example",
        "https://sub.api-t1.fyers.in",
    ],
)
def test_unsafe_base_urls_are_rejected(url: str) -> None:
    """Non-HTTPS, credentials, traversal, paths and look-alikes fail closed."""
    with pytest.raises(fyers.ConfigError):
        VALIDATE_BASE_URL(url)


def test_wrong_host_is_rejected_before_any_request() -> None:
    """A proxy host must never receive the caller's token."""
    client = FakeClient([])
    with pytest.raises(fyers.ConfigError, match="allowlisted"):
        fyers.fetch_daily(
            CANONICAL_ID,
            "2024-01-02",
            "2024-01-02",
            app_id=APP_ID,
            token=TOKEN,
            http_client=client,
            resolve_instrument_id=lambda _: SYMBOL,
            config=fyers.FetchConfig(base_url="https://evil.example"),
            enable_network=True,
        )
    assert not client.seen()


@pytest.mark.parametrize(
    "config",
    [
        fyers.FetchConfig(endpoint_path="/data/other"),
        fyers.FetchConfig(resolution="minute"),
        fyers.FetchConfig(oi_flag=2),
        fyers.FetchConfig(exchange_timezone="UTC"),
        fyers.FetchConfig(max_bytes=0),
        fyers.FetchConfig(max_bytes=fyers.MAX_RESPONSE_BYTES + 1),
        fyers.FetchConfig(max_rate_limit_retries=4),
        fyers.FetchConfig(timeout_seconds=0),
        fyers.FetchConfig(timeout_seconds=31),
        fyers.FetchConfig(base_url="https://api.fyers.in"),
        fyers.FetchConfig(max_days_per_request=367),
    ],
)
def test_config_validation_is_fail_closed(config: fyers.FetchConfig) -> None:
    """Invalid configuration never reaches the injected transport."""
    client = FakeClient([])
    with pytest.raises(fyers.ConfigError):
        _fetch(client=client, config=config)
    assert not client.seen()


@pytest.mark.parametrize(
    ("start", "end"),
    [("2024-1-02", "2024-01-02"), ("2024-01-03", "2024-01-02")],
)
def test_bad_date_ranges_are_rejected(start: str, end: str) -> None:
    """Non-ISO dates and reversed ranges fail before transport setup."""
    with pytest.raises(fyers.ConfigError):
        _fetch(start=start, end=end)


def test_bad_token_and_symbol_are_rejected_before_request() -> None:
    """Neither an invalid token nor a malformed symbol is ever sent."""
    client = FakeClient([])
    with pytest.raises(fyers.ConfigError):
        fyers.fetch_daily(
            CANONICAL_ID,
            "2024-01-02",
            "2024-01-02",
            app_id=APP_ID,
            token="",
            http_client=client,
            resolve_instrument_id=lambda _: SYMBOL,
            enable_network=True,
        )
    with pytest.raises(fyers.InstrumentResolutionError):
        fyers.fetch_daily(
            CANONICAL_ID,
            "2024-01-02",
            "2024-01-02",
            app_id=APP_ID,
            token=TOKEN,
            http_client=client,
            resolve_instrument_id=lambda _: "not-a-symbol",
            enable_network=True,
        )
    assert not client.seen()


def test_too_many_batches_is_rejected() -> None:
    """The request count is bounded independently of the date range."""
    with pytest.raises(fyers.ConfigError, match="too many batches"):
        _fetch(
            config=fyers.FetchConfig(max_requests=1, max_days_per_request=1),
            start="2024-01-01",
            end="2024-01-03",
        )


def test_transport_and_payload_errors_are_classified() -> None:
    """Non-rate failures are classified without silently accepting rows."""
    server_error = _fetch(client=FakeClient([fyers.HttpResponse(500, b"", {})]))
    assert server_error.rejections[0].failure_class is (
        fyers.FailureClass.HTTP_ERROR
    )
    broken = FakeClient([fyers.HttpResponse(200, b'{"s":"ok"', {})])
    malformed = _fetch(client=broken)
    assert malformed.rejections[0].failure_class is (
        fyers.FailureClass.MALFORMED_RESPONSE
    )


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/data/history",
        "http://api-t1.fyers.in/data/history",
        "https://api-t1.fyers.in:8443/data/history",
        "https://u:p@api-t1.fyers.in/data/history",
        "https://api-t1.fyers.in/data/other",
        "https://api-t1.fyers.in/data/history/../evil",
        f"{_expected_url()}&oi_flag=1",
        "//evil.example/data/history",
    ],
)
def test_unsafe_redirect_targets_are_rejected(location: str) -> None:
    """Redirects may not leave HTTPS, the pinned host or the API path."""
    with pytest.raises(fyers.TransportError, match="disallowed redirect"):
        VALIDATE_REDIRECT(location, _request_url())


def test_cross_host_redirect_is_rejected_before_a_second_request() -> None:
    """A redirect to an unrelated host never receives the token."""
    evil = "https://evil.example/data/history?symbol=x"
    client = FakeClient([_redirect(evil)])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        fyers.FailureClass.TRANSPORT_ERROR
    )
    assert len(client.seen()) == 1
    assert TOKEN not in repr(outcome)


def test_same_host_redirect_is_followed_with_fresh_credentials() -> None:
    """An allowlisted same-host HTTPS redirect is followed with the token."""
    client = FakeClient([_redirect(_request_url()), _success([_row()])])
    outcome = _fetch(client=client)
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert len(client.seen()) == 2
    assert client.seen() == (_expected_url(), _expected_url())
    assert all(
        item["Authorization"] == f"{APP_ID}:{TOKEN}" for item in client.headers
    )
    assert all(item["Accept"] == "application/json" for item in client.headers)


def test_redirect_chain_is_bounded() -> None:
    """An endless redirect loop stops after the configured maximum."""
    client = FakeClient(
        [_redirect(_request_url()) for _ in range(fyers.MAX_REDIRECTS + 1)]
    )
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        fyers.FailureClass.TRANSPORT_ERROR
    )
    assert len(client.seen()) == fyers.MAX_REDIRECTS + 1
    looping = FakeClient(
        [_redirect(_request_url()) for _ in range(fyers.MAX_REDIRECTS + 1)]
    )
    with pytest.raises(fyers.TransportError, match="too many redirects"):
        REQUEST_ONCE(
            looping,
            _request_url(),
            fyers.FetchConfig(),
            SYMBOL,
            fyers.DateRange("2024-01-02", "2024-01-02"),
            APP_ID,
            TOKEN,
        )


def test_already_followed_result_is_rejected() -> None:
    """A result that silently followed a redirect cannot carry the token."""

    class AutoFollow:
        """Client result modelling an already-followed redirect chain."""

        status = 200
        body = b""
        headers: dict[str, str] = {}
        url = "https://evil.example/data/history"
        history = (object(),)

    client = FakeClient([AutoFollow()])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is (
        fyers.FailureClass.TRANSPORT_ERROR
    )
    assert len(client.seen()) == 1


def test_transport_policy_check_is_explicit_and_public() -> None:
    """Callers and raw evidence can see the transport policy check."""
    assert callable(fyers.enforce_transport_policy)
    assert fyers.check_transport_policy is fyers.enforce_transport_policy
    assert fyers.REDIRECT_POLICY_KEY == "redirect_policy_enforced"
    assert fyers.MANUAL_REDIRECT_CONTROL == "manual"
    assert fyers.TRANSPORT_POLICY_REASON in fyers.TRANSPORT_REASONS
    assert fyers.enforce_transport_policy(FakeClient([])) == "manual"


class FlagClient(FakeClient):
    """Manual client that advertises a client-level redirect flag."""

    def __init__(
        self, responses: list[object], attribute: str = "follow_redirects"
    ) -> None:
        super().__init__(responses)
        self.attribute = attribute
        setattr(self, attribute, True)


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
    """Client whose post() accepts explicit redirect and timeout keywords."""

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
    """Requests-like client whose post() forwards arbitrary keywords."""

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


class UnknownClient:
    """Client interface with no control for automatic redirects."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, url: str, headers: dict[str, str]) -> object:
        """Record a request that must never be made."""
        self.calls.append(url)
        return _success([_row()])

    def seen(self) -> tuple[str, ...]:
        """Return the attempted URLs."""
        return tuple(self.calls)


@pytest.mark.parametrize("attribute", ["follow_redirects", "allow_redirects"])
def test_configurable_auto_follow_flag_is_disabled(attribute: str) -> None:
    """A settable auto-follow flag is pinned off before any request."""
    client = FlagClient([_success([_row()])], attribute)
    assert fyers.enforce_transport_policy(client) == "manual"
    assert getattr(client, attribute) is False
    assert not client.calls
    assert _fetch(client=client).status == "PARSED_NOT_RECONCILED"
    assert getattr(client, attribute) is False
    assert len(client.seen()) == 1


def test_auto_following_client_is_rejected_before_any_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A client that cannot be pinned to manual handling gets no token."""
    client = ReadOnlyFlagClient([])
    with pytest.raises(fyers.TransportError) as caught:
        _fetch(client=client)
    assert caught.value.reason == fyers.TRANSPORT_POLICY_REASON
    assert not client.seen()
    assert TOKEN not in str(caught.value)
    assert TOKEN not in caplog.text
    with pytest.raises(fyers.TransportError, match="automatic redirects"):
        fyers.enforce_transport_policy(client)
    with pytest.raises(fyers.TransportError):
        REQUEST_ONCE(
            client,
            _request_url(),
            fyers.FetchConfig(),
            SYMBOL,
            fyers.DateRange("2024-01-02", "2024-01-02"),
            APP_ID,
            TOKEN,
        )


def test_client_without_redirect_control_is_rejected() -> None:
    """An uninterrogatable transport gets no token and makes no request."""
    client = UnknownClient()
    with pytest.raises(fyers.TransportError) as caught:
        _fetch(client=client)
    assert caught.value.reason == fyers.TRANSPORT_POLICY_REASON
    assert not client.seen()
    assert TOKEN not in str(caught.value)


def test_call_level_redirect_controls_are_forced_off() -> None:
    """Explicit and keyword-only client controls receive False every hop."""
    explicit = ExplicitRedirectClient(
        [_redirect(_request_url()), _success([_row()])]
    )
    assert fyers.enforce_transport_policy(explicit) == "follow_redirects"
    assert _fetch(client=explicit).status == "PARSED_NOT_RECONCILED"
    assert explicit.options == [
        {"follow_redirects": False, "timeout": fyers.DEFAULT_TIMEOUT_SECONDS},
        {"follow_redirects": False, "timeout": fyers.DEFAULT_TIMEOUT_SECONDS},
    ]

    keyword = KeywordRedirectClient([_success([_row()])])
    assert fyers.enforce_transport_policy(keyword) == "allow_redirects"
    assert _fetch(client=keyword).status == "PARSED_NOT_RECONCILED"
    assert keyword.options == [
        {
            "allow_redirects": False,
            "timeout": fyers.DEFAULT_TIMEOUT_SECONDS,
        }
    ]


def test_redirect_budget_is_reduced_to_zero_when_writable() -> None:
    """An equivalent redirect-budget control is pinned to zero hops."""
    writable = BudgetClient([_success([_row()])], writable=True)
    assert fyers.enforce_transport_policy(writable) == "manual"
    assert writable.max_redirects == 0
    assert _fetch(client=writable).status == "PARSED_NOT_RECONCILED"
    readonly = BudgetClient([_success([_row()])], writable=False)
    with pytest.raises(fyers.TransportError, match="automatic redirects"):
        fyers.enforce_transport_policy(readonly)


def test_oversize_response_is_rejected() -> None:
    """Oversize bodies and declared lengths fail before parsing."""
    config = fyers.FetchConfig(max_bytes=64)
    outcome = _fetch(
        client=FakeClient([fyers.HttpResponse(200, b"x" * 65, {})]),
        config=config,
    )
    assert outcome.status == "REJECTED"
    assert "exceeds 64 bytes" in outcome.rejections[0].detail
    assert TOKEN not in repr(outcome)

    declared = FakeClient(
        [fyers.HttpResponse(200, b"", {"Content-Length": "65"})]
    )
    assert (
        _fetch(client=declared, config=config).rejections[0].failure_class
        is fyers.FailureClass.TRANSPORT_ERROR
    )


def test_streaming_response_read_is_bounded() -> None:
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

    stream = EndlessStream()
    client = FakeClient([stream])
    config = fyers.FetchConfig(max_bytes=64)
    with pytest.raises(fyers.TransportError, match="exceeds 64 bytes"):
        REQUEST_ONCE(
            client,
            _request_url(),
            config,
            SYMBOL,
            fyers.DateRange("2024-01-02", "2024-01-02"),
            APP_ID,
            TOKEN,
        )
    assert stream.reads >= 1


def test_bounded_timeout_is_passed_to_supporting_clients() -> None:
    """Injected clients receive a positive timeout within the hard bound."""

    class TimeoutClient(FakeClient):
        """Client that records the timeout it was given."""

        def __init__(self) -> None:
            super().__init__([_success([_row()])])
            self.timeouts: list[float] = []

        def get(
            self,
            url: str,
            headers: dict[str, str],
            timeout: float = 0,
        ) -> object:
            """Return a valid response and record the timeout."""
            self.timeouts.append(timeout)
            return super().get(url, headers)

    client = TimeoutClient()
    assert _fetch(client=client).status == "PARSED_NOT_RECONCILED"
    assert client.timeouts == [fyers.DEFAULT_TIMEOUT_SECONDS]
    assert 0 < client.timeouts[0] <= fyers.MAX_TIMEOUT_SECONDS

    configured = TimeoutClient()
    assert (
        _fetch(
            client=configured,
            config=fyers.FetchConfig(timeout_seconds=2.5),
        ).status
        == "PARSED_NOT_RECONCILED"
    )
    assert configured.timeouts == [2.5]


def test_client_exceptions_are_sanitised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Token-bearing client exceptions never expose the token or headers."""

    class ExplodingClient(FakeClient):
        """Injected client that raises a token-bearing exception."""

        def __init__(self, error: Exception) -> None:
            super().__init__([])
            self.error = error

        def get(self, url: str, headers: dict[str, str]) -> object:
            """Record the attempt, then fail with the configured exception."""
            self.calls.append(url)
            raise self.error

    for error in (
        TimeoutError(f"timed out carrying {APP_ID}:{TOKEN}"),
        RuntimeError(f"Authorization header was {APP_ID}:{TOKEN}"),
    ):
        client = ExplodingClient(error)
        outcome = _fetch(client=client)
        assert outcome.status == "REJECTED"
        rejection = outcome.rejections[0]
        assert rejection.failure_class is fyers.FailureClass.TRANSPORT_ERROR
        expected = (
            "request timed out"
            if isinstance(error, TimeoutError)
            else "transport failure"
        )
        assert rejection.detail == expected
        assert TOKEN not in repr(outcome)
        assert APP_ID not in repr(outcome)
        assert TOKEN not in caplog.text
        assert APP_ID not in caplog.text
        with pytest.raises(fyers.TransportError) as caught:
            REQUEST_ONCE(
                client,
                _request_url(),
                fyers.FetchConfig(),
                SYMBOL,
                fyers.DateRange("2024-01-02", "2024-01-02"),
                APP_ID,
                TOKEN,
            )
        assert caught.value.__cause__ is None
        assert TOKEN not in str(caught.value)
        assert APP_ID not in str(caught.value)


def test_rate_limit_retries_are_bounded_and_classified() -> None:
    """Only rate limits are retried, and never beyond the hard bound."""
    limited = fyers.HttpResponse(
        429, b"", {"Retry-After": "1", "content-length": "0"}
    )
    config = fyers.FetchConfig(
        max_rate_limit_retries=fyers.MAX_RATE_LIMIT_RETRIES
    )
    recovered = FakeClient([limited] * 3 + [_success([_row()])])
    assert (
        _fetch(client=recovered, config=config).status
        == "PARSED_NOT_RECONCILED"
    )
    assert len(recovered.seen()) == 4

    exhausted = FakeClient([limited] * (fyers.MAX_RATE_LIMIT_RETRIES + 1))
    outcome = _fetch(client=exhausted, config=config)
    assert outcome.rejections[0].failure_class is fyers.FailureClass.RATE_LIMIT
    assert outcome.batches[0].retry_after == 1
    assert len(exhausted.seen()) == fyers.MAX_RATE_LIMIT_RETRIES + 1
    with pytest.raises(fyers.ConfigError):
        _fetch(
            config=fyers.FetchConfig(
                max_rate_limit_retries=fyers.MAX_RATE_LIMIT_RETRIES + 1
            )
        )


def test_provider_rate_limit_message_is_classified() -> None:
    """A provider error message can trigger the rate-limit classification."""
    body = json.dumps(
        {
            "s": "error",
            "code": 1003,
            "message": "Too many requests",
            "candles": [],
        }
    ).encode("utf-8")
    client = FakeClient([fyers.HttpResponse(200, body, {"Retry-After": "7"})])
    outcome = _fetch(client=client)
    assert outcome.status == "REJECTED"
    assert outcome.rejections[0].failure_class is fyers.FailureClass.RATE_LIMIT
    assert outcome.batches[0].retry_after == 7


def test_expected_sessions_gap_is_detected() -> None:
    """A plain list reports a gap but cannot claim PARTIAL completeness."""
    config = fyers.FetchConfig(expected_sessions=["2024-01-02", "2024-01-03"])
    outcome = _fetch(
        client=FakeClient([_success([_row()])]),
        config=config,
        end="2024-01-03",
    )
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.missing_dates == ("2024-01-03",)
    assert outcome.rejections == ()


def test_completeness_statuses_are_explicit_and_never_inferred() -> None:
    """Three explicit statuses follow only from parsed and calendar evidence."""
    one = _fetch(client=FakeClient([_success([_row()])]))
    assert one.status == "PARSED_NOT_RECONCILED"
    assert one.missing_dates == ()

    config = fyers.FetchConfig(expected_sessions=["2024-01-02"])
    unverified = _fetch(client=FakeClient([_success([_row()])]), config=config)
    assert unverified.status == "PARSED_NOT_RECONCILED"
    assert unverified.missing_dates == ()

    rejected = _fetch(client=FakeClient([_success([_row(volume=-1)])]))
    assert rejected.status == "REJECTED"
    assert rejected.rejections[0].reason == "invalid volume"

    # An invalid calendar is a rejection, never a fabricated completion.
    invalid = _fetch(
        client=FakeClient([_success([_row()])]),
        config=fyers.FetchConfig(expected_sessions=["not-a-date"]),
    )
    assert invalid.status == "REJECTED"


def test_replay_without_expected_sessions_is_not_reconciled(
    tmp_path: Path,
) -> None:
    """Replay of a calendar-free fetch never claims COMPLETE."""
    _fetch(
        client=FakeClient([_success([_row()])]),
        config=fyers.FetchConfig(raw_dir=tmp_path),
    )
    replayed = fyers.replay_daily(tmp_path, canonical_id=CANONICAL_ID)
    assert replayed.status == "PARSED_NOT_RECONCILED"
    assert replayed.records[0].market_date == "2024-01-02"


def test_fetch_outcome_rejects_unknown_status() -> None:
    """Only the four documented outcome statuses are constructible."""
    assert tuple(item.value for item in fyers.OutcomeStatus) == (
        "PARSED_NOT_RECONCILED",
        "PARTIAL",
        "COMPLETE",
        "REJECTED",
    )
    fetched = _fetch(client=FakeClient([_success([_row()])]))
    with pytest.raises(ValueError, match="invalid outcome status"):
        replace(fetched, status="OK")


def test_fabricated_single_date_list_is_not_complete() -> None:
    """A caller list that declares one date cannot produce COMPLETE."""
    config = fyers.FetchConfig(expected_sessions=["2024-01-02"])
    outcome = _fetch(client=FakeClient([_success([_row()])]), config=config)
    assert outcome.status == "PARSED_NOT_RECONCILED"
    assert outcome.records[0].market_date == "2024-01-02"
    assert outcome.rejections == ()


def test_out_of_range_candles_are_rejected_with_zero_records() -> None:
    """Candles outside the request window, including a Saturday, are rejected."""
    rows = [
        _row(epoch=_epoch("2024-01-03")),
        _row(epoch=_epoch("2024-01-06")),  # 2024-01-06 is a Saturday.
    ]
    outcome = _fetch(client=FakeClient([_success(rows)]))
    assert outcome.status == "REJECTED"
    assert outcome.records == ()
    reasons = [item.reason for item in outcome.rejections]
    assert reasons == ["out-of-range candle", "out-of-range candle"]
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
    assert calendar.verification_token == fyers.VERIFIER_TOKEN
    config = fyers.FetchConfig(expected_sessions=calendar)
    both = [
        _row(epoch=_epoch("2024-01-02")),
        _row(epoch=_epoch("2024-01-03")),
    ]
    complete = _fetch(
        client=FakeClient([_success(both)]),
        config=config,
        end="2024-01-03",
    )
    assert complete.status == "COMPLETE"
    assert complete.rejections == ()
    assert len(complete.records) == 2

    partial = _fetch(
        client=FakeClient([_success([_row()])]),
        config=config,
        end="2024-01-03",
    )
    assert partial.status == "PARTIAL"
    assert partial.missing_dates == ("2024-01-03",)

    narrow = _verified_calendar(tmp_path / "narrow", ("2024-01-02",))
    rejected = _fetch(
        client=FakeClient([_success(both)]),
        config=fyers.FetchConfig(expected_sessions=narrow),
        end="2024-01-03",
    )
    assert rejected.status == "REJECTED"
    assert [item.reason for item in rejected.rejections] == [
        "unexpected session"
    ]
    assert rejected.rejections[0].detail == "2024-01-03"
    assert [row.market_date for row in rejected.records] == ["2024-01-02"]

    uncovered = _fetch(
        client=FakeClient([_success([_row()])]),
        config=fyers.FetchConfig(expected_sessions=calendar),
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
    config = fyers.FetchConfig(raw_dir=raw_dir, expected_sessions=calendar)
    both = [
        _row(epoch=_epoch("2024-01-02")),
        _row(epoch=_epoch("2024-01-03")),
    ]
    fetched = _fetch(
        client=FakeClient([_success(both)]),
        config=config,
        end="2024-01-03",
    )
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

    unanchored = fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)
    assert unanchored.status == "PARSED_NOT_RECONCILED"
    replayed = fyers.replay_daily(
        raw_dir, canonical_id=CANONICAL_ID, expected_sessions=calendar
    )
    assert replayed == fetched
    assert replayed.status == "COMPLETE"

    other = _verified_calendar(tmp_path / "other", ("2024-01-02",))
    with pytest.raises(fyers.ReplayError, match="calendar mismatch"):
        fyers.replay_daily(
            raw_dir, canonical_id=CANONICAL_ID, expected_sessions=other
        )
    with pytest.raises(fyers.ReplayError, match="calendar mismatch"):
        fyers.replay_daily(
            raw_dir,
            canonical_id=CANONICAL_ID,
            expected_sessions=["2024-01-02"],
        )

    partial_dir = tmp_path / "raw-partial"
    partial_config = fyers.FetchConfig(
        raw_dir=partial_dir, expected_sessions=calendar
    )
    partial = _fetch(
        client=FakeClient([_success([_row()])]),
        config=partial_config,
        end="2024-01-03",
    )
    assert partial.status == "PARTIAL"
    replayed_partial = fyers.replay_daily(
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

    config = fyers.FetchConfig(expected_sessions=forged)
    try:
        outcome = _fetch(client=FakeClient([_success([_row()])]), config=config)
    except fyers.ConfigError:
        pass  # Fail-closed configuration rejection is also an acceptable gate.
    else:
        assert outcome.status != "COMPLETE"


def test_authorization_uses_headers_not_url_for_requests_and_httpx() -> None:
    secret = "app-id:secret-that-must-not-leak"
    url = (
        "https://api-t1.fyers.in/data/history?symbol=NSE%3ASBIN-EQ&resolution=D"
    )
    calls = {}

    def requests_shaped_get(url, params=None, headers=None, timeout=0):
        calls["params"] = params
        calls["headers"] = headers
        return fyers.HttpResponse(200, b"{}", {})

    fyers._call_get(requests_shaped_get, url, {"Authorization": secret}, 1.0)
    assert calls["params"] is None
    assert calls["headers"] == {"Authorization": secret}

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fyers._call_get(client.get, url, {"Authorization": secret}, 1.0)
    assert len(seen) == 1
    assert seen[0].headers["Authorization"] == secret
    assert seen[0].url.params["symbol"] == "NSE:SBIN-EQ"
    assert seen[0].url.params["resolution"] == "D"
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
    config = fyers.FetchConfig(raw_dir=raw_dir, expected_sessions=calendar)
    rows = [_row(), _row(epoch=_epoch("2024-01-03"))]
    fetched = _fetch(
        client=FakeClient([_success(rows)]), config=config, end="2024-01-03"
    )
    assert fetched.status == "COMPLETE"
    manifest_path, manifest = _raw_manifest(raw_dir)
    assert manifest["version"] == fyers.MANIFEST_VERSION == 2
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
    with pytest.raises(fyers.ReplayError, match="calendar"):
        fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


def test_replay_reverifies_original_calendar_artifact(tmp_path: Path) -> None:
    """Changing the original artifact after fetch fails verification closed."""
    calendar, raw_dir, _path, manifest = _verified_raw_fixture(tmp_path)
    block = manifest["calendar"]
    artifact = Path(block["source_artifact_root"]) / "sessions.json"
    artifact.write_bytes(b'["2024-01-02"]')
    for supplied in (None, calendar):
        with pytest.raises(
            fyers.ReplayError, match="calendar verification failed"
        ):
            fyers.replay_daily(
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
    with pytest.raises(fyers.ReplayError, match="calendar verification failed"):
        fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


def test_replay_calendar_origin_substitution_cannot_self_authorize(
    tmp_path: Path,
) -> None:
    """A valid replacement origin still needs independent caller authority."""
    original, raw_dir, path, manifest = _verified_raw_fixture(tmp_path)
    replacement = _verified_calendar(
        tmp_path / "replacement", ("2024-01-02",)
    )
    manifest["calendar"] = fyers._calendar_block(
        replacement, ("2024-01-02",)
    )
    _write_raw_manifest(path, manifest)

    replayed = fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)
    assert replayed.status == "PARSED_NOT_RECONCILED"
    with pytest.raises(fyers.ReplayError, match="calendar mismatch"):
        fyers.replay_daily(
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
    _fetch(config=fyers.FetchConfig(raw_dir=raw_dir))
    path, manifest = _raw_manifest(raw_dir)
    targets = {
        "manifest": manifest,
        "calendar": manifest["calendar"],
        "batch": manifest["batches"][0],
        "request": manifest["batches"][0]["request"],
    }
    targets[location]["unexpected"] = True
    _write_raw_manifest(path, manifest)
    with pytest.raises(fyers.ReplayError, match="members mismatch"):
        fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


@pytest.mark.parametrize(
    ("location", "field"),
    [
        ("manifest", "provider_instrument_id"),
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
    _fetch(config=fyers.FetchConfig(raw_dir=raw_dir))
    path, manifest = _raw_manifest(raw_dir)
    targets = {
        "manifest": manifest,
        "calendar": manifest["calendar"],
        "batch": manifest["batches"][0],
        "request": manifest["batches"][0]["request"],
    }
    targets[location].pop(field)
    _write_raw_manifest(path, manifest)
    with pytest.raises(fyers.ReplayError):
        fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


@pytest.mark.parametrize(
    ("location", "field", "value"),
    [
        ("manifest", "provider_instrument_id", "NSE:OTHER-EQ"),
        ("request", "url", "https://api-t1.fyers.in/data/history?symbol=evil"),
        ("manifest", fyers.REDIRECT_POLICY_KEY, False),
    ],
)
def test_replay_binds_provider_key_url_and_redirect_policy(
    tmp_path: Path, location: str, field: str, value: object
) -> None:
    """Provider identity and every recorded request must agree exactly."""
    raw_dir = tmp_path / "raw"
    _fetch(config=fyers.FetchConfig(raw_dir=raw_dir))
    path, manifest = _raw_manifest(raw_dir)
    target = (
        manifest
        if location == "manifest"
        else manifest["batches"][0]["request"]
    )
    target[field] = value
    _write_raw_manifest(path, manifest)
    with pytest.raises(fyers.ReplayError):
        fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


@pytest.mark.parametrize("mutation", ["window", "order", "count"])
def test_replay_requires_canonical_batch_schedule(
    tmp_path: Path, mutation: str
) -> None:
    """Batch windows, ordering and count are recomputed, not trusted."""
    raw_dir = tmp_path / "raw"
    days = ["2024-01-01", "2024-01-03", "2024-01-05"]
    client = FakeClient([_success([_row(epoch=_epoch(day))]) for day in days])
    fetched = _fetch(
        client=client,
        config=fyers.FetchConfig(raw_dir=raw_dir, max_days_per_request=2),
        start="2024-01-01",
        end="2024-01-05",
    )
    assert fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID) == fetched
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
    with pytest.raises(fyers.ReplayError, match="batch schedule mismatch"):
        fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)


def test_legacy_fyers_manifest_requires_independent_calendar_authority(
    tmp_path: Path,
) -> None:
    """V1 cannot self-verify, but an exact independent calendar is accepted."""
    calendar, raw_dir, path, manifest = _verified_raw_fixture(tmp_path)
    manifest["version"] = fyers.LEGACY_MANIFEST_VERSION
    for name in (
        "source_manifest_path",
        "source_artifact_root",
        "source_trust_root",
    ):
        manifest["calendar"].pop(name)
    _write_raw_manifest(path, manifest)
    plain = fyers.replay_daily(raw_dir, canonical_id=CANONICAL_ID)
    assert plain.status == "PARSED_NOT_RECONCILED"
    bound = fyers.replay_daily(
        raw_dir, canonical_id=CANONICAL_ID, expected_sessions=calendar
    )
    assert bound.status == "COMPLETE"

    # Downgrading the manifest version cannot bypass artifact verification.
    origin = vc.calendar_origin(calendar)
    assert origin is not None
    (origin[1] / "sessions.json").write_bytes(b'["2024-01-02"]')
    with pytest.raises(fyers.ReplayError, match="calendar verification failed"):
        fyers.replay_daily(
            raw_dir, canonical_id=CANONICAL_ID, expected_sessions=calendar
        )
