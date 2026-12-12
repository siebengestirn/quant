#!/usr/bin/env python3
"""Opt-in, read-only Upstox REST qualification runner.

This module is deliberately separate from execution authority. It supports
only GET market-data / analytics endpoints, stores successful market-data
responses with SHA-256 digests, and never stores credentials or provider error
messages. No network request occurs on import or in unit tests.

Live access is explicitly opted in by the CLI and the Analytics Token should
be retrieved from macOS Keychain (never pasted into source, fixtures or logs).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx

try:
    from json_support import reject_duplicate_keys
except ImportError:  # pragma: no cover - package import fallback
    from .json_support import reject_duplicate_keys

BASE_URL = "https://api.upstox.com"
ALLOWED_HOST = "api.upstox.com"
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_MASTER_COMPRESSED_BYTES = 32 * 1024 * 1024
MAX_MASTER_DECODED_BYTES = 256 * 1024 * 1024
MAX_KEYS_QUOTE = 500
MAX_KEYS_GREEKS = 50
MAX_RPS = 1.0  # 1 req/s = 1,800 per 30 min, below the 2,000/30 min shared cap
DEFAULT_RPS = 0.75
DEFAULT_EXCHANGES = ("NSE", "BSE", "NFO", "BFO", "MCX")
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*\|[A-Za-z0-9][A-Za-z0-9 .&/_-]*$")
UNITS = {
    "minutes": set(range(1, 301)),
    "hours": set(range(1, 6)),
    "days": {1},
    "weeks": {1},
    "months": {1},
}


class QualificationError(RuntimeError):
    """Safe, non-sensitive qualification failure."""


class SensitiveDataEchoError(QualificationError):
    """Provider response unexpectedly contained credential material."""


class AuthenticationFailure(QualificationError):
    """Provider rejected the configured read-only credential."""


class RequestBudgetExhausted(QualificationError):
    """The explicit request budget was consumed; qualification must stop."""


STOP_QUALIFICATION = (AuthenticationFailure, SensitiveDataEchoError, RequestBudgetExhausted)


class ResponseTooLarge(QualificationError):
    """HTTP response exceeded the in-memory and capture size limit."""

    def __init__(self, status_code: int, bytes_seen: int) -> None:
        super().__init__("response exceeded configured size limit")
        self.status_code = status_code
        self.bytes_seen = bytes_seen


@dataclass(frozen=True)
class RequestResult:
    endpoint: str
    status_code: int
    outcome: str
    response_sha256: str | None
    response_bytes: int
    saved_file: str | None
    data_items: int | None = None
    checks: Mapping[str, int] = field(default_factory=dict)
    error_code: str | None = None
    elapsed_ms: float = 0.0
    parameters: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FeatureSummary:
    observations: int
    first_timestamp: str | None = None
    last_timestamp: str | None = None
    total_return: float | None = None
    volatility_std: float | None = None
    sma_20: float | None = None
    sma_50: float | None = None
    ema_12: float | None = None
    ema_26: float | None = None
    rsi_14: float | None = None
    atr_14: float | None = None
    atr_percent: float | None = None
    macd: float | None = None
    macd_signal: float | None = None
    macd_histogram: float | None = None
    vwap: float | None = None
    volume_sum: int | None = None
    average_volume_20: float | None = None
    volume_std_20: float | None = None
    relative_volume_20: float | None = None
    average_return: float | None = None
    positive_return_fraction: float | None = None
    max_drawdown: float | None = None
    average_range_percent: float | None = None


def validate_instrument_key(value: object) -> str:
    if not isinstance(value, str) or not KEY_RE.fullmatch(value):
        raise ValueError("invalid instrument_key")
    return value


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _strict_json(body: bytes) -> object:
    try:
        return json.loads(body.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise QualificationError("provider response was not strict JSON") from exc


def load_keychain_token(service: str, account: str | None = None) -> str:
    """Read a generic-password item from macOS Keychain without displaying it."""
    if sys.platform != "darwin":
        raise QualificationError("Keychain lookup is supported only on macOS")
    if not service or len(service) > 200 or "\x00" in service:
        raise ValueError("invalid Keychain service name")
    command = ["security", "find-generic-password", "-s", service, "-w"]
    if account:
        if len(account) > 200 or "\x00" in account:
            raise ValueError("invalid Keychain account name")
        command[2:2] = ["-a", account]
    try:
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise QualificationError("could not retrieve the configured Keychain item") from exc
    token = result.stdout.strip()
    if not token or len(token) > 8192 or any(ch.isspace() for ch in token):
        raise QualificationError("Keychain item is empty or malformed")
    return token


def _parse_payload(response: object) -> tuple[int, Mapping[str, str], bytes]:
    status = getattr(response, "status_code", None)
    headers = getattr(response, "headers", {})
    body = getattr(response, "content", None)
    if not isinstance(status, int) or isinstance(status, bool):
        raise QualificationError("invalid HTTP response status")
    if not isinstance(body, (bytes, bytearray)):
        raise QualificationError("invalid HTTP response body")
    if len(body) > MAX_BODY_BYTES:
        raise QualificationError("response exceeded configured size limit")
    safe_headers: dict[str, str] = {}
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            safe_headers[str(key).lower()] = str(value)
    return status, safe_headers, bytes(body)


class UpstoxReadonlyQualifier:
    """GET-only Upstox REST client with bounded capture and quality checks."""

    def __init__(
        self,
        token: str,
        output_dir: str | Path,
        *,
        http_client: object | None = None,
        requests_per_second: float = DEFAULT_RPS,
        timeout_seconds: float = 15.0,
        max_requests: int = 1000,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(token, str) or not token or len(token) > 8192:
            raise ValueError("invalid analytics token")
        if not _finite_number(requests_per_second) or not (0.05 <= requests_per_second <= MAX_RPS):
            raise ValueError(f"requests_per_second must be between 0.05 and {MAX_RPS}")
        if not _finite_number(timeout_seconds) or not (1 <= timeout_seconds <= 30):
            raise ValueError("timeout_seconds must be between 1 and 30")
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) or not (1 <= max_requests <= 10000):
            raise ValueError("max_requests must be between 1 and 10000")
        self._token = token
        self.output_dir = Path(output_dir)
        self.raw_dir = self.output_dir / "raw"
        self._client = http_client or httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(timeout_seconds),
            trust_env=False,
        )
        # Fail closed for injected clients that explicitly advertise redirects.
        if getattr(self._client, "follow_redirects", False) is not False:
            raise ValueError("HTTP client must have automatic redirects disabled")
        self.rps = float(requests_per_second)
        self.timeout = float(timeout_seconds)
        self.max_requests = max_requests
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request_at: float | None = None
        self._cooldown_until = 0.0
        self.results: list[RequestResult] = []
        self.features: list[dict[str, object]] = []
        self.quote_snapshots: dict[str, dict[str, float]] = {
            "ltp": {},
            "ohlc_1d": {},
            "ohlc_I1": {},
            "ohlc_I30": {},
            "quotes": {},
        }
        self.option_chain_prices: dict[str, float] = {}
        self.option_greek_prices: dict[str, float] = {}
        self.instrument_master_info: Mapping[str, object] | None = None
        self.stop_reason: str | None = None
        self._closed = False
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.output_dir, 0o700)
            os.chmod(self.raw_dir, 0o700)
        except OSError:
            pass

    def close(self) -> None:
        if not self._closed:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()
            self._token = ""
            self._closed = True

    def __enter__(self) -> UpstoxReadonlyQualifier:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _pace(self) -> None:
        now = self._monotonic()
        gap = 1.0 / self.rps
        remaining = max(0.0, self._cooldown_until - now)
        if self._last_request_at is not None:
            remaining = max(remaining, gap - (now - self._last_request_at))
        if remaining > 0:
            self._sleep(remaining)
        self._last_request_at = self._monotonic()

    def _save_success(self, endpoint_id: int, body: bytes, digest: str) -> str:
        name = f"{endpoint_id:06d}_{digest}.json"
        path = self.raw_dir / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        return str(path.relative_to(self.output_dir))

    def _append_manifest(self, result: RequestResult) -> None:
        path = self.output_dir / "requests.jsonl"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(asdict(result), sort_keys=True, separators=(",", ":")) + "\n")
                handle.flush()
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _get(
        self,
        endpoint: str,
        params: Mapping[str, str] | None = None,
        *,
        validator: Callable[[object], tuple[int | None, Mapping[str, int]]] | None = None,
    ) -> object:
        if self._closed:
            raise QualificationError("qualifier is closed")
        if len(self.results) >= self.max_requests:
            raise RequestBudgetExhausted("request budget exhausted")
        if not endpoint.startswith(("/v2/", "/v3/")) or ".." in endpoint:
            raise ValueError("endpoint is outside the approved GET-only API surface")
        self._pace()
        url = BASE_URL + endpoint
        started = self._monotonic()
        try:
            request_headers = {
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
            }
            if isinstance(self._client, httpx.Client):
                request = self._client.build_request(
                    "GET",
                    url,
                    params=dict(params or {}),
                    headers=request_headers,
                    timeout=self.timeout,
                )
                response = self._client.send(request, stream=True)
                try:
                    chunks = bytearray()
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        chunks.extend(chunk)
                        if len(chunks) > MAX_BODY_BYTES:
                            raise ResponseTooLarge(response.status_code, len(chunks))
                    response_view = SimpleNamespace(
                        status_code=response.status_code,
                        headers=response.headers,
                        content=bytes(chunks),
                    )
                    status, headers, body = _parse_payload(response_view)
                finally:
                    response.close()
            else:
                response = self._client.get(
                    url,
                    params=dict(params or {}),
                    headers=request_headers,
                    timeout=self.timeout,
                    follow_redirects=False,
                )
                status, headers, body = _parse_payload(response)
        except ResponseTooLarge as exc:
            result = RequestResult(
                endpoint=endpoint,
                status_code=exc.status_code,
                outcome="RESPONSE_TOO_LARGE",
                response_sha256=None,
                response_bytes=exc.bytes_seen,
                saved_file=None,
                elapsed_ms=(self._monotonic() - started) * 1000,
                parameters=dict(params or {}),
            )
            self.results.append(result)
            self._append_manifest(result)
            raise QualificationError("Upstox response exceeded the configured size limit") from None
        except (httpx.RequestError, OSError):
            # Never propagate exception text; HTTP clients can include headers.
            result = RequestResult(endpoint, 0, "TRANSPORT_ERROR", None, 0, None, elapsed_ms=(self._monotonic() - started) * 1000, parameters=dict(params or {}))
            self.results.append(result)
            self._append_manifest(result)
            raise QualificationError("Upstox transport failed; details intentionally redacted") from None
        if self._token.encode("utf-8") in body:
            result = RequestResult(endpoint, status, "CREDENTIAL_ECHO_REJECTED", None, 0, None, elapsed_ms=(self._monotonic() - started) * 1000, parameters=dict(params or {}))
            self.results.append(result)
            self._append_manifest(result)
            raise SensitiveDataEchoError("provider response unexpectedly contained credential material") from None
        if 300 <= status < 400:
            outcome, error_code, payload = "UNEXPECTED_REDIRECT", None, None
        elif status < 200 or status >= 300:
            error_code = None
            try:
                err = _strict_json(body)
                if isinstance(err, Mapping):
                    data = err.get("errors") or err.get("error") or err.get("data")
                    if isinstance(data, Mapping):
                        raw_code = data.get("errorCode") or data.get("code")
                        if isinstance(raw_code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_code):
                            error_code = raw_code
            except QualificationError:
                pass
            outcome, payload = "HTTP_ERROR", None
        else:
            try:
                parsed = _strict_json(body)
            except QualificationError:
                result = RequestResult(endpoint, status, "SCHEMA_INVALID", None, len(body), None, elapsed_ms=(self._monotonic() - started) * 1000, parameters=dict(params or {}))
                self.results.append(result)
                self._append_manifest(result)
                raise
            if not isinstance(parsed, Mapping) or parsed.get("status") != "success" or "data" not in parsed:
                result = RequestResult(endpoint, status, "SCHEMA_INVALID", None, len(body), None, elapsed_ms=(self._monotonic() - started) * 1000, parameters=dict(params or {}))
                self.results.append(result)
                self._append_manifest(result)
                raise QualificationError("Upstox response failed the success-envelope contract")
            payload = parsed
            error_code = None
            outcome = "SUCCESS"
        digest = hashlib.sha256(body).hexdigest() if body else None
        saved_file = None
        data_items = None
        checks: Mapping[str, int] = {}
        if outcome == "SUCCESS":
            # Preserve the exact successful provider payload before quality
            # assertions so a rejected response remains reproducible.
            saved_file = self._save_success(len(self.results) + 1, body, digest or "")
            if validator is not None:
                try:
                    data_items, checks = validator(payload)
                except QualificationError:
                    outcome = "QUALITY_FAILED"
                    error_code = "DATA_QUALITY"
        if status == 429:
            retry_after = headers.get("retry-after", "")
            try:
                cooldown = float(retry_after)
            except (TypeError, ValueError):
                cooldown = 30.0
            self._cooldown_until = max(self._cooldown_until, self._monotonic() + min(120.0, max(5.0, cooldown)))
        result = RequestResult(
            endpoint=endpoint,
            status_code=status,
            outcome=outcome,
            response_sha256=digest,
            response_bytes=len(body),
            saved_file=saved_file,
            data_items=data_items,
            checks=dict(checks),
            error_code=error_code,
            elapsed_ms=(self._monotonic() - started) * 1000,
            parameters=dict(params or {}),
        )
        self.results.append(result)
        self._append_manifest(result)
        if status in (401, 403):
            raise AuthenticationFailure(f"Upstox authentication/permission failed (HTTP {status})")
        if outcome != "SUCCESS":
            raise QualificationError(f"Upstox request failed: {outcome} (HTTP {status}){', code ' + error_code if error_code else ''}")
        return payload

    @staticmethod
    def _check_quote_payload(expected: Sequence[str]) -> Callable[[object], tuple[int, Mapping[str, int]]]:
        def check(payload: object) -> tuple[int, Mapping[str, int]]:
            data = payload.get("data") if isinstance(payload, Mapping) else None
            if not isinstance(data, Mapping):
                raise QualificationError("quote response data must be an object")
            keys_present = set()
            invalid_prices = 0
            invalid_identity = 0
            for item in data.values():
                if not isinstance(item, Mapping):
                    invalid_prices += 1
                    continue
                token = item.get("instrument_token")
                if isinstance(token, str):
                    keys_present.add(token)
                else:
                    invalid_identity += 1
                price = item.get("last_price")
                if price is not None and (not _finite_number(price) or float(price) < 0):
                    invalid_prices += 1
            missing = len(set(expected) - keys_present)
            unexpected = len(keys_present - set(expected))
            return len(data), {"requested_instruments": len(expected), "returned_items": len(data), "missing_items": missing, "unexpected_items": unexpected, "invalid_identity": invalid_identity, "invalid_prices": invalid_prices}
        return check

    @staticmethod
    def _check_candles(payload: object) -> tuple[int, Mapping[str, int]]:
        data = payload.get("data") if isinstance(payload, Mapping) else None
        candles = data.get("candles") if isinstance(data, Mapping) else None
        if not isinstance(candles, list):
            raise QualificationError("candle response missing data.candles array")
        invalid_shape = invalid_ohlc = invalid_time = duplicate_time = 0
        stamps: list[datetime] = []
        for row in candles:
            if not isinstance(row, list) or len(row) not in (6, 7):
                invalid_shape += 1
                continue
            stamp, opening, high, low, close, volume = row[:6]
            if not isinstance(stamp, str):
                invalid_time += 1
            else:
                try:
                    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        raise ValueError
                    stamps.append(parsed)
                except ValueError:
                    invalid_time += 1
            prices = (opening, high, low, close)
            if not all(_finite_number(value) and float(value) > 0 for value in prices):
                invalid_ohlc += 1
            elif float(high) < max(float(opening), float(close), float(low)) or float(low) > min(float(opening), float(close), float(high)):
                invalid_ohlc += 1
            if isinstance(volume, bool) or not isinstance(volume, int) or volume < 0:
                invalid_ohlc += 1
            if len(row) == 7 and (
                isinstance(row[6], bool)
                or not _finite_number(row[6])
                or float(row[6]) < -1
            ):
                invalid_ohlc += 1
        duplicate_time = len(stamps) - len(set(stamps))
        parsed_stamps = stamps
        ascending = all(parsed_stamps[index] <= parsed_stamps[index + 1] for index in range(len(parsed_stamps) - 1))
        descending = all(parsed_stamps[index] >= parsed_stamps[index + 1] for index in range(len(parsed_stamps) - 1))
        out_of_order = 0 if ascending or descending else 1
        if invalid_shape or invalid_ohlc or invalid_time or duplicate_time or out_of_order:
            raise QualificationError(
                f"candle quality checks failed: shape={invalid_shape}, ohlc={invalid_ohlc}, timestamp={invalid_time}, duplicate={duplicate_time}, order={out_of_order}"
            )
        return len(candles), {"invalid_shape": invalid_shape, "invalid_ohlc_or_volume": invalid_ohlc, "invalid_timestamp": invalid_time, "duplicate_timestamp": duplicate_time, "non_monotonic_order": out_of_order}

    @staticmethod
    def feature_summary(candles: Sequence[Sequence[object]]) -> FeatureSummary:
        """Compute deterministic OHLCV features from chronologically sorted bars.

        RSI and ATR use Wilder smoothing; EMA uses an SMA seed. Return
        volatility is the sample standard deviation of unannualised simple
        returns. Indicator conventions are explicit so independent vectors
        can verify them rather than treating vendor fields as ground truth.
        """
        clean: list[tuple[datetime, float, float, float, float, int]] = []
        for row in candles:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            ts, o, h, low, close, volume = row[:6]
            if (
                not isinstance(ts, str)
                or not all(_finite_number(x) and float(x) > 0 for x in (o, h, low, close))
                or isinstance(volume, bool)
                or not isinstance(volume, int)
                or volume < 0
            ):
                continue
            try:
                stamp = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except ValueError:
                continue
            if stamp.tzinfo is None:
                continue
            if (
                float(h) < max(float(o), float(close), float(low))
                or float(low) > min(float(o), float(close), float(h))
            ):
                continue
            clean.append((stamp, float(o), float(h), float(low), float(close), volume))
        clean.sort(key=lambda row: row[0])
        if not clean:
            return FeatureSummary(observations=0)
        closes = [row[4] for row in clean]
        highs = [row[2] for row in clean]
        lows = [row[3] for row in clean]
        volumes = [row[5] for row in clean]
        returns = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes)) if closes[i - 1] > 0]
        vol_std = None
        if len(returns) >= 2:
            mean = sum(returns) / len(returns)
            vol_std = math.sqrt(sum((x - mean) ** 2 for x in returns) / (len(returns) - 1))
        gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
        losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
        rsi = None
        if len(gains) >= 14:
            avg_gain = sum(gains[:14]) / 14
            avg_loss = sum(losses[:14]) / 14
            for gain, loss in zip(gains[14:], losses[14:], strict=False):
                avg_gain = (avg_gain * 13 + gain) / 14
                avg_loss = (avg_loss * 13 + loss) / 14
            rsi = 100.0 if avg_loss == 0 and avg_gain > 0 else (50.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss))
        true_ranges = [
            max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
            for i in range(1, len(clean))
        ]
        atr = None
        if len(true_ranges) >= 14:
            atr = sum(true_ranges[:14]) / 14
            for true_range in true_ranges[14:]:
                atr = (atr * 13 + true_range) / 14

        def ema_series(period: int, values: Sequence[float]) -> list[float]:
            if len(values) < period:
                return []
            alpha = 2.0 / (period + 1)
            seed = sum(values[:period]) / period
            output = [seed]
            current = seed
            for value in values[period:]:
                current = alpha * value + (1 - alpha) * current
                output.append(current)
            return output

        ema12_series = ema_series(12, closes)
        ema26_series = ema_series(26, closes)
        ema12 = ema12_series[-1] if ema12_series else None
        ema26 = ema26_series[-1] if ema26_series else None
        macd = None
        macd_signal = None
        macd_histogram = None
        if len(closes) >= 26:
            fast_alpha = 2.0 / 13
            slow_alpha = 2.0 / 27
            fast = sum(closes[:12]) / 12
            slow = sum(closes[:26]) / 26
            macd_series: list[float] = []
            for index, close in enumerate(closes):
                if index >= 12:
                    fast = fast_alpha * close + (1 - fast_alpha) * fast
                if index >= 26:
                    slow = slow_alpha * close + (1 - slow_alpha) * slow
                    macd_series.append(fast - slow)
            if macd_series:
                macd = macd_series[-1]
            signal_series = ema_series(9, macd_series)
            if signal_series:
                macd_signal = signal_series[-1]
                macd_histogram = macd - macd_signal if macd is not None else None
        total_return = closes[-1] / closes[0] - 1 if closes[0] > 0 else None
        average_return = sum(returns) / len(returns) if returns else None
        positive_return_fraction = sum(value > 0 for value in returns) / len(returns) if returns else None
        peak = closes[0]
        max_drawdown = 0.0
        for close in closes:
            peak = max(peak, close)
            if peak > 0:
                max_drawdown = max(max_drawdown, (peak - close) / peak)
        recent_volumes = [float(value) for value in volumes[-20:]]
        average_volume_20 = sum(recent_volumes) / len(recent_volumes) if len(recent_volumes) == 20 else None
        volume_std_20 = None
        relative_volume_20 = None
        if average_volume_20 is not None:
            volume_std_20 = math.sqrt(sum((value - average_volume_20) ** 2 for value in recent_volumes) / 19)
            relative_volume_20 = recent_volumes[-1] / average_volume_20 if average_volume_20 > 0 else None
        atr_percent = atr / closes[-1] * 100 if atr is not None and closes[-1] > 0 else None
        typical_volume = sum(((highs[i] + lows[i] + closes[i]) / 3) * volumes[i] for i in range(len(clean)))
        vwap = typical_volume / sum(volumes) if sum(volumes) > 0 else None
        average_range_percent = sum((highs[i] - lows[i]) / closes[i] * 100 for i in range(len(clean)) if closes[i] > 0) / len(clean)
        return FeatureSummary(
            observations=len(clean),
            first_timestamp=clean[0][0].isoformat(),
            last_timestamp=clean[-1][0].isoformat(),
            total_return=total_return,
            volatility_std=vol_std,
            sma_20=sum(closes[-20:]) / 20 if len(closes) >= 20 else None,
            sma_50=sum(closes[-50:]) / 50 if len(closes) >= 50 else None,
            ema_12=ema12,
            ema_26=ema26,
            rsi_14=rsi,
            atr_14=atr,
            atr_percent=atr_percent,
            macd=macd,
            macd_signal=macd_signal,
            macd_histogram=macd_histogram,
            vwap=vwap,
            volume_sum=sum(volumes),
            average_volume_20=average_volume_20,
            volume_std_20=volume_std_20,
            relative_volume_20=relative_volume_20,
            average_return=average_return,
            positive_return_fraction=positive_return_fraction,
            max_drawdown=max_drawdown,
            average_range_percent=average_range_percent,
        )

    @staticmethod
    def _check_greeks_payload(expected: Sequence[str]) -> Callable[[object], tuple[int, Mapping[str, int]]]:
        base_check = UpstoxReadonlyQualifier._check_quote_payload(expected)

        def check(payload: object) -> tuple[int, Mapping[str, int]]:
            items, base = base_check(payload)
            data = payload.get("data", {}) if isinstance(payload, Mapping) else {}
            invalid_greeks = 0
            for item in data.values() if isinstance(data, Mapping) else ():
                if not isinstance(item, Mapping):
                    continue
                for field_name in ("iv", "delta", "gamma", "theta", "vega"):
                    value = item.get(field_name)
                    if value is not None and not _finite_number(value):
                        invalid_greeks += 1
                delta = item.get("delta")
                gamma = item.get("gamma")
                iv = item.get("iv")
                if delta is not None and _finite_number(delta) and not -1.000001 <= float(delta) <= 1.000001:
                    invalid_greeks += 1
                if gamma is not None and _finite_number(gamma) and float(gamma) < 0:
                    invalid_greeks += 1
                if iv is not None and _finite_number(iv) and float(iv) < 0:
                    invalid_greeks += 1
            checks = dict(base)
            checks["invalid_greeks"] = invalid_greeks
            if invalid_greeks:
                raise QualificationError("option Greek quality checks failed")
            return items, checks

        return check

    def quote(self, kind: str, keys: Sequence[str], interval: str = "1d") -> object:
        if kind not in {"ltp", "ohlc", "quotes"}:
            raise ValueError("quote kind must be ltp, ohlc or quotes")
        if not keys or len(keys) > MAX_KEYS_QUOTE:
            raise ValueError("quote request must contain 1..500 keys")
        valid = [validate_instrument_key(key) for key in keys]
        params = {"instrument_key": ",".join(valid)}
        if kind == "ohlc":
            if interval not in {"1d", "I1", "I30"}:
                raise ValueError("OHLC interval must be 1d, I1 or I30")
            params["interval"] = interval
        payload = self._get(f"/v3/market-quote/{kind}", params, validator=self._check_quote_payload(valid))
        data = payload.get("data", {}) if isinstance(payload, Mapping) else {}
        if isinstance(data, Mapping):
            for item in data.values():
                if isinstance(item, Mapping):
                    key = item.get("instrument_token")
                    price = item.get("last_price")
                    if isinstance(key, str) and _finite_number(price) and float(price) >= 0:
                        snapshot_kind = f"ohlc_{interval}" if kind == "ohlc" else kind
                        self.quote_snapshots[snapshot_kind][key] = float(price)
        return payload

    def historical(self, key: str, unit: str, interval: int, start: str, end: str) -> object:
        key = validate_instrument_key(key)
        if unit not in UNITS or isinstance(interval, bool) or interval not in UNITS[unit]:
            raise ValueError("unsupported historical candle unit/interval")
        start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
        if start_date > end_date:
            raise ValueError("historical start must not be after end")
        if unit in {"minutes", "hours"} and start_date < date(2022, 1, 1):
            raise ValueError("minute/hour history is documented from January 2022")
        # Match the published per-request retrieval windows. Weekly/monthly
        # have no provider-stated cap, but the harness uses a bounded window
        # for body-size and replayability.
        max_days = 31 if unit == "minutes" and interval <= 15 else 92 if unit in {"minutes", "hours"} else 3650
        if (end_date - start_date).days + 1 > max_days:
            raise ValueError(f"historical {unit}:{interval} range exceeds harness cap of {max_days} days; split the range")
        endpoint = f"/v3/historical-candle/{quote(key, safe='')}/{unit}/{interval}/{end}/{start}"
        payload = self._get(endpoint, validator=self._check_candles)
        data = payload.get("data", {}) if isinstance(payload, Mapping) else {}
        rows = data.get("candles", []) if isinstance(data, Mapping) else []
        feature = asdict(self.feature_summary(rows))
        self.features.append({"instrument_key": key, "unit": unit, "interval": interval, "from_date": start, "to_date": end, **feature})
        return payload

    def intraday(self, key: str, unit: str, interval: int) -> object:
        key = validate_instrument_key(key)
        if unit not in {"minutes", "hours", "days"} or isinstance(interval, bool) or interval not in UNITS[unit]:
            raise ValueError("unsupported intraday candle unit/interval")
        endpoint = f"/v3/historical-candle/intraday/{quote(key, safe='')}/{unit}/{interval}"
        return self._get(endpoint, validator=self._check_candles)

    def option_contracts(self, underlying: str, expiry: str | None = None) -> object:
        params = {"instrument_key": validate_instrument_key(underlying)}
        if expiry:
            params["expiry_date"] = expiry
        return self._get("/v2/option/contract", params, validator=self._check_list_data)

    def option_chain(self, underlying: str, expiry: str) -> object:
        params = {"instrument_key": validate_instrument_key(underlying), "expiry_date": expiry}
        payload = self._get("/v2/option/chain", params, validator=self._check_option_chain)
        data = payload.get("data", []) if isinstance(payload, Mapping) else []
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, Mapping):
                    continue
                for side in ("call_options", "put_options"):
                    option = row.get(side)
                    market = option.get("market_data") if isinstance(option, Mapping) else None
                    key = option.get("instrument_key") if isinstance(option, Mapping) else None
                    price = market.get("ltp") if isinstance(market, Mapping) else None
                    if isinstance(key, str) and _finite_number(price) and float(price) >= 0:
                        self.option_chain_prices[key] = float(price)
        return payload

    def option_greeks(self, keys: Sequence[str]) -> object:
        if not keys or len(keys) > MAX_KEYS_GREEKS:
            raise ValueError("option Greeks request must contain 1..50 keys")
        valid = [validate_instrument_key(key) for key in keys]
        payload = self._get("/v3/market-quote/option-greek", {"instrument_key": ",".join(valid)}, validator=self._check_greeks_payload(valid))
        data = payload.get("data", {}) if isinstance(payload, Mapping) else {}
        if isinstance(data, Mapping):
            for item in data.values():
                if isinstance(item, Mapping):
                    key = item.get("instrument_token")
                    price = item.get("last_price")
                    if isinstance(key, str) and _finite_number(price) and float(price) >= 0:
                        self.option_greek_prices[key] = float(price)
        return payload

    def market_timings(self, requested_date: str) -> object:
        date.fromisoformat(requested_date)
        return self._get(f"/v2/market/timings/{requested_date}", validator=self._check_list_data)

    def market_status(self, exchange: str) -> object:
        if not re.fullmatch(r"[A-Z0-9]{2,8}", exchange):
            raise ValueError("invalid exchange")
        return self._get(f"/v2/market/status/{exchange}")

    @staticmethod
    def _check_list_data(payload: object) -> tuple[int, Mapping[str, int]]:
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, list):
            raise QualificationError("provider data must be an array")
        return len(data), {"data_items": len(data)}

    @staticmethod
    def _check_option_chain(payload: object) -> tuple[int, Mapping[str, int]]:
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, list):
            raise QualificationError("option chain data must be an array")
        invalid_strikes = duplicate_strikes = invalid_pairs = invalid_quotes = 0
        strikes: list[float] = []
        for row in data:
            if not isinstance(row, Mapping) or not _finite_number(row.get("strike_price")):
                invalid_strikes += 1
                continue
            strike = float(row["strike_price"])
            strikes.append(strike)
            for side in ("call_options", "put_options"):
                option = row.get(side)
                if option is not None and not isinstance(option, Mapping):
                    invalid_pairs += 1
                    continue
                if isinstance(option, Mapping):
                    key = option.get("instrument_key")
                    if key is not None:
                        try:
                            validate_instrument_key(key)
                        except ValueError:
                            invalid_pairs += 1
                    market = option.get("market_data")
                    if isinstance(market, Mapping):
                        bid, ask = market.get("bid_price"), market.get("ask_price")
                        if bid is not None and ask is not None and _finite_number(bid) and _finite_number(ask) and float(bid) > float(ask) and float(ask) > 0:
                            invalid_quotes += 1
        duplicate_strikes = len(strikes) - len(set(strikes))
        if invalid_strikes or duplicate_strikes or invalid_pairs:
            raise QualificationError(f"option-chain checks failed: strikes={invalid_strikes}, duplicate={duplicate_strikes}, contract_keys={invalid_pairs}")
        return len(data), {"invalid_strikes": invalid_strikes, "duplicate_strikes": duplicate_strikes, "invalid_contract_keys": invalid_pairs, "crossed_quotes": invalid_quotes}

    def option_keys_from_chain(self, payload: object) -> list[str]:
        data = payload.get("data", []) if isinstance(payload, Mapping) else []
        found: set[str] = set()
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, Mapping):
                    continue
                for side in ("call_options", "put_options"):
                    option = row.get(side)
                    if isinstance(option, Mapping) and isinstance(option.get("instrument_key"), str):
                        try:
                            found.add(validate_instrument_key(option["instrument_key"]))
                        except ValueError:
                            continue
        return sorted(found)

    def quote_reconciliation(self) -> dict[str, object]:
        """Compare contemporaneous REST quote endpoints without assuming atomicity."""
        instruments = sorted(set().union(*(set(values) for values in self.quote_snapshots.values())))
        comparisons = []
        for key in instruments:
            values = {name: rows[key] for name, rows in self.quote_snapshots.items() if key in rows}
            if len(values) < 2:
                continue
            high, low = max(values.values()), min(values.values())
            relative = (high - low) / max(abs(low), 1e-12)
            comparisons.append({"instrument_key": key, "sources": values, "absolute_range": high - low, "relative_range": relative})
        return {
            "instruments_seen": len(instruments),
            "instruments_with_multiple_sources": len(comparisons),
            "exact_matches": sum(item["absolute_range"] == 0 for item in comparisons),
            "maximum_relative_range": max((item["relative_range"] for item in comparisons), default=None),
            "comparisons": comparisons,
            "interpretation": "REST endpoints are separate snapshots, not an atomic market tick; differences are reported, not automatically treated as defects.",
        }

    def option_price_reconciliation(self) -> dict[str, object]:
        comparisons = []
        for key in sorted(set(self.option_chain_prices) & set(self.option_greek_prices)):
            chain_price = self.option_chain_prices[key]
            greek_price = self.option_greek_prices[key]
            comparisons.append({"instrument_key": key, "chain_ltp": chain_price, "greek_last_price": greek_price, "absolute_difference": abs(chain_price - greek_price)})
        return {"instruments_compared": len(comparisons), "comparisons": comparisons}

    def report(self) -> dict[str, object]:
        counts: dict[str, int] = {}
        for result in self.results:
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
        return {
            "schema_version": 1,
            "provider": "upstox",
            "mode": "read_only_rest_qualification",
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "execution_route_enabled": False,
            "credential_material_persisted": False,
            "requests": len(self.results),
            "outcomes": counts,
            "records": [asdict(item) for item in self.results],
            "features": self.features,
            "instrument_master": self.instrument_master_info,
            "stop_reason": self.stop_reason,
            "quote_reconciliation": self.quote_reconciliation(),
            "option_price_reconciliation": self.option_price_reconciliation(),
        }

    def write_report(self) -> Path:
        report = self.report()
        path = self.output_dir / "qualification-report.json"
        temporary = self.output_dir / ".qualification-report.json.tmp"
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        return path


def _read_keys(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    keys = []
    for line in lines:
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        keys.append(validate_instrument_key(value))
    if not keys:
        raise ValueError("instrument key file contains no keys")
    if len(keys) != len(set(keys)):
        raise ValueError("instrument key file contains duplicates")
    return keys



def verify_instrument_master(path: Path, requested_keys: Sequence[str]) -> dict[str, object]:
    """Verify a fresh local Upstox BOD JSON master contains every requested key.

    Accepts the official gzip JSON download or its uncompressed JSON form.
    The compressed and decompressed byte limits prevent an unexpectedly large
    or pathological input from consuming unbounded memory.
    """
    try:
        file_size = path.stat().st_size
        with path.open("rb") as handle:
            magic = handle.read(2)
        is_gzip = magic == b"\x1f\x8b"
        file_limit = (
            MAX_MASTER_COMPRESSED_BYTES if is_gzip else MAX_MASTER_DECODED_BYTES
        )
        if file_size > file_limit:
            raise QualificationError("instrument master file exceeded the size limit")
        raw = path.read_bytes()
    except QualificationError:
        raise
    except OSError as exc:
        raise QualificationError("could not read the supplied Upstox instrument master") from exc
    if is_gzip:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                decoded = stream.read(MAX_MASTER_DECODED_BYTES + 1)
        except (OSError, EOFError) as exc:
            raise QualificationError("instrument master gzip was malformed") from exc
        if len(decoded) > MAX_MASTER_DECODED_BYTES:
            raise QualificationError("decoded instrument master exceeded the size limit")
    else:
        decoded = raw
        if len(decoded) > MAX_MASTER_DECODED_BYTES:
            raise QualificationError("instrument master exceeded the size limit")
    document = _strict_json(decoded)
    if not isinstance(document, list) or not document:
        raise QualificationError("instrument master root must be a non-empty JSON array")
    master_keys: set[str] = set()
    duplicate_keys = 0
    malformed_records = 0
    for row in document:
        if not isinstance(row, Mapping):
            malformed_records += 1
            continue
        key = row.get("instrument_key")
        if not isinstance(key, str):
            malformed_records += 1
            continue
        if key in master_keys:
            duplicate_keys += 1
        master_keys.add(key)
    if malformed_records:
        raise QualificationError("instrument master contains malformed instrument records")
    missing = sorted(set(requested_keys) - master_keys)
    if duplicate_keys:
        raise QualificationError("instrument master contains duplicate instrument_key values")
    if missing:
        sample = ", ".join(missing[:5])
        raise QualificationError(
            f"{len(missing)} requested keys are absent from the supplied current master: {sample}"
        )
    return {
        "file_name": path.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "file_bytes": len(raw),
        "decoded_bytes": len(decoded),
        "instrument_records": len(document),
        "unique_instrument_keys": len(master_keys),
        "watchlist_keys_verified": len(requested_keys),
        "format": "gzip-json" if is_gzip else "json",
    }


def split_historical_range(unit: str, interval: int, start: str, end: str) -> list[tuple[str, str]]:
    """Split inclusive date ranges into API-safe, bounded request windows."""
    if unit not in UNITS or isinstance(interval, bool) or interval not in UNITS[unit]:
        raise ValueError("unsupported historical candle unit/interval")
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        raise ValueError("historical start must not be after end")
    limit = 31 if unit == "minutes" and interval <= 15 else 92 if unit in {"minutes", "hours"} else 3650
    result: list[tuple[str, str]] = []
    cursor = first
    while cursor <= last:
        chunk_end = min(last, cursor.fromordinal(cursor.toordinal() + limit - 1))
        result.append((cursor.isoformat(), chunk_end.isoformat()))
        cursor = chunk_end.fromordinal(chunk_end.toordinal() + 1)
    return result


def run_qualification(args: argparse.Namespace) -> Path:
    if not getattr(args, "live", False):
        raise QualificationError("live access requires explicit --live opt-in")
    keys = _read_keys(args.keys_file)
    underlyings = [validate_instrument_key(key) for key in args.underlying]
    master_info = verify_instrument_master(args.instrument_master, keys)
    today = date.today().isoformat()
    end = args.to_date or today
    start = args.from_date or date.fromisoformat(end).replace(day=1).isoformat()
    intervals = []
    for raw in args.intervals.split(","):
        unit, sep, value = raw.partition(":")
        if not sep or not value.isdigit():
            raise ValueError("intervals must be comma separated unit:interval values")
        intervals.append((unit, int(value)))
    token = load_keychain_token(args.keychain_service, args.keychain_account)
    try:
        with UpstoxReadonlyQualifier(
            token,
            args.output,
            requests_per_second=args.rps,
            timeout_seconds=args.timeout,
            max_requests=args.max_requests,
        ) as client:
            token = ""
            client.instrument_master_info = master_info
            try:
                # Batch quote endpoints obey the documented provider maximum.
                for offset in range(0, len(keys), MAX_KEYS_QUOTE):
                    batch = keys[offset : offset + MAX_KEYS_QUOTE]
                    for kind in ("ltp", "quotes"):
                        try:
                            client.quote(kind, batch)
                        except QualificationError as exc:
                            if args.fail_fast or isinstance(exc, STOP_QUALIFICATION):
                                raise
                    for interval in ("1d", "I1", "I30"):
                        try:
                            client.quote("ohlc", batch, interval)
                        except QualificationError as exc:
                            if args.fail_fast or isinstance(exc, STOP_QUALIFICATION):
                                raise
                for key in keys:
                    for unit, interval in intervals:
                        for batch_start, batch_end in split_historical_range(
                            unit, interval, start, end
                        ):
                            try:
                                client.historical(
                                    key, unit, interval, batch_start, batch_end
                                )
                            except QualificationError as exc:
                                if args.fail_fast or isinstance(exc, STOP_QUALIFICATION):
                                    raise
                    if args.include_intraday:
                        for unit, interval in (
                            ("minutes", 1),
                            ("minutes", 5),
                            ("minutes", 15),
                            ("hours", 1),
                        ):
                            try:
                                client.intraday(key, unit, interval)
                            except QualificationError as exc:
                                if args.fail_fast or isinstance(exc, STOP_QUALIFICATION):
                                    raise
                for underlying in underlyings:
                    for expiry in args.expiry or ["current_week"]:
                        try:
                            client.option_contracts(underlying, expiry)
                            chain = client.option_chain(underlying, expiry)
                            option_keys = client.option_keys_from_chain(chain)
                            for offset in range(0, len(option_keys), MAX_KEYS_GREEKS):
                                client.option_greeks(
                                    option_keys[offset : offset + MAX_KEYS_GREEKS]
                                )
                        except QualificationError as exc:
                            if args.fail_fast or isinstance(exc, STOP_QUALIFICATION):
                                raise
                try:
                    client.market_timings(args.market_date or today)
                except QualificationError as exc:
                    if args.fail_fast or isinstance(exc, STOP_QUALIFICATION):
                        raise
                for exchange in args.exchange or DEFAULT_EXCHANGES:
                    try:
                        client.market_status(exchange)
                    except QualificationError as exc:
                        if args.fail_fast or isinstance(exc, STOP_QUALIFICATION):
                            raise
            except RequestBudgetExhausted:
                client.stop_reason = "request_budget_exhausted"
            path = client.write_report()
    finally:
        token = ""
    return path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only Upstox REST qualification; live access is opt-in.")
    parser.add_argument("--live", action="store_true", help="explicitly enable real HTTP requests")
    parser.add_argument("--keychain-service", required=True, help="macOS Keychain generic-password service name")
    parser.add_argument("--keychain-account", help="optional Keychain account selector")
    parser.add_argument("--keys-file", type=Path, required=True, help="text file: one Upstox instrument_key per line")
    parser.add_argument("--instrument-master", type=Path, required=True, help="fresh official Upstox complete BOD JSON/GZIP master")
    parser.add_argument("--underlying", action="append", default=[], help="option-chain underlying instrument_key; repeatable")
    parser.add_argument(
        "--expiry",
        action="append",
        help="option expiry date or relative keyword; repeat for multiple expiries",
    )
    parser.add_argument("--from-date")
    parser.add_argument("--to-date")
    parser.add_argument("--market-date")
    parser.add_argument("--exchange", action="append", default=None, help="market-status exchange; repeatable (default: NSE,BSE,NFO,BFO,MCX)")
    parser.add_argument("--intervals", default="minutes:1,hours:1,days:1,weeks:1,months:1")
    parser.add_argument("--include-intraday", action="store_true")
    parser.add_argument("--rps", type=float, default=DEFAULT_RPS, help="request rate, hard-capped at 1 request/second to stay under the 30-minute quota")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--max-requests", type=int, default=1000)
    parser.add_argument("--output", type=Path, default=Path("data/upstox-qualification"))
    parser.add_argument("--fail-fast", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("refusing to run without --live; no network access is enabled by default")
    try:
        report_path = run_qualification(args)
    except (ValueError, QualificationError, OSError) as exc:
        print(f"qualification failed: {exc}", file=sys.stderr)
        return 2
    print(f"Upstox read-only qualification report: {report_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI integration
    raise SystemExit(main())
