#!/usr/bin/env python3
"""Isolated Upstox Sandbox V3 order client.

Only the officially sandbox-enabled V3 place, modify and cancel operations are
implemented. The official SDK maps ``sandbox=True`` to
``https://api-sandbox.upstox.com`` and restricts those operations to
``/v3/order/place``, ``/v3/order/modify`` and ``/v3/order/cancel``. Production,
HFT, localhost, arbitrary hosts and redirects are never accepted.

No request occurs on import, construction, dry-run or application startup. A
network write requires ``confirm=True`` (CLI: ``--confirm-sandbox-order``).
There is no automatic retry. A timeout returns ``UNKNOWN`` because the broker
may have accepted the request; reconciliation is outside this isolated client.
This module is not connected to ExecutionGateway, PostgreSQL financial
authority, the Analytics integration, or production order routing.

Official contract references:
- https://upstox.com/developer/api-documentation/sandbox
- https://upstox.com/developer/api-documentation/v3/place-order
- https://upstox.com/developer/api-documentation/v3/modify-order
- https://upstox.com/developer/api-documentation/v3/cancel-order
- https://github.com/upstox/upstox-python (Configuration.sandbox)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

import httpx

try:
    from json_support import reject_duplicate_keys
except ImportError:  # pragma: no cover - package import fallback
    from .json_support import reject_duplicate_keys

SANDBOX_BASE_URL = "https://api-sandbox.upstox.com"
PLACE_ORDER_PATH = "/v3/order/place"
MODIFY_ORDER_PATH = "/v3/order/modify"
CANCEL_ORDER_PATH = "/v3/order/cancel"
KEYCHAIN_SERVICE = "NIRNAY_UPSTOX_SANDBOX_TOKEN"
KEYCHAIN_ACCOUNT = "nirnay-prime"
PRODUCTION_HOSTS = frozenset({"api.upstox.com", "api-hft.upstox.com"})
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
ORDER_ID_RE = re.compile(r"^[-a-zA-Z0-9]+$")
SAFE_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
INSTRUMENT_RE = re.compile(
    r"^(?:NSE_EQ|NSE_FO|NCD_FO|BSE_EQ|BSE_FO|BCD_FO|MCX_FO|"
    r"NSE_COM|NSE_INDEX|BSE_INDEX|MCX_INDEX)\|[\w ]+$"
)
PRODUCTS = frozenset({"I", "D", "MTF"})
VALIDITIES = frozenset({"DAY", "IOC"})
ORDER_TYPES = frozenset({"MARKET", "LIMIT", "SL", "SL-M"})
TRANSACTION_TYPES = frozenset({"BUY", "SELL"})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class SandboxError(RuntimeError):
    """Base class for adapter-authored, non-secret failures."""


class SandboxConfigError(SandboxError, ValueError):
    """Credential, payload or environment validation failed."""


class SandboxTransportError(SandboxError):
    """A sanitized transport or response-contract failure."""


@dataclass(frozen=True)
class SandboxResult:
    """A secret-free operation result suitable for CLI JSON output."""

    operation: str
    outcome: str
    order_ids: tuple[str, ...] = ()
    status_code: int = 0
    response_sha256: str | None = None
    error: str = ""
    method: str = ""
    url: str = ""
    payload: Mapping[str, object] = field(default_factory=dict)

    @property
    def order_id(self) -> str | None:
        return self.order_ids[0] if self.order_ids else None

    @property
    def raw_response_sha256(self) -> str | None:
        """Compatibility alias for the exact bounded response-body digest."""
        return self.response_sha256

    def to_dict(self) -> dict[str, object]:
        result = asdict(self)
        result["order_ids"] = list(self.order_ids)
        result["order_id"] = self.order_id
        result["payload"] = dict(self.payload)
        return result


def _validate_token(token: object) -> str:
    if not isinstance(token, str) or not token or len(token) > 8192:
        raise SandboxConfigError("Sandbox credential is missing or malformed")
    if token != token.strip() or any(char.isspace() for char in token):
        raise SandboxConfigError("Sandbox credential is missing or malformed")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in token):
        raise SandboxConfigError("Sandbox credential is malformed")
    return token


def load_sandbox_token(
    run=subprocess.run,
    platform: str = sys.platform,
) -> str:
    """Read only the dedicated Sandbox item from macOS Keychain."""
    if platform != "darwin":
        raise SandboxConfigError("Sandbox Keychain lookup requires macOS")
    command = [
        "security",
        "find-generic-password",
        "-a",
        KEYCHAIN_ACCOUNT,
        "-s",
        KEYCHAIN_SERVICE,
        "-w",
    ]
    try:
        result = run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.SubprocessError, OSError):
        raise SandboxConfigError(
            "Could not retrieve the Sandbox Keychain item"
        ) from None
    raw_token = getattr(result, "stdout", "")
    if not isinstance(raw_token, str):
        raise SandboxConfigError("Sandbox credential is missing or malformed")
    return _validate_token(raw_token.strip())


def _validate_base_url(value: object) -> str:
    if not isinstance(value, str) or value != SANDBOX_BASE_URL:
        if isinstance(value, str):
            host = urlsplit(value).hostname
            if host in PRODUCTION_HOSTS:
                raise SandboxConfigError("Production order hosts are forbidden")
        raise SandboxConfigError("Only the official Upstox Sandbox host is allowed")
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or parts.hostname != "api-sandbox.upstox.com"
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
        or parts.path
        or parts.query
        or parts.fragment
    ):
        raise SandboxConfigError("Invalid Sandbox base URL")
    return SANDBOX_BASE_URL


def _integer(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SandboxConfigError(f"Invalid {name}")
    if value > 2**31 - 1:
        raise SandboxConfigError(f"Invalid {name}")
    return value


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SandboxConfigError(f"Invalid {name}")
    try:
        result = float(value)
    except OverflowError:
        raise SandboxConfigError(f"Invalid {name}") from None
    if not math.isfinite(result) or result < 0:
        raise SandboxConfigError(f"Invalid {name}")
    return result


def _order_id(value: object) -> str:
    if (
        not isinstance(value, str)
        or not (1 <= len(value) <= 64)
        or ORDER_ID_RE.fullmatch(value) is None
    ):
        raise SandboxConfigError("Invalid order_id")
    return value


def _instrument_token(value: object) -> str:
    if not isinstance(value, str) or INSTRUMENT_RE.fullmatch(value) is None:
        raise SandboxConfigError("Invalid instrument_token")
    return value


def _choice(value: object, name: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise SandboxConfigError(f"Invalid {name}")
    return value


def _optional_bool(payload: Mapping[str, object], name: str, default: bool) -> bool:
    value = payload.get(name, default)
    if not isinstance(value, bool):
        raise SandboxConfigError(f"Invalid {name}")
    return value


def _market_protection(payload: Mapping[str, object]) -> int:
    value = _integer(payload.get("market_protection", -1), "market_protection", minimum=-1)
    if value == -1 or value == 0 or 1 <= value <= 25:
        return value
    raise SandboxConfigError("Invalid market_protection")


def _price_rules(payload: Mapping[str, object]) -> None:
    order_type = payload["order_type"]
    price = _number(payload["price"], "price")
    trigger = _number(payload["trigger_price"], "trigger_price")
    if order_type in {"MARKET", "SL-M"} and price != 0:
        raise SandboxConfigError("Market orders require price=0")
    if order_type in {"LIMIT", "SL"} and price <= 0:
        raise SandboxConfigError("Limit and stop-limit orders require positive price")
    if order_type in {"SL", "SL-M"} and trigger <= 0:
        raise SandboxConfigError("Stop-loss orders require positive trigger_price")
    if order_type in {"MARKET", "LIMIT"} and trigger != 0:
        raise SandboxConfigError("trigger_price is only valid for stop-loss orders")


def _exact_fields(payload: Mapping[str, object], required: set[str], optional: set[str]) -> None:
    if any(not isinstance(key, str) for key in payload):
        raise SandboxConfigError("Order payload field names must be strings")
    missing = required - set(payload)
    extras = set(payload) - required - optional
    if missing or extras:
        raise SandboxConfigError("Order payload has missing or unsupported fields")


def validate_place_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Validate and normalize the official Place Order V3 payload."""
    if not isinstance(payload, Mapping):
        raise SandboxConfigError("Order payload must be a JSON object")
    required = {
        "quantity",
        "product",
        "validity",
        "price",
        "instrument_token",
        "order_type",
        "transaction_type",
        "disclosed_quantity",
        "trigger_price",
    }
    optional = {"tag", "is_amo", "slice", "market_protection"}
    _exact_fields(payload, required, optional)
    quantity = _integer(payload["quantity"], "quantity", minimum=1)
    disclosed = _integer(payload["disclosed_quantity"], "disclosed_quantity")
    if disclosed > quantity:
        raise SandboxConfigError("disclosed_quantity cannot exceed quantity")
    result = dict(payload)
    result["quantity"] = quantity
    result["product"] = _choice(payload["product"], "product", PRODUCTS)
    result["validity"] = _choice(payload["validity"], "validity", VALIDITIES)
    result["instrument_token"] = _instrument_token(payload["instrument_token"])
    result["order_type"] = _choice(payload["order_type"], "order_type", ORDER_TYPES)
    result["transaction_type"] = _choice(
        payload["transaction_type"], "transaction_type", TRANSACTION_TYPES
    )
    result["disclosed_quantity"] = disclosed
    result["is_amo"] = _optional_bool(payload, "is_amo", False)
    result["slice"] = _optional_bool(payload, "slice", False)
    result["market_protection"] = _market_protection(payload)
    if "tag" in result and (
        not isinstance(result["tag"], str)
        or not (1 <= len(result["tag"]) <= 40)
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in result["tag"])
    ):
        raise SandboxConfigError("Invalid tag")
    _price_rules(result)
    return result


