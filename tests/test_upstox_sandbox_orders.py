"""Offline public-contract tests for ``scripts/upstox_sandbox_orders.py``.

Assumptions made by these tests (rather than by an implementation detail):

* Orders use the official sandbox-enabled V3 routes ``/v3/order/place`` (POST),
  ``/v3/order/modify`` (PUT), and ``/v3/order/cancel`` (DELETE, with an
  ``order_id`` query parameter), always on the exact sandbox HTTPS host.
* ``outcome`` is an upper-case string. A timeout is ``UNKNOWN`` because the
  broker may have accepted the order. Redirects, oversized bodies, and invalid
  success responses fail closed as ``ERROR``; explicit non-2xx provider
  rejections are ``REJECTED``. Local safety/configuration failures may raise
  ``ValueError`` or ``RuntimeError``, but must do so before issuing a request.
* ``raw_response_sha256`` hashes the exact, completely received response bytes.
  It is ``None`` when no safely bounded response body was received.
* ``order_id`` is a string and ``order_ids``/``client.order_ids`` are list-like
  collections in provider/observation order. Only successfully parsed IDs are
  tracked; dry runs and failed or ambiguous responses add nothing.
* Place responses use V3 ``data.order_ids``; modify and cancel responses use
  ``data.order_id``. Payload fixtures contain every normalized field so request
  JSON can be compared exactly without relying on optional-field defaults.
* The optional ``base_url`` constructor argument is used only to prove unsafe
  hosts are rejected. The normal public default remains the fixed sandbox URL.

All transports and credential commands are in-memory fakes. An autouse socket
guard provides a second line of defense: these tests must never use the network
or real credentials. CLI tests replace both credential loading and the client.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "quant_upstox_sandbox_orders", ROOT / "scripts" / "upstox_sandbox_orders.py"
)
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)

TOKEN = "unit-test-sandbox-token-NOT-A-CREDENTIAL"
PLACE_URL = "https://api-sandbox.upstox.com/v3/order/place"
MODIFY_URL = "https://api-sandbox.upstox.com/v3/order/modify"
CANCEL_URL = "https://api-sandbox.upstox.com/v3/order/cancel"
PLACE_PARAMS = {
    "quantity": 1,
    "product": "D",
    "validity": "DAY",
    "price": 0,
    "instrument_token": "NSE_EQ|INE000000000",
    "order_type": "MARKET",
    "transaction_type": "BUY",
    "disclosed_quantity": 0,
    "trigger_price": 0,
    "is_amo": False,
    "slice": False,
    "market_protection": -1,
}
MODIFY_PARAMS = {
    "order_id": "MODIFY-1",
    "quantity": 2,
    "validity": "DAY",
    "price": 101.5,
    "order_type": "LIMIT",
    "disclosed_quantity": 0,
    "trigger_price": 0,
    "market_protection": -1,
}


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch):
    """Fail immediately if implementation code bypasses the fake transport."""

    def blocked(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access is forbidden in sandbox order tests")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)


class FakeTransport:
    """Record requests and return queued responses without opening a socket."""

    follow_redirects = False

    def __init__(self, *responses: object) -> None:
        self.responses = list(responses)
        self.calls: list[SimpleNamespace] = []

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        content: bytes | str | None = None,
        timeout: float | None = None,
    ) -> object:
        self.calls.append(
            SimpleNamespace(
                method=method,
                url=url,
                headers=dict(headers or {}),
                content=content,
                timeout=timeout,
            )
        )
        if not self.responses:
            raise AssertionError("unexpected or retried HTTP request")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def _json_response(
    payload: object,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> SimpleNamespace:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return SimpleNamespace(
        status_code=status_code,
        headers=dict(headers or {}),
        content=body,
    )


def _raw_response(
    body: bytes,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        status_code=status_code,
        headers=dict(headers or {}),
        content=body,
    )


def _place_success(*order_ids: str) -> SimpleNamespace:
    ids = list(order_ids or ("PLACE-1",))
    return _json_response({"status": "success", "data": {"order_ids": ids}})


def _single_success(order_id: str) -> SimpleNamespace:
    return _json_response({"status": "success", "data": {"order_id": order_id}})


def _client(*responses: object, **kwargs: object) -> tuple[object, FakeTransport]:
    transport = FakeTransport(*responses)
    client = module.UpstoxSandboxClient(TOKEN, http_client=transport, **kwargs)
    return client, transport


def _decoded_content(call: SimpleNamespace) -> object:
    content = call.content
    if isinstance(content, bytes):
        content = content.decode("utf-8")
    assert isinstance(content, str)
    return json.loads(content)


def _assert_no_secret_outside_header(text: str) -> None:
    assert TOKEN not in text
    assert "provider-private-detail" not in text


# Credential loading


def test_keychain_command_is_exact_and_token_is_trimmed() -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run(*args: object, **kwargs: object) -> object:
        calls.append((args, dict(kwargs)))
        return SimpleNamespace(returncode=0, stdout=TOKEN + "\n", stderr="")

    assert module.KEYCHAIN_SERVICE == "NIRNAY_UPSTOX_SANDBOX_TOKEN"
    assert module.KEYCHAIN_ACCOUNT == "nirnay-prime"
    assert module.load_sandbox_token(run=fake_run, platform="darwin") == TOKEN

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (
        [
            "security",
            "find-generic-password",
            "-a",
            module.KEYCHAIN_ACCOUNT,
            "-s",
            module.KEYCHAIN_SERVICE,
            "-w",
        ],
    )
    assert kwargs.get("capture_output") is True
    assert kwargs.get("text") is True
    assert kwargs.get("check") is True
    assert kwargs.get("shell", False) is False
    if "timeout" in kwargs:
        assert isinstance(kwargs["timeout"], (int, float))
        assert kwargs["timeout"] > 0


def test_missing_keychain_item_fails_closed() -> None:
    def fake_run(*args: object, **kwargs: object) -> object:
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(44, args[0])
        return SimpleNamespace(returncode=44, stdout="", stderr="not found")

    with pytest.raises((subprocess.SubprocessError, RuntimeError, ValueError, OSError)):
        module.load_sandbox_token(run=fake_run, platform="darwin")


@pytest.mark.parametrize(
    "stdout",
    [None, "", " \n\t", "first-token\nsecond-token", "bad\x00token"],
)
def test_malformed_keychain_output_is_rejected(stdout: object) -> None:
    def fake_run(*args: object, **kwargs: object) -> object:
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    with pytest.raises((RuntimeError, ValueError, TypeError)):
        module.load_sandbox_token(run=fake_run, platform="darwin")


@pytest.mark.parametrize("platform", ["linux", "win32", "freebsd14", ""])
def test_keychain_is_only_used_on_darwin(platform: str) -> None:
    def unexpected_run(*args: object, **kwargs: object) -> object:
        raise AssertionError("credential command must not run off macOS")

    with pytest.raises((RuntimeError, ValueError)):
        module.load_sandbox_token(run=unexpected_run, platform=platform)


# Construction, endpoint, payload, and success parsing contracts


def test_constants_construction_and_connectivity_are_offline() -> None:
    assert module.SANDBOX_BASE_URL == "https://api-sandbox.upstox.com"
    client, transport = _client()
    assert transport.calls == []
    assert list(client.order_ids) == []
    assert TOKEN not in repr(client)

    connectivity = client.validate_connectivity()
    assert isinstance(connectivity, dict)
    assert connectivity
    assert connectivity.get("environment") == "sandbox"
    assert connectivity.get("server_connectivity") == "NOT_TESTED"
    assert TOKEN not in repr(connectivity)
    assert transport.calls == []


def test_place_order_posts_exact_payload_and_parses_response() -> None:
    response = _place_success("PLACE-SUCCESS-1")
    client, transport = _client(response, timeout_seconds=2.5)

    result = client.place_order(MappingProxyType(PLACE_PARAMS), confirm=True)

    assert result.outcome == "SUCCESS"
    assert result.order_id == "PLACE-SUCCESS-1"
    assert list(result.order_ids) == ["PLACE-SUCCESS-1"]
    assert result.status_code == 200
    assert result.raw_response_sha256 == hashlib.sha256(response.content).hexdigest()
    assert not result.error
    assert list(client.order_ids) == ["PLACE-SUCCESS-1"]

    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call.method.upper() == "POST"
    assert call.url == PLACE_URL
    assert call.timeout == 2.5
    assert call.headers["Authorization"] == f"Bearer {TOKEN}"
    assert call.headers["Accept"] == "application/json"
    assert call.headers["Content-Type"] == "application/json"
    assert _decoded_content(call) == PLACE_PARAMS
    assert TOKEN not in call.url
    assert TOKEN not in str(call.content)
    assert TOKEN not in repr(result)


def test_place_order_parses_and_tracks_multiple_order_ids() -> None:
    response = _place_success("PLACE-A", "PLACE-B", "PLACE-C")
    client, transport = _client(response)

    result = client.place_order(PLACE_PARAMS, confirm=True)

    assert result.outcome == "SUCCESS"
    assert list(result.order_ids) == ["PLACE-A", "PLACE-B", "PLACE-C"]
    assert list(client.order_ids) == ["PLACE-A", "PLACE-B", "PLACE-C"]
    assert result.status_code == 200
    assert result.raw_response_sha256 == hashlib.sha256(response.content).hexdigest()
    assert len(transport.calls) == 1


def test_modify_order_puts_payload_and_tracks_order_id() -> None:
    response = _single_success("MODIFY-1")
    client, transport = _client(response)

    result = client.modify_order(MODIFY_PARAMS, confirm=True)

    assert result.outcome == "SUCCESS"
    assert result.order_id == "MODIFY-1"
    assert list(result.order_ids) == ["MODIFY-1"]
    assert list(client.order_ids) == ["MODIFY-1"]
    assert result.raw_response_sha256 == hashlib.sha256(response.content).hexdigest()
    call = transport.calls[0]
    assert call.method.upper() == "PUT"
    assert call.url == MODIFY_URL
    assert call.headers["Authorization"] == f"Bearer {TOKEN}"
    assert _decoded_content(call) == MODIFY_PARAMS


def test_cancel_order_uses_delete_query_and_tracks_order_id() -> None:
    response = _single_success("CANCEL-1")
    client, transport = _client(response)

    result = client.cancel_order("CANCEL-1", confirm=True)

    assert result.outcome == "SUCCESS"
    assert result.order_id == "CANCEL-1"
    assert list(result.order_ids) == ["CANCEL-1"]
    assert list(client.order_ids) == ["CANCEL-1"]
    assert result.raw_response_sha256 == hashlib.sha256(response.content).hexdigest()
    call = transport.calls[0]
    assert call.method.upper() == "DELETE"
    assert call.url == CANCEL_URL + "?order_id=CANCEL-1"
    assert call.headers["Authorization"] == f"Bearer {TOKEN}"
    assert call.content in (None, "", b"")


def test_order_id_tracking_covers_each_successful_operation_in_order() -> None:
    client, transport = _client(
        _place_success("TRACK-PLACE"),
        _single_success("TRACK-MODIFY"),
        _single_success("TRACK-CANCEL"),
    )

    client.place_order(PLACE_PARAMS, confirm=True)
    client.modify_order(
        dict(MODIFY_PARAMS, order_id="TRACK-MODIFY"),
        confirm=True,
    )
    client.cancel_order("TRACK-CANCEL", confirm=True)

    assert list(client.order_ids) == ["TRACK-PLACE", "TRACK-MODIFY", "TRACK-CANCEL"]
    assert len(transport.calls) == 3


# Confirmation and local safety


@pytest.mark.parametrize(
    ("method_name", "argument"),
    [
        ("place_order", PLACE_PARAMS),
        ("modify_order", MODIFY_PARAMS),
        ("cancel_order", "DRY-CANCEL"),
    ],
)
def test_default_is_dry_run_and_makes_no_transport_call(
    method_name: str, argument: object
) -> None:
    client, transport = _client()
    operation = getattr(client, method_name)

    result = operation(argument)

    assert result.outcome == "DRY_RUN"
    assert result.status_code in (None, 0)
    assert result.raw_response_sha256 is None
    assert list(client.order_ids) == []
    assert transport.calls == []


@pytest.mark.parametrize(
    "unsafe_base_url",
    [
        "https://api.upstox.com",
        "https://api-hft.upstox.com",
        "https://api.upstox.com/v3",
        "http://api-sandbox.upstox.com",
        "https://api-sandbox.upstox.com.evil.invalid",
        "https://user@api-sandbox.upstox.com",
        "https://api-sandbox.upstox.com/unexpected-path",
    ],
)
def test_non_sandbox_or_production_base_url_is_rejected_before_transport(
    unsafe_base_url: str,
) -> None:
    transport = FakeTransport(_place_success("MUST-NOT-EXIST"))

    with pytest.raises((ValueError, RuntimeError)) as error:
        module.UpstoxSandboxClient(
            TOKEN,
            http_client=transport,
            base_url=unsafe_base_url,
        )

    assert str(error.value)
    assert transport.calls == []


def test_cancel_order_id_cannot_change_request_host() -> None:
    order_id = "https://api.upstox.com/steal?x=1&order_id=other#fragment"
    client, transport = _client(_single_success(order_id))
    with pytest.raises((ValueError, RuntimeError)):
        client.cancel_order(order_id, confirm=True)
    assert transport.calls == []


# Ambiguous responses and bounded failure behavior


def test_timeout_is_unknown_with_exactly_one_call_and_no_retry() -> None:
    secret_timeout_message = f"provider-private-detail {TOKEN}"
    client, transport = _client(TimeoutError(secret_timeout_message))

    result = client.place_order(PLACE_PARAMS, confirm=True)

    assert result.outcome == "UNKNOWN"
    assert result.status_code in (None, 0)
    assert result.raw_response_sha256 is None
    assert result.error
    _assert_no_secret_outside_header(str(result.error))
    _assert_no_secret_outside_header(repr(result))
    assert len(transport.calls) == 1
    assert list(client.order_ids) == []


def test_oversized_success_body_is_not_accepted_or_retried() -> None:
    response = _json_response(
        {
            "status": "success",
            "data": {"order_ids": ["OVERSIZED-MUST-NOT-BE-TRACKED"]},
            "padding": "x" * 1100,
        }
    )
    assert len(response.content) > 1024
    client, transport = _client(response, max_response_bytes=1024)

    result = client.place_order(PLACE_PARAMS, confirm=True)

    assert result.outcome == "ERROR"
    assert result.status_code == 200
    assert result.raw_response_sha256 is None
    assert result.error
    assert TOKEN not in str(result.error)
    assert len(transport.calls) == 1
    assert list(client.order_ids) == []


@pytest.mark.parametrize(
    "body",
    [
        b'{"status":"success","data":',
        b'{"status":"success","status":"error","data":{"order_ids":["DUP"]}}',
        (
            b'{"status":"success","data":{"order_ids":["first"],'
            b'"order_ids":["second"]}}'
        ),
        b'{"status":"success","data":{"order_ids":["TRAILING"]}} trailing',
        b'["not", "an", "object"]',
    ],
)
def test_malformed_or_duplicate_json_is_an_error_not_success(body: bytes) -> None:
    response = _raw_response(body)
    client, transport = _client(response)

    result = client.place_order(PLACE_PARAMS, confirm=True)

    assert result.outcome == "ERROR"
    assert result.status_code == 200
    assert result.raw_response_sha256 == hashlib.sha256(body).hexdigest()
    assert result.error
    assert len(transport.calls) == 1
    assert list(client.order_ids) == []


def test_success_without_any_order_id_is_an_error_result() -> None:
    response = _json_response({"status": "success", "data": {}})
    client, transport = _client(response)

    result = client.place_order(PLACE_PARAMS, confirm=True)

    assert result.outcome == "ERROR"
    assert result.raw_response_sha256 == hashlib.sha256(response.content).hexdigest()
    assert result.error
    assert len(transport.calls) == 1
    assert list(client.order_ids) == []


@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
def test_redirect_is_never_followed_even_to_production(status_code: int) -> None:
    body = b'{"status":"success","data":{"order_ids":["REDIRECTED"]}}'
    response = _raw_response(
        body,
        status_code=status_code,
        headers={"Location": "https://api.upstox.com/v3/order/place"},
    )
    client, transport = _client(response)

    result = client.place_order(PLACE_PARAMS, confirm=True)

    assert result.outcome == "ERROR"
    assert result.status_code == status_code
    assert result.raw_response_sha256 == hashlib.sha256(body).hexdigest()
    assert result.error
    assert len(transport.calls) == 1
    assert transport.calls[0].url == PLACE_URL
    assert list(client.order_ids) == []


@pytest.mark.parametrize("status_code", [400, 401, 422, 429, 500])
def test_provider_errors_are_rejected_and_sanitized(status_code: int) -> None:
    body = json.dumps(
        {
            "status": "error",
            "errors": {
                "errorCode": "UDAPI-TEST",
                "message": "provider-private-detail; credential=redacted",
            },
        },
        separators=(",", ":"),
    ).encode("utf-8")
    response = _raw_response(body, status_code=status_code)
    client, transport = _client(response)

    result = client.place_order(PLACE_PARAMS, confirm=True)

    assert result.outcome == "REJECTED"
    assert result.status_code == status_code
    assert result.raw_response_sha256 == hashlib.sha256(body).hexdigest()
    assert result.error
    _assert_no_secret_outside_header(str(result.error))
    _assert_no_secret_outside_header(repr(result))
    assert len(transport.calls) == 1
    assert transport.calls[0].url.startswith("https://api-sandbox.upstox.com/")
    assert list(client.order_ids) == []


# CLI opt-in behavior, with both credentials and client replaced by fakes


class FakeCLIClient:
    """Capture CLI confirmation without constructing an HTTP client."""

    instances: list[FakeCLIClient] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.confirm: object = None
        self.params: object = None
        type(self).instances.append(self)

    def __enter__(self) -> FakeCLIClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def place_order(self, params: object, *, confirm: bool = False) -> object:
        self.params = params
        self.confirm = confirm
        outcome = "SUCCESS" if confirm else "DRY_RUN"
        return SimpleNamespace(
            to_dict=lambda: {"outcome": outcome, "order_ids": [], "error": ""}
        )


def test_cli_defaults_to_dry_run_without_reading_keychain(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    FakeCLIClient.instances = []
    monkeypatch.setattr(module, "UpstoxSandboxClient", FakeCLIClient)

    def unexpected_token_load() -> str:
        raise AssertionError("default CLI dry-run read a real credential")

    monkeypatch.setattr(module, "load_sandbox_token", unexpected_token_load)

    exit_code = module.main(["place", "--params", json.dumps(PLACE_PARAMS)])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "DRY_RUN"
    assert len(FakeCLIClient.instances) == 1
    client = FakeCLIClient.instances[0]
    assert client.kwargs["token"] is None
    assert client.confirm is False
    assert client.params == PLACE_PARAMS


def test_cli_explicit_confirmation_flag_opts_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    FakeCLIClient.instances = []
    monkeypatch.setattr(module, "UpstoxSandboxClient", FakeCLIClient)
    token_loads: list[bool] = []

    def fake_token_load() -> str:
        token_loads.append(True)
        return TOKEN

    monkeypatch.setattr(module, "load_sandbox_token", fake_token_load)

    exit_code = module.main(
        [
            "place",
            "--params",
            json.dumps(PLACE_PARAMS),
            "--confirm-sandbox-order",
        ]
    )

    assert exit_code == 0
    output = capsys.readouterr().out
    assert json.loads(output)["outcome"] == "SUCCESS"
    assert TOKEN not in output
    assert token_loads == [True]
    assert len(FakeCLIClient.instances) == 1
    client = FakeCLIClient.instances[0]
    assert client.kwargs["token"] == TOKEN
    assert client.confirm is True
    assert client.params == PLACE_PARAMS


@pytest.mark.parametrize(
    "payload",
    [
        {},
        dict(PLACE_PARAMS, quantity=0),
        dict(PLACE_PARAMS, quantity=True),
        dict(PLACE_PARAMS, product="X"),
        dict(PLACE_PARAMS, order_type="LIMIT"),
        dict(PLACE_PARAMS, price=1),
        dict(PLACE_PARAMS, order_type="SL", trigger_price=0),
        dict(PLACE_PARAMS, disclosed_quantity=2),
        dict(PLACE_PARAMS, instrument_token="https://api.upstox.com"),
        dict(PLACE_PARAMS, unexpected="field"),
        dict(PLACE_PARAMS, tag="x" * 41),
    ],
)
def test_invalid_place_payload_is_rejected_before_transport(payload: dict) -> None:
    client, transport = _client()
    with pytest.raises((ValueError, RuntimeError)):
        client.place_order(payload, confirm=True)
    assert transport.calls == []


@pytest.mark.parametrize(
    "payload",
    [
        {},
        dict(MODIFY_PARAMS, order_id="bad id"),
        dict(MODIFY_PARAMS, quantity=0),
        dict(MODIFY_PARAMS, order_type="LIMIT", price=0),
        dict(MODIFY_PARAMS, order_type="SL", trigger_price=0),
        dict(MODIFY_PARAMS, disclosed_quantity=3),
        dict(MODIFY_PARAMS, market_protection=26),
        dict(MODIFY_PARAMS, price=float("nan")),
        dict(MODIFY_PARAMS, transaction_type="SELL"),
    ],
)
def test_invalid_modify_payload_is_rejected_before_transport(payload: dict) -> None:
    client, transport = _client()
    with pytest.raises((ValueError, RuntimeError)):
        client.modify_order(payload, confirm=True)
    assert transport.calls == []


@pytest.mark.parametrize(
    "order_id", ["", "bad id", "bad/id", "x" * 65, " whitespace ", 42, None]
)
def test_invalid_cancel_id_is_rejected_before_transport(order_id: object) -> None:
    client, transport = _client()
    with pytest.raises((ValueError, RuntimeError)):
        client.cancel_order(order_id, confirm=True)
    assert transport.calls == []


@pytest.mark.parametrize(
    "host",
    [
        "https://api-hft.upstox.com",
        "https://example.invalid",
        "http://127.0.0.1:8000",
        "https://127.0.0.1:8000",
        "https://[::1]:8000",
    ],
)
def test_arbitrary_and_loopback_hosts_are_rejected(host: str) -> None:
    transport = FakeTransport()
    with pytest.raises((ValueError, RuntimeError)):
        module.UpstoxSandboxClient(TOKEN, http_client=transport, base_url=host)
    assert transport.calls == []


def test_injected_client_with_redirects_enabled_is_rejected() -> None:
    import httpx

    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200)),
        follow_redirects=True,
        trust_env=False,
    )
    with pytest.raises((ValueError, RuntimeError)):
        module.UpstoxSandboxClient(TOKEN, http_client=client)
    client.close()


def test_real_httpx_redirected_final_url_is_rejected_without_second_request() -> None:
    import httpx

    calls = []

    class RedirectedClient(httpx.Client):
        def send(self, request: httpx.Request, **kwargs: object) -> httpx.Response:
            calls.append(request)
            assert kwargs.get("follow_redirects") is False
            return httpx.Response(
                200,
                json={"status": "success", "data": {"order_ids": ["REDIRECT-1"]}},
                history=[
                    httpx.Response(
                        302,
                        headers={"Location": "https://api.upstox.com"},
                    )
                ],
                request=httpx.Request("POST", "https://api.upstox.com/v3/order/place"),
            )

    client = module.UpstoxSandboxClient(
        TOKEN,
        http_client=RedirectedClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200)),
            follow_redirects=False,
            trust_env=False,
        ),
    )
    result = client.place_order(PLACE_PARAMS, confirm=True)
    assert result.outcome == "ERROR"
    assert len(calls) == 1
    assert calls[0].url.host == "api-sandbox.upstox.com"
    assert result.order_ids == ()
    client.close()


@pytest.mark.parametrize("token", ["", "   ", "bad token", "bad\x00token", 42, None])
def test_malformed_client_token_cannot_reach_transport(token: object) -> None:
    transport = FakeTransport()
    if token is not None:
        with pytest.raises((ValueError, RuntimeError)):
            module.UpstoxSandboxClient(token, http_client=transport)
        return
    client = module.UpstoxSandboxClient(None, http_client=transport)
    with pytest.raises((ValueError, RuntimeError)):
        client.place_order(PLACE_PARAMS, confirm=True)
    assert transport.calls == []


def test_cli_missing_keychain_is_sanitized(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def missing() -> str:
        raise module.SandboxConfigError("Could not retrieve the Sandbox Keychain item")

    monkeypatch.setattr(module, "load_sandbox_token", missing)
    rc = module.main(
        ["place", "--params", json.dumps(PLACE_PARAMS), "--confirm-sandbox-order"]
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "Could not retrieve" in captured.out
    assert "Traceback" not in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("confirmation", [1, "true", "yes", object()])
def test_truthy_non_boolean_confirmation_remains_dry_run(confirmation: object) -> None:
    client, transport = _client()
    assert client.place_order(PLACE_PARAMS, confirm=confirmation).outcome == "DRY_RUN"
    assert client.modify_order(MODIFY_PARAMS, confirm=confirmation).outcome == "DRY_RUN"
    assert client.cancel_order("DRY-1", confirm=confirmation).outcome == "DRY_RUN"
    assert transport.calls == []


@pytest.mark.parametrize("operation", ["modify", "cancel"])
def test_modify_and_cancel_timeouts_are_unknown_without_retry(operation: str) -> None:
    import httpx

    client, transport = _client(httpx.TimeoutException("secret timeout"))
    if operation == "modify":
        result = client.modify_order(MODIFY_PARAMS, confirm=True)
    else:
        result = client.cancel_order("CANCEL-TIMEOUT", confirm=True)
    assert result.outcome == "UNKNOWN"
    assert "unknown" in result.error.lower()
    assert len(transport.calls) == 1
    assert client.order_ids == ()


@pytest.mark.parametrize("operation", ["modify", "cancel"])
def test_modify_and_cancel_reject_malformed_success_and_provider_failure(
    operation: str,
) -> None:
    malformed = _raw_response(b'{"status":"success","data":')
    client, transport = _client(malformed)
    if operation == "modify":
        result = client.modify_order(MODIFY_PARAMS, confirm=True)
    else:
        result = client.cancel_order("CANCEL-ERROR", confirm=True)
    assert result.outcome == "ERROR"
    assert result.order_ids == ()
    assert len(transport.calls) == 1

    rejected = _json_response(
        {"status": "error", "errors": [{"error_code": "UDAPI-TEST"}]},
        status_code=400,
    )
    client, transport = _client(rejected)
    if operation == "modify":
        result = client.modify_order(MODIFY_PARAMS, confirm=True)
    else:
        result = client.cancel_order("CANCEL-ERROR", confirm=True)
    assert result.outcome == "REJECTED"
    assert result.order_ids == ()
    assert len(transport.calls) == 1


def test_cli_modify_and_cancel_dry_run_do_not_read_keychain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        module,
        "load_sandbox_token",
        lambda: (_ for _ in ()).throw(AssertionError("unexpected credential access")),
    )
    assert module.main(["modify", "--params", json.dumps(MODIFY_PARAMS)]) == 0
    assert module.main(["cancel", "--order-id", "DRY-1"]) == 0


def test_cli_modify_and_cancel_forward_explicit_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, bool]] = []

    class DummyClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> DummyClient:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def modify_order(self, payload: dict, *, confirm: bool) -> object:
            seen.append(("modify", confirm))
            return module.SandboxResult("modify", "SUCCESS", order_ids=("MODIFY-CLI",))

        def cancel_order(self, order_id: str, *, confirm: bool) -> object:
            seen.append(("cancel", confirm))
            return module.SandboxResult("cancel", "SUCCESS", order_ids=("CANCEL-CLI",))

    monkeypatch.setattr(module, "load_sandbox_token", lambda: TOKEN)
    monkeypatch.setattr(module, "UpstoxSandboxClient", DummyClient)
    assert module.main(
        ["modify", "--params", json.dumps(MODIFY_PARAMS), "--confirm-sandbox-order"]
    ) == 0
    assert module.main(
        ["cancel", "--order-id", "CANCEL-CLI", "--confirm-sandbox-order"]
    ) == 0
    assert seen == [("modify", True), ("cancel", True)]


def test_cli_transport_error_never_leaks_secret_exception(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    class FailingClient:
        follow_redirects = False

        @staticmethod
        def request(*_: object, **__: object) -> object:
            raise OSError(f"provider-private-detail {TOKEN}")

    monkeypatch.setattr(module, "load_sandbox_token", lambda: TOKEN)
    real_client = module.UpstoxSandboxClient
    monkeypatch.setattr(
        module,
        "UpstoxSandboxClient",
        lambda **kwargs: real_client(kwargs["token"], http_client=FailingClient()),
    )
    rc = module.main(
        ["place", "--params", json.dumps(PLACE_PARAMS), "--confirm-sandbox-order"]
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert TOKEN not in captured.out
    assert "provider-private-detail" not in captured.out
    assert "redacted" in captured.out
    assert captured.err == ""


def test_module_import_constructs_no_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_client(*_: object, **__: object) -> object:
        raise AssertionError("module import constructed an HTTP client")

    monkeypatch.setattr(module.httpx, "Client", unexpected_client)
    spec = importlib.util.spec_from_file_location(
        "sandbox_import_guard", ROOT / "scripts" / "upstox_sandbox_orders.py"
    )
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = fresh
    spec.loader.exec_module(fresh)


def test_host_cannot_be_mutated_to_production_after_construction() -> None:
    client, transport = _client()
    with pytest.raises(AttributeError):
        client.base_url = "https://api.upstox.com"
    client._base_url = "https://api.upstox.com"
    with pytest.raises((ValueError, RuntimeError)):
        client.place_order(PLACE_PARAMS, confirm=True)
    assert transport.calls == []


def test_non_identity_response_encoding_is_rejected() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            content=b"not-read-by-the-adapter",
        )

    client = module.UpstoxSandboxClient(
        TOKEN,
        http_client=httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            trust_env=False,
        ),
    )
    result = client.place_order(PLACE_PARAMS, confirm=True)
    assert result.outcome == "ERROR"
    assert "encoding" in result.error
    assert result.order_ids == ()
    client.close()


@pytest.mark.parametrize("operation", ["modify", "cancel"])
def test_response_order_id_must_match_request(operation: str) -> None:
    response = _single_success("DIFFERENT-ORDER")
    client, transport = _client(response)
    if operation == "modify":
        result = client.modify_order(MODIFY_PARAMS, confirm=True)
    else:
        result = client.cancel_order("CANCEL-EXPECTED", confirm=True)
    assert result.outcome == "ERROR"
    assert result.order_ids == ()
    assert client.order_ids == ()


@pytest.mark.parametrize(
    "body",
    [
        b'{"status":"success","data":{"order_ids":["FINITE"]},"metadata":NaN}',
        b'{"status":"success","data":{"order_ids":["FINITE"]},"metadata":Infinity}',
        (b'{"status":"success","data":{"order_ids":["FINITE"]},"metadata":'
         + b'[' * 2000 + b']' * 2000 + b'}'),
    ],
)
def test_non_finite_and_deep_json_are_rejected(body: bytes) -> None:
    client, transport = _client(_raw_response(body))
    result = client.place_order(PLACE_PARAMS, confirm=True)
    assert result.outcome == "ERROR"
    assert result.order_ids == ()


def test_huge_numeric_input_and_deep_cli_json_fail_safely(
    capsys: pytest.CaptureFixture,
) -> None:
    client, transport = _client()
    with pytest.raises((ValueError, RuntimeError)):
        client.place_order(dict(PLACE_PARAMS, price=10**10000), confirm=True)
    assert transport.calls == []

    rc = module.main(
        ["place", "--params", '{"quantity":1,"price":' + "9" * 10000 + "}"]
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "Traceback" not in captured.out
    assert "strict JSON" in captured.out or "missing or unsupported" in captured.out


def test_cancel_dry_run_url_matches_confirmed_endpoint() -> None:
    client, transport = _client(_single_success("CANCEL-URL"))
    dry = client.cancel_order("CANCEL-URL")
    confirmed = client.cancel_order("CANCEL-URL", confirm=True)
    assert dry.url == confirmed.url
    assert dry.url.endswith("?order_id=CANCEL-URL")
    assert transport.calls[0].content is None
    assert "Content-Type" not in transport.calls[0].headers


def test_real_httpx_client_success_and_response_limit() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api-sandbox.upstox.com"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            json={"status": "success", "data": {"order_ids": ["HTTPX-1"]}},
        )

    client = module.UpstoxSandboxClient(
        TOKEN,
        http_client=httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            trust_env=False,
        ),
    )
    result = client.place_order(PLACE_PARAMS, confirm=True)
    assert result.outcome == "SUCCESS"
    assert result.order_ids == ("HTTPX-1",)
    client.close()

    def oversized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 128)

    client = module.UpstoxSandboxClient(
        TOKEN,
        http_client=httpx.Client(
            transport=httpx.MockTransport(oversized),
            follow_redirects=False,
            trust_env=False,
        ),
        max_response_bytes=32,
    )
    result = client.place_order(PLACE_PARAMS, confirm=True)
    assert result.outcome == "ERROR"
    assert "size limit" in result.error
    client.close()


def test_cli_validate_returns_success_without_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(module, "load_sandbox_token", lambda: TOKEN)
    assert module.main(["validate"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["configuration"] == "VALID"
    assert output["credential"] == "PRESENT"
    assert output["server_connectivity"] == "NOT_TESTED"
    assert output["execution_route"] == "NO_ROUTE"
