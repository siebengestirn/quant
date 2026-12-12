"""Offline tests for the opt-in Upstox live REST qualification runner.

No test opens a network socket and no credential is embedded in a fixture.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "quant_upstox_live_qualification",
    ROOT / "scripts" / "upstox_live_qualification.py",
)
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200, headers: dict | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = json.dumps(payload, separators=(",", ":")).encode()


class FakeClient:
    follow_redirects = False

    def __init__(self, responses: list[FakeResponse]):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, dict(kwargs)))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


def _ok(data: object) -> dict:
    return {"status": "success", "data": data}


def _candles(n: int = 30, descending: bool = False) -> list[list[object]]:
    base = datetime(2026, 1, 1, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    rows = []
    for index in range(n):
        close = 100.0 + index
        rows.append([(base + timedelta(days=index)).isoformat(), close - 1, close + 2, close - 2, close, 1000 + index, 0])
    return list(reversed(rows)) if descending else rows


def _client(tmp_path: Path, responses: list[FakeResponse]) -> tuple[object, FakeClient]:
    fake = FakeClient(responses)
    qualifier = module.UpstoxReadonlyQualifier(
        "test-token-never-persist-this",
        tmp_path / "qualification",
        http_client=fake,
        requests_per_second=1.0,
        sleep=lambda _: None,
        monotonic=lambda: 1.0,
    )
    return qualifier, fake


def test_import_and_construction_do_not_make_network_calls(tmp_path: Path) -> None:
    fake = FakeClient([])
    q = module.UpstoxReadonlyQualifier("token", tmp_path, http_client=fake, sleep=lambda _: None, monotonic=lambda: 1.0)
    assert fake.calls == []
    q.close()


def test_quote_uses_v3_and_never_persists_token(tmp_path: Path) -> None:
    key1 = "NSE_EQ|INE002A01018"
    key2 = "NSE_INDEX|Nifty 50"
    payload = _ok({
        "NSE_EQ:INE002A01018": {"instrument_token": key1, "last_price": 123.4, "volume": 10, "cp": 120.0},
        "NSE_INDEX:Nifty 50": {"instrument_token": key2, "last_price": 25000.0},
    })
    q, fake = _client(tmp_path, [FakeResponse(payload)])
    q.quote("ltp", [key1, key2])
    q.close()
    url, kwargs = fake.calls[0]
    assert url == "https://api.upstox.com/v3/market-quote/ltp"
    assert kwargs["params"]["instrument_key"] == f"{key1},{key2}"
    assert kwargs["follow_redirects"] is False
    assert "Bearer test-token-never-persist-this" == kwargs["headers"]["Authorization"]
    serialized = (tmp_path / "qualification" / "requests.jsonl").read_text()
    assert "test-token-never-persist-this" not in serialized
    assert "Authorization" not in serialized
    raw_files = list((tmp_path / "qualification" / "raw").glob("*.json"))
    assert len(raw_files) == 1
    assert hashlib.sha256(raw_files[0].read_bytes()).hexdigest() in raw_files[0].name


def test_historical_path_encoding_and_feature_summary_sort_chronologically(tmp_path: Path) -> None:
    candles = _candles(descending=True)
    q, fake = _client(tmp_path, [FakeResponse(_ok({"candles": candles}))])
    q.historical("NSE_INDEX|Nifty 50", "days", 1, "2026-01-01", "2026-01-30")
    q.close()
    url, _ = fake.calls[0]
    assert "/NSE_INDEX%7CNifty%2050/days/1/2026-01-30/2026-01-01" in url
    features = q.features[0]
    assert features["observations"] == 30
    assert features["first_timestamp"].startswith("2026-01-01")
    assert features["last_timestamp"].startswith("2026-01-30")
    assert features["sma_20"] is not None
    assert features["rsi_14"] == 100.0
    assert features["macd"] is not None


def test_malformed_candle_is_saved_but_marked_quality_failed(tmp_path: Path) -> None:
    bad = [["2026-01-01T09:15:00+05:30", 110, 100, 90, 105, 100, -1]]
    q, _ = _client(tmp_path, [FakeResponse(_ok({"candles": bad}))])
    with pytest.raises(module.QualificationError, match="QUALITY_FAILED"):
        q.historical("NSE_EQ|INE002A01018", "days", 1, "2026-01-01", "2026-01-01")
    assert q.results[0].outcome == "QUALITY_FAILED"
    assert q.results[0].saved_file is not None
    assert q.results[0].error_code == "DATA_QUALITY"


def test_option_chain_rejects_duplicate_strikes(tmp_path: Path) -> None:
    rows = [
        {"strike_price": 100, "call_options": None, "put_options": None},
        {"strike_price": 100, "call_options": None, "put_options": None},
    ]
    q, _ = _client(tmp_path, [FakeResponse(_ok(rows))])
    with pytest.raises(module.QualificationError, match="QUALITY_FAILED"):
        q.option_chain("NSE_INDEX|Nifty 50", "current_week")
    assert q.results[0].outcome == "QUALITY_FAILED"


def test_option_chain_contracts_extract_and_validate_keys(tmp_path: Path) -> None:
    rows = [{
        "strike_price": 100,
        "call_options": {"instrument_key": "NSE_FO|123", "market_data": {"bid_price": 1.0, "ask_price": 1.2}},
        "put_options": {"instrument_key": "NSE_FO|124", "market_data": {"bid_price": 0.9, "ask_price": 1.1}},
    }]
    q, _ = _client(tmp_path, [FakeResponse(_ok(rows))])
    chain = q.option_chain("NSE_INDEX|Nifty 50", "current_week")
    assert q.option_keys_from_chain(chain) == ["NSE_FO|123", "NSE_FO|124"]


def test_unexpected_redirect_is_rejected_and_not_captured(tmp_path: Path) -> None:
    q, _ = _client(tmp_path, [FakeResponse({"status": "success", "data": {}}, status_code=302, headers={"location": "https://evil.example/"})])
    with pytest.raises(module.QualificationError, match="UNEXPECTED_REDIRECT"):
        q.quote("ltp", ["NSE_EQ|INE002A01018"])
    assert q.results[0].outcome == "UNEXPECTED_REDIRECT"
    assert not list((tmp_path / "qualification" / "raw").glob("*.json"))


def test_http_error_records_only_safe_code_not_provider_message(tmp_path: Path) -> None:
    payload = {"status": "error", "errors": {"errorCode": "UDAPI100011", "message": "secret-ish provider text"}}
    q, _ = _client(tmp_path, [FakeResponse(payload, status_code=400)])
    with pytest.raises(module.QualificationError, match="HTTP_ERROR"):
        q.market_timings("2026-01-01")
    serialized = (tmp_path / "qualification" / "requests.jsonl").read_text()
    assert "UDAPI100011" in serialized
    assert "secret-ish provider text" not in serialized


def test_strict_json_duplicate_keys_fail_closed(tmp_path: Path) -> None:
    class RawResponse:
        status_code = 200
        headers = {}
        content = b'{"status":"success","status":"success","data":{}}'
    q, fake = _client(tmp_path, [])
    fake.responses.append(RawResponse())  # type: ignore[arg-type]
    with pytest.raises(module.QualificationError, match="strict JSON"):
        q.market_status("NSE")


def test_rate_ceiling_and_batch_caps_are_enforced(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requests_per_second"):
        module.UpstoxReadonlyQualifier("token", tmp_path, http_client=FakeClient([]), requests_per_second=1.01)
    q, _ = _client(tmp_path, [])
    with pytest.raises(ValueError, match="1..500"):
        q.quote("ltp", [f"NSE_EQ|{index}" for index in range(501)])
    with pytest.raises(ValueError, match="1..50"):
        q.option_greeks([f"NSE_FO|{index}" for index in range(51)])


def test_cli_requires_explicit_live_opt_in() -> None:
    with pytest.raises(SystemExit) as error:
        module.main(["--keychain-service", "service", "--keys-file", "keys.txt"])
    assert error.value.code == 2


def test_direct_run_requires_live_opt_in_before_any_file_or_credential_access() -> None:
    args = module.argparse.Namespace(live=False)
    with pytest.raises(module.QualificationError, match="requires explicit --live"):
        module.run_qualification(args)


def test_historical_windows_split_at_provider_retrieval_limits(tmp_path: Path) -> None:
    chunks = module.split_historical_range("minutes", 1, "2026-01-01", "2026-03-10")
    assert chunks[0] == ("2026-01-01", "2026-01-31")
    assert chunks[1] == ("2026-02-01", "2026-03-03")
    assert chunks[2] == ("2026-03-04", "2026-03-10")
    q, _ = _client(tmp_path, [])
    with pytest.raises(ValueError, match="exceeds harness cap"):
        q.historical("NSE_EQ|INE002A01018", "minutes", 1, "2026-01-01", "2026-03-10")


def test_historical_call_refuses_oversized_minute_window(tmp_path: Path) -> None:
    q, _ = _client(tmp_path, [])
    with pytest.raises(ValueError, match="split the range"):
        q.historical("NSE_EQ|INE002A01018", "minutes", 1, "2026-01-01", "2026-03-01")


def test_greeks_reject_non_finite_or_out_of_range_delta(tmp_path: Path) -> None:
    payload = _ok({"NSE_FO:123": {"instrument_token": "NSE_FO|123", "last_price": 10, "delta": 1.5, "iv": 0.2}})
    q, _ = _client(tmp_path, [FakeResponse(payload)])
    with pytest.raises(module.QualificationError, match="QUALITY_FAILED"):
        q.option_greeks(["NSE_FO|123"])
    assert q.results[0].error_code == "DATA_QUALITY"


def test_request_manifest_records_instrument_parameters_but_no_auth(tmp_path: Path) -> None:
    key = "NSE_EQ|INE002A01018"
    q, _ = _client(tmp_path, [FakeResponse(_ok({"NSE_EQ:INE002A01018": {"instrument_token": key, "last_price": 123}}))])
    q.quote("ltp", [key])
    text = (tmp_path / "qualification" / "requests.jsonl").read_text()
    assert key in text
    assert "Authorization" not in text
    assert "test-token-never-persist-this" not in text


def test_key_validation_blocks_noninstrument_identifiers() -> None:
    with pytest.raises(ValueError, match="invalid instrument_key"):
        module.validate_instrument_key("https://example.invalid/path")


def test_report_marks_execution_route_off_and_creds_not_persisted(tmp_path: Path) -> None:
    q, _ = _client(tmp_path, [])
    path = q.write_report()
    report = json.loads(path.read_text())
    assert report["execution_route_enabled"] is False
    assert report["credential_material_persisted"] is False
    assert report["mode"] == "read_only_rest_qualification"


def test_rate_limit_response_arms_bounded_cooldown(tmp_path: Path) -> None:
    class Clock:
        now = 0.0
        def monotonic(self) -> float:
            return self.now
        def sleep(self, seconds: float) -> None:
            self.now += seconds

    key = "NSE_EQ|INE002A01018"
    okay = _ok({"NSE_EQ:INE002A01018": {"instrument_token": key, "last_price": 100}})
    fake = FakeClient([
        FakeResponse({"status": "error", "errors": {"errorCode": "TOO_MANY_REQUESTS"}}, 429, {"retry-after": "7"}),
        FakeResponse(okay),
    ])
    clock = Clock()
    q = module.UpstoxReadonlyQualifier(
        "sample-secret-credential-0123456789", tmp_path / "cooldown", http_client=fake, requests_per_second=1,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    with pytest.raises(module.QualificationError, match="HTTP_ERROR"):
        q.quote("ltp", [key])
    q.quote("ltp", [key])
    assert clock.now >= 7.0
    assert q.results[0].outcome == "HTTP_ERROR"
    assert q.results[1].outcome == "SUCCESS"


def test_rest_quote_endpoints_are_cross_compared_without_fake_atomicity(tmp_path: Path) -> None:
    key = "NSE_EQ|INE002A01018"
    payload = _ok({"NSE_EQ:INE002A01018": {"instrument_token": key, "last_price": 123.0}})
    q, _ = _client(
        tmp_path,
        [FakeResponse(payload) for _ in range(5)],
    )
    q.quote("ltp", [key])
    q.quote("ohlc", [key], "1d")
    q.quote("ohlc", [key], "I1")
    q.quote("ohlc", [key], "I30")
    q.quote("quotes", [key])
    result = q.quote_reconciliation()
    assert result["instruments_seen"] == 1
    assert result["instruments_with_multiple_sources"] == 1
    assert result["exact_matches"] == 1
    assert set(result["comparisons"][0]["sources"]) == {
        "ltp", "ohlc_1d", "ohlc_I1", "ohlc_I30", "quotes"
    }


def test_option_chain_and_greek_last_prices_are_compared(tmp_path: Path) -> None:
    chain = _ok([{
        "strike_price": 100,
        "call_options": {
            "instrument_key": "NSE_FO|123",
            "market_data": {"ltp": 11.0, "bid_price": 10.5, "ask_price": 11.5},
        },
        "put_options": None,
    }])
    greeks = _ok({"NSE_FO:123": {"instrument_token": "NSE_FO|123", "last_price": 11.2, "delta": 0.5, "iv": 0.2}})
    q, _ = _client(tmp_path, [FakeResponse(chain), FakeResponse(greeks)])
    response = q.option_chain("NSE_INDEX|Nifty 50", "current_week")
    q.option_greeks(q.option_keys_from_chain(response))
    compared = q.option_price_reconciliation()
    assert compared["instruments_compared"] == 1
    assert compared["comparisons"][0]["absolute_difference"] == pytest.approx(0.2)


def test_feature_summary_includes_drawdown_and_volume_features() -> None:
    summary = module.UpstoxReadonlyQualifier.feature_summary(_candles(55))
    assert summary.observations == 55
    assert summary.max_drawdown == 0.0
    assert summary.average_return is not None
    assert summary.positive_return_fraction == 1.0
    assert summary.average_volume_20 is not None
    assert summary.relative_volume_20 is not None
    assert summary.atr_percent is not None


def test_real_httpx_client_streams_and_caps_response_before_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    key = "NSE_EQ|INE002A01018"
    payload = _ok({
        "NSE_EQ:INE002A01018": {
            "instrument_token": key,
            "last_price": 123.4,
        }
    })

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.upstox.com"
        assert request.headers["authorization"] == "Bearer streaming-test-token"
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(module, "MAX_BODY_BYTES", 32)
    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
        trust_env=False,
    )
    q = module.UpstoxReadonlyQualifier(
        "streaming-test-token",
        tmp_path / "streaming-cap",
        http_client=client,
        requests_per_second=1.0,
        sleep=lambda _: None,
        monotonic=lambda: 1.0,
    )
    with pytest.raises(module.QualificationError, match="size limit"):
        q.quote("ltp", [key])
    assert q.results[0].outcome == "RESPONSE_TOO_LARGE"
    assert q.results[0].response_bytes > 32
    assert not list((tmp_path / "streaming-cap" / "raw").glob("*.json"))
    q.close()


def test_real_httpx_client_streams_successful_payload(tmp_path: Path) -> None:
    import httpx

    key = "NSE_EQ|INE002A01018"
    payload = _ok({
        "NSE_EQ:INE002A01018": {
            "instrument_token": key,
            "last_price": 123.4,
        }
    })

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
        trust_env=False,
    )
    q = module.UpstoxReadonlyQualifier(
        "streaming-test-token",
        tmp_path / "streaming-success",
        http_client=client,
        requests_per_second=1.0,
        sleep=lambda _: None,
        monotonic=lambda: 1.0,
    )
    q.quote("ltp", [key])
    assert q.results[0].outcome == "SUCCESS"
    assert q.results[0].saved_file is not None
    q.close()


def test_candle_validation_normalizes_equal_instants_across_timezones() -> None:
    rows = [
        ["2026-01-01T00:00:00+00:00", 100, 101, 99, 100, 1000, 0],
        ["2026-01-01T05:30:00+05:30", 100, 102, 98, 101, 1200, 0],
    ]
    with pytest.raises(module.QualificationError, match="duplicate=1"):
        module.UpstoxReadonlyQualifier._check_candles(_ok({"candles": rows}))


def test_candle_validation_rejects_zero_price_and_invalid_open_interest() -> None:
    zero_price = [["2026-01-01T09:15:00+05:30", 0, 100, 0, 100, 1000, 0]]
    with pytest.raises(module.QualificationError, match="ohlc=1"):
        module.UpstoxReadonlyQualifier._check_candles(_ok({"candles": zero_price}))
    invalid_oi = [["2026-01-01T09:15:00+05:30", 100, 102, 99, 101, 1000, -2]]
    with pytest.raises(module.QualificationError, match="ohlc=1"):
        module.UpstoxReadonlyQualifier._check_candles(_ok({"candles": invalid_oi}))
    unavailable_oi = [["2026-01-01T09:15:00+05:30", 100, 102, 99, 101, 1000, -1]]
    count, _ = module.UpstoxReadonlyQualifier._check_candles(
        _ok({"candles": unavailable_oi})
    )
    assert count == 1


def test_keychain_lookup_uses_service_and_optional_account_without_printing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    class Result:
        stdout = "keychain-token-value\n"

    def fake_run(command: list[str], **kwargs: object) -> Result:
        calls.append((command, kwargs))
        return Result()

    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    token = module.load_keychain_token("nirnay-upstox", "analytics")
    assert token == "keychain-token-value"
    assert calls[0][0] == [
        "security",
        "find-generic-password",
        "-a",
        "analytics",
        "-s",
        "nirnay-upstox",
        "-w",
    ]
    assert calls[0][1]["capture_output"] is True
    assert calls[0][1]["text"] is True
    assert calls[0][1]["timeout"] == 10


def test_qualification_watchlist_matches_every_key_in_pinned_bod_snapshot() -> None:
    import gzip

    master_path = (
        ROOT
        / "reference-data"
        / "instrument-master"
        / "upstox"
        / "2026-11-26"
        / "NSE.decoded.json.gz"
    )
    master_rows = json.loads(gzip.decompress(master_path.read_bytes()))
    master_keys = {
        row["instrument_key"]
        for row in master_rows
        if isinstance(row, dict) and isinstance(row.get("instrument_key"), str)
    }
    watchlist = module._read_keys(
        ROOT / "configs" / "providers" / "upstox-qualification-watchlist.txt"
    )
    assert len(watchlist) == 58
    assert all(key in master_keys for key in watchlist)


def test_flat_market_feature_vector_matches_independent_known_values() -> None:
    rows = []
    base = datetime(2026, 1, 1, 9, 15, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    for index in range(60):
        stamp = (base + timedelta(days=index)).isoformat()
        rows.append([stamp, 100, 101, 99, 100, 1000, 0])
    result = module.UpstoxReadonlyQualifier.feature_summary(rows)
    assert result.observations == 60
    assert result.total_return == 0.0
    assert result.volatility_std == 0.0
    assert result.sma_20 == 100.0
    assert result.sma_50 == 100.0
    assert result.ema_12 == 100.0
    assert result.ema_26 == 100.0
    assert result.rsi_14 == 50.0
    assert result.atr_14 == 2.0
    assert result.macd == 0.0
    assert result.macd_signal == 0.0
    assert result.macd_histogram == 0.0
    assert result.vwap == 100.0
    assert result.volume_sum == 60000
    assert result.average_volume_20 == 1000.0
    assert result.relative_volume_20 == 1.0
    assert result.max_drawdown == 0.0
    assert result.average_range_percent == 2.0


def test_instrument_master_verification_records_digest_and_rejects_missing_keys(
    tmp_path: Path,
) -> None:
    import gzip

    key = "NSE_EQ|INE002A01018"
    rows = [
        {
            "segment": "NSE_EQ",
            "instrument_key": key,
            "instrument_type": "EQ",
        },
        {
            "segment": "NSE_INDEX",
            "instrument_key": "NSE_INDEX|Nifty 50",
            "instrument_type": "INDEX",
        },
    ]
    body = json.dumps(rows, separators=(",", ":")).encode()
    compressed = gzip.compress(body, mtime=0)
    path = tmp_path / "complete.json.gz"
    path.write_bytes(compressed)
    info = module.verify_instrument_master(path, [key])
    assert info["sha256"] == hashlib.sha256(compressed).hexdigest()
    assert info["watchlist_keys_verified"] == 1
    assert info["instrument_records"] == 2
    with pytest.raises(module.QualificationError, match="absent"):
        module.verify_instrument_master(path, ["NSE_EQ|INE0000000000"])


def test_instrument_master_verification_accepts_uncompressed_json(tmp_path: Path) -> None:
    key = "NSE_INDEX|Nifty 50"
    path = tmp_path / "complete.json"
    path.write_text(
        json.dumps([{"instrument_key": key, "segment": "NSE_INDEX"}]),
        encoding="utf-8",
    )
    info = module.verify_instrument_master(path, [key])
    assert info["format"] == "json"
    assert info["watchlist_keys_verified"] == 1


def test_cli_accepts_multiple_option_expiries_and_fresh_master_path() -> None:
    args = module.build_parser().parse_args([
        "--live",
        "--keychain-service",
        "upstox-analytics",
        "--keys-file",
        "watchlist.txt",
        "--instrument-master",
        "complete.json.gz",
        "--expiry",
        "current_week",
        "--expiry",
        "next_week",
    ])
    assert args.expiry == ["current_week", "next_week"]
    assert args.instrument_master == Path("complete.json.gz")


def test_invalid_instrument_master_fails_before_keychain_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("NSE_EQ|INE002A01018\n", encoding="utf-8")
    bad_master = tmp_path / "empty.json"
    bad_master.write_text("[]", encoding="utf-8")
    args = module.build_parser().parse_args([
        "--live",
        "--keychain-service",
        "unused-service",
        "--keys-file",
        str(watchlist),
        "--instrument-master",
        str(bad_master),
    ])

    def keychain_must_not_be_called(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("Keychain must not be read when master validation fails")

    monkeypatch.setattr(module, "load_keychain_token", keychain_must_not_be_called)
    with pytest.raises(module.QualificationError, match="non-empty"):
        module.run_qualification(args)


def test_request_budget_has_distinct_terminal_exception(tmp_path: Path) -> None:
    client = module.UpstoxReadonlyQualifier(
        "test-token",
        tmp_path / "budget",
        max_requests=1,
        sleep=lambda _seconds: None,
    )
    client.results.append(
        module.RequestResult("/v3/market-quote/ltp", 200, "SUCCESS", "0" * 64, 2, None)
    )
    with pytest.raises(module.RequestBudgetExhausted, match="budget exhausted"):
        client._get("/v3/market-quote/ltp", {"instrument_key": "NSE_EQ|INE002A01018"})
    client.stop_reason = "request_budget_exhausted"
    report_path = client.write_report()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["stop_reason"] == "request_budget_exhausted"
    client.close()


def test_market_status_exchange_defaults_are_applied_at_run_time() -> None:
    args = module.build_parser().parse_args([
        "--live",
        "--keychain-service",
        "analytics-token",
        "--keys-file",
        "watchlist.txt",
        "--instrument-master",
        "complete.json.gz",
    ])
    assert args.exchange is None
    assert module.DEFAULT_EXCHANGES == ("NSE", "BSE", "NFO", "BFO", "MCX")