def validate_modify_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Validate and normalize the official Modify Order V3 payload."""
    if not isinstance(payload, Mapping):
        raise SandboxConfigError("Order payload must be a JSON object")
    required = {"order_id", "validity", "price", "order_type", "trigger_price"}
    optional = {"quantity", "disclosed_quantity", "market_protection"}
    _exact_fields(payload, required, optional)
    result = dict(payload)
    result["order_id"] = _order_id(payload["order_id"])
    result["validity"] = _choice(payload["validity"], "validity", VALIDITIES)
    result["order_type"] = _choice(payload["order_type"], "order_type", ORDER_TYPES)
    if "quantity" in result:
        result["quantity"] = _integer(result["quantity"], "quantity", minimum=1)
    if "disclosed_quantity" in result:
        result["disclosed_quantity"] = _integer(
            result["disclosed_quantity"], "disclosed_quantity"
        )
    if "quantity" in result and "disclosed_quantity" in result:
        if result["disclosed_quantity"] > result["quantity"]:
            raise SandboxConfigError("disclosed_quantity cannot exceed quantity")
    result["market_protection"] = _market_protection(result)
    _price_rules(result)
    return result


def _reject_json_constant(value: str) -> object:
    raise ValueError(f"non-finite JSON constant: {value}")


def _limit_json_depth(text: bytes | str, maximum: int = 64) -> None:
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        code = char if isinstance(char, int) else ord(char)
        if in_string:
            if escaped:
                escaped = False
            elif code == 92:  # backslash
                escaped = True
            elif code == 34:  # quote
                in_string = False
            continue
        if code == 34:
            in_string = True
        elif code in (91, 123):  # [ or {
            depth += 1
            if depth > maximum:
                raise ValueError("JSON nesting exceeds the configured limit")
        elif code in (93, 125):  # ] or }
            depth -= 1


def _strict_json(body: bytes) -> object:
    try:
        _limit_json_depth(body)
        return json.loads(
            body.decode("utf-8"),
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        raise SandboxTransportError("Provider response was not strict JSON") from None


def _safe_provider_code(payload: object) -> str:
    if not isinstance(payload, Mapping):
        return ""
    errors = payload.get("errors") or payload.get("error") or payload.get("data")
    if isinstance(errors, list) and len(errors) == 1:
        errors = errors[0]
    if not isinstance(errors, Mapping):
        return ""
    code = errors.get("errorCode") or errors.get("error_code") or errors.get("code")
    if isinstance(code, str) and SAFE_ERROR_CODE_RE.fullmatch(code):
        return code
    return ""


class UpstoxSandboxClient:
    """Bounded, isolated Sandbox order client with no implicit network activity."""

    def __init__(
        self,
        token: str | None,
        *,
        http_client: object | None = None,
        base_url: str = SANDBOX_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        self._base_url = _validate_base_url(base_url)
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds))
            or not 0 < timeout_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise SandboxConfigError("Invalid Sandbox timeout")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or not 1 <= max_response_bytes <= DEFAULT_MAX_RESPONSE_BYTES
        ):
            raise SandboxConfigError("Invalid Sandbox response-size bound")
        self._token = _validate_token(token) if token is not None else None
        self.timeout_seconds = float(timeout_seconds)
        self.max_response_bytes = max_response_bytes
        self._client = http_client or httpx.Client(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(self.timeout_seconds),
        )
        if getattr(self._client, "follow_redirects", False) is not False:
            raise SandboxConfigError("HTTP client must disable automatic redirects")
        self._closed = False
        self._order_ids: list[str] = []

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def order_ids(self) -> tuple[str, ...]:
        return tuple(self._order_ids)

    def close(self) -> None:
        if not self._closed:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()
            self._token = None
            self._closed = True

    def __enter__(self) -> UpstoxSandboxClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def validate_connectivity(self) -> dict[str, object]:
        """Validate local configuration only; never claim server connectivity."""
        return {
            "configuration": "VALID",
            "server_connectivity": "NOT_TESTED",
            "environment": "sandbox",
            "base_url": self.base_url,
            "https": True,
            "redirects": False,
            "production_hosts_forbidden": sorted(PRODUCTION_HOSTS),
            "credential": "PRESENT" if self._token else "NOT_LOADED_DRY_RUN",
            "operations": ["place", "modify", "cancel"],
            "execution_route": "NO_ROUTE",
        }

    def _headers(self, *, include_content_type: bool = True) -> dict[str, str]:
        if self._token is None:
            raise SandboxConfigError("Sandbox credential is required for network writes")
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Authorization": f"Bearer {self._token}",
        }
        if include_content_type:
            headers["Content-Type"] = "application/json"
        return headers

    def _request(
        self,
        operation: str,
        method: str,
        path: str,
        payload: Mapping[str, object],
    ) -> SandboxResult:
        if self._closed:
            raise SandboxTransportError("Sandbox client is closed")
        if path.split("?", 1)[0] not in {
            PLACE_ORDER_PATH,
            MODIFY_ORDER_PATH,
            CANCEL_ORDER_PATH,
        }:
            raise SandboxConfigError("Operation is outside the Sandbox V3 contract")
        url = _validate_base_url(self.base_url) + path
        content = (
            None
            if method == "DELETE"
            else json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        )
        try:
            if isinstance(self._client, httpx.Client):
                request = self._client.build_request(
                    method,
                    url,
                    headers=self._headers(include_content_type=method != "DELETE"),
                    content=content,
                    timeout=self.timeout_seconds,
                )
                streamed = self._client.send(
                    request, stream=True, follow_redirects=False
                )
                try:
                    encoding = streamed.headers.get("content-encoding", "").strip().lower()
                    if encoding and encoding != "identity":
                        return SandboxResult(
                            operation,
                            "ERROR",
                            status_code=streamed.status_code,
                            error="Non-identity response encoding is not accepted",
                            method=method,
                            url=url,
                            payload=payload,
                        )
                    declared = streamed.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > self.max_response_bytes:
                        body = b"x" * (self.max_response_bytes + 1)
                    else:
                        chunks = bytearray()
                        for chunk in streamed.iter_bytes(chunk_size=64 * 1024):
                            chunks.extend(chunk)
                            if len(chunks) > self.max_response_bytes:
                                break
                        body = bytes(chunks)
                    response = SimpleNamespace(
                        status_code=streamed.status_code,
                        headers=streamed.headers,
                        content=body,
                        history=streamed.history,
                        url=streamed.url,
                    )
                finally:
                    streamed.close()
            else:
                response = self._client.request(
                    method,
                    url,
                    headers=self._headers(include_content_type=method != "DELETE"),
                    content=content,
                    timeout=self.timeout_seconds,
                )
        except (httpx.TimeoutException, TimeoutError):
            return SandboxResult(
                operation,
                "UNKNOWN",
                error="Sandbox request timed out; broker acceptance is unknown",
                method=method,
                url=url,
                payload=payload,
            )
        except httpx.DecodingError:
            return SandboxResult(
                operation,
                "ERROR",
                error="Non-identity response encoding is not accepted",
                method=method,
                url=url,
                payload=payload,
            )
        except (httpx.RequestError, OSError):
            return SandboxResult(
                operation,
                "ERROR",
                error="Sandbox transport failed; details intentionally redacted",
                method=method,
                url=url,
                payload=payload,
            )
        status = getattr(response, "status_code", None)
        body = getattr(response, "content", None)
        history = getattr(response, "history", ())
        final_url = getattr(response, "url", None)
        if history or (final_url is not None and str(final_url) != url):
            return SandboxResult(
                operation,
                "ERROR",
                error="Redirected response rejected; no subsequent request was made",
                method=method,
                url=url,
                payload=payload,
            )
        if isinstance(status, bool) or not isinstance(status, int):
            raise SandboxTransportError("Invalid HTTP response status")
        if not isinstance(body, (bytes, bytearray)):
            raise SandboxTransportError("Invalid HTTP response body")
        body = bytes(body)
        if len(body) > self.max_response_bytes:
            return SandboxResult(
                operation,
                "ERROR",
                status_code=status,
                error="Sandbox response exceeded the configured size limit",
                method=method,
                url=url,
                payload=payload,
            )
        digest = hashlib.sha256(body).hexdigest() if body else None
        if self._token is not None and self._token.encode() in body:
            return SandboxResult(
                operation,
                "REJECTED" if status >= 300 else "ERROR",
                status_code=status,
                response_sha256=digest,
                error="Provider response unexpectedly contained credential material",
                method=method,
                url=url,
                payload=payload,
            )
        if status in REDIRECT_STATUSES or 300 <= status < 400:
            return SandboxResult(
                operation,
                "ERROR",
                status_code=status,
                response_sha256=digest,
                error="Redirect rejected; no second request was made",
                method=method,
                url=url,
                payload=payload,
            )
        parsed: object = None
        if body:
            try:
                parsed = _strict_json(body)
            except SandboxTransportError:
                return SandboxResult(
                    operation,
                    "ERROR",
                    status_code=status,
                    response_sha256=digest,
                    error="Provider response was not strict JSON",
                    method=method,
                    url=url,
                    payload=payload,
                )
        if not 200 <= status < 300:
            code = _safe_provider_code(parsed)
            return SandboxResult(
                operation,
                "REJECTED",
                status_code=status,
                response_sha256=digest,
                error=f"Provider rejected the request (HTTP {status})"
                + (f"; code {code}" if code else ""),
                method=method,
                url=url,
                payload=payload,
            )
        if isinstance(parsed, Mapping) and parsed.get("status") == "error":
            code = _safe_provider_code(parsed)
            return SandboxResult(
                operation,
                "REJECTED",
                status_code=status,
                response_sha256=digest,
                error="Provider rejected the request"
                + (f"; code {code}" if code else ""),
                method=method,
                url=url,
                payload=payload,
            )
        if not isinstance(parsed, Mapping) or parsed.get("status") != "success":
            return SandboxResult(
                operation,
                "ERROR",
                status_code=status,
                response_sha256=digest,
                error="Provider response failed the success-envelope contract",
                method=method,
                url=url,
                payload=payload,
            )
        data = parsed.get("data")
        if not isinstance(data, Mapping):
            return SandboxResult(
                operation,
                "ERROR",
                status_code=status,
                response_sha256=digest,
                error="Provider response is missing its data object",
                method=method,
                url=url,
                payload=payload,
            )
        try:
            if operation == "place":
                raw_ids = data.get("order_ids")
                if (
                    not isinstance(raw_ids, list)
                    or not raw_ids
                    or any(not isinstance(value, str) for value in raw_ids)
                ):
                    return SandboxResult(
                        operation,
                        "ERROR",
                        status_code=status,
                        response_sha256=digest,
                        error="Place response has invalid order_ids",
                        method=method,
                        url=url,
                        payload=payload,
                    )
                order_ids = tuple(_order_id(value) for value in raw_ids)
                if len(set(order_ids)) != len(order_ids):
                    return SandboxResult(
                        operation,
                        "ERROR",
                        status_code=status,
                        response_sha256=digest,
                        error="Place response contains duplicate order IDs",
                        method=method,
                        url=url,
                        payload=payload,
                    )
            else:
                response_order_id = _order_id(data.get("order_id"))
                if response_order_id != payload.get("order_id"):
                    return SandboxResult(
                        operation,
                        "ERROR",
                        status_code=status,
                        response_sha256=digest,
                        error="Provider response order ID does not match the request",
                        method=method,
                        url=url,
                        payload=payload,
                    )
                order_ids = (response_order_id,)
        except SandboxConfigError:
            return SandboxResult(
                operation,
                "ERROR",
                status_code=status,
                response_sha256=digest,
                error="Provider response has an invalid order ID",
                method=method,
                url=url,
                payload=payload,
            )
        for order_id in order_ids:
            if order_id not in self._order_ids:
                self._order_ids.append(order_id)
        return SandboxResult(
            operation,
            "SUCCESS",
            order_ids=order_ids,
            status_code=status,
            response_sha256=digest,
            method=method,
            url=url,
            payload=payload,
        )

    def place_order(
        self, payload: Mapping[str, object], *, confirm: bool = False
    ) -> SandboxResult:
        normalized = validate_place_payload(payload)
        if confirm is not True:
            return SandboxResult(
                "place", "DRY_RUN", method="POST", url=self.base_url + PLACE_ORDER_PATH,
                payload=normalized,
            )
        return self._request("place", "POST", PLACE_ORDER_PATH, normalized)

    def modify_order(
        self, payload: Mapping[str, object], *, confirm: bool = False
    ) -> SandboxResult:
        normalized = validate_modify_payload(payload)
        if confirm is not True:
            return SandboxResult(
                "modify", "DRY_RUN", order_ids=(normalized["order_id"],),
                method="PUT", url=self.base_url + MODIFY_ORDER_PATH, payload=normalized,
            )
        return self._request("modify", "PUT", MODIFY_ORDER_PATH, normalized)

    def cancel_order(self, order_id: str, *, confirm: bool = False) -> SandboxResult:
        normalized_id = _order_id(order_id)
        payload = {"order_id": normalized_id}
        path = CANCEL_ORDER_PATH + "?order_id=" + quote(normalized_id, safe="")
        if confirm is not True:
            return SandboxResult(
                "cancel", "DRY_RUN", order_ids=(normalized_id,), method="DELETE",
                url=self.base_url + path, payload=payload,
            )
        return self._request("cancel", "DELETE", path, payload)


def _json_argument(text: str) -> Mapping[str, object]:
    try:
        _limit_json_depth(text)
        value = json.loads(
            text,
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise SandboxConfigError("Order parameters must be strict JSON") from None
    if not isinstance(value, Mapping):
        raise SandboxConfigError("Order parameters must be a JSON object")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Isolated Upstox Sandbox V3 order testing; dry-run by default"
    )
    subparsers = parser.add_subparsers(dest="operation", required=True)
    subparsers.add_parser("validate", help="validate local config and Keychain credential")
    for name in ("place", "modify"):
        command = subparsers.add_parser(name)
        command.add_argument(
            "--params",
            required=True,
            help="complete order payload as a strict JSON object",
        )
        command.add_argument("--confirm-sandbox-order", action="store_true")
    cancel = subparsers.add_parser("cancel")
    cancel.add_argument("--order-id", required=True)
    cancel.add_argument("--confirm-sandbox-order", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        confirmed = bool(getattr(args, "confirm_sandbox_order", False))
        # Dry-run order operations do not read Keychain or create an HTTP client.
        token = load_sandbox_token() if args.operation == "validate" or confirmed else None
        client_kwargs: dict[str, object] = {}
        if token is not None or confirmed:
            client_kwargs["token"] = token
        else:
            client_kwargs["token"] = None
            # Avoid constructing a real HTTP client for a dry-run.
            class NoHttpClient:
                follow_redirects = False

                @staticmethod
                def request(*_: object, **__: object) -> object:
                    raise AssertionError("dry-run unexpectedly attempted HTTP")

            client_kwargs["http_client"] = NoHttpClient()
        with UpstoxSandboxClient(**client_kwargs) as client:
            if args.operation == "validate":
                result: object = client.validate_connectivity()
            elif args.operation == "place":
                result = client.place_order(
                    _json_argument(args.params), confirm=confirmed
                ).to_dict()
            elif args.operation == "modify":
                result = client.modify_order(
                    _json_argument(args.params), confirm=confirmed
                ).to_dict()
            else:
                result = client.cancel_order(
                    args.order_id, confirm=confirmed
                ).to_dict()
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        outcome = result.get("outcome", "VALID") if isinstance(result, dict) else "VALID"
        return 0 if outcome in {"DRY_RUN", "SUCCESS", "VALID"} else 2
    except SandboxError as exc:
        print(json.dumps({"outcome": "ERROR", "error": str(exc)}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
