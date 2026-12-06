from __future__ import annotations

import copy
import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from nirnay.instrument_identity import (
    RegistryRecord,
    RegistryRevision,
    canonical_json,
    identity_definition_digest,
    sha256_hex,
)
from nirnay.research.quantlab.broker_rate_limit import (
    RateLimitError,
    SQLiteAccountRateLimiter,
)
from nirnay.research.quantlab.live_auth import (
    VERIFIED_AUTHORIZATION_CAPABILITY,
    AuthorizationUseLedger,
    VerifiedAuthorization,
)
from nirnay.research.quantlab.oms import BrokerOrderIntent
from nirnay.research.quantlab.upstox_execution import (
    AmbiguousBrokerOutcome,
    DefinitiveBrokerRejection,
    NetworkEgressEvidence,
    PreflightDenied,
    RateLimit,
    ReconciliationError,
    RegistryInstrumentResolver,
    RollingWindowRateLimiter,
    TradingSessionEvidence,
    UpstoxExecutionClient,
    UpstoxReadError,
    VerifiedInstrumentResolution,
    upstox_order_contract_sha256,
)

TEST_TOKEN = "offline-unit-test-token"
MARKET_DATE = date(2026, 12, 4)
KNOWN_AT_NS = 1_800_000_000_000_000_000
SOURCE_IP = "203.0.113.10"
NOW_NS = KNOWN_AT_NS
ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = "/v2/user/profile"
KILL_SWITCH_PATH = "/v2/user/kill-switch"
IP_PATH = "/v2/user/ip"
MARKET_PATH = "/v2/market/status/NSE"
PLACE_PATH = "/v3/order/place"
CANCEL_PATH = "/v3/order/cancel"


def json_response(data, *, status=200, envelope="success", headers=None):
    payload = {"status": envelope, "data": data} if envelope == "success" else data
    return httpx.Response(
        status,
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )


def raw_response(content, *, status=200, content_type="application/json", headers=None):
    raw = content if isinstance(content, bytes) else content.encode()
    return httpx.Response(
        status,
        content=raw,
        headers={"Content-Type": content_type, **(headers or {})},
    )


def error_response(status, *, message="provider detail must not be copied"):
    return json_response(
        {
            "status": "error",
            "errors": [{"errorCode": "UDAPI_TEST", "message": message}],
        },
        status=status,
        envelope="error",
    )


def profile_data():
    return {
        "user_id": "offline-user",
        "is_active": True,
        "exchanges": ["NSE"],
        "products": ["CNC", "MIS"],
        "order_types": ["MARKET", "LIMIT"],
    }


def market_data():
    return {
        "exchange": "NSE",
        "status": "NORMAL_OPEN",
        "last_updated": 1_705_549_500_000,
        "cas_eligible_status": {
            "status": "CTS_CLOSE",
            "last_updated": 1_705_570_500_000,
        },
    }


def kill_switch_data(enabled=False, segment_status="ACTIVE"):
    return [
        {"segment": "NSE_FO", "segment_status": "ACTIVE", "kill_switch_enabled": True},
        {
            "segment": "NSE_EQ",
            "segment_status": segment_status,
            "kill_switch_enabled": enabled,
        },
    ]


def ip_data():
    return {"primary_ip": SOURCE_IP, "secondary_ip": "203.0.113.11"}


def order_data(**changes):
    record = {
        "order_id": "broker-1",
        "status": "open",
        "quantity": 10,
        "filled_quantity": 0,
        "pending_quantity": 10,
        "cancelled_quantity": 0,
        "average_price": 0,
        "price": 101,
        "trigger_price": 0,
        "instrument_token": "TEST_KEY",
        "transaction_type": "BUY",
        "order_type": "LIMIT",
        "product": "D",
        "validity": "DAY",
        "tag": "client-1",
        "exchange": "NSE",
        "exchange_order_id": "EXCHANGE-1",
        "order_timestamp": "2026-12-04 09:15:00",
        "exchange_timestamp": "2026-12-04 09:15:01",
        "is_amo": False,
        "trading_symbol": "TEST",
        "tradingsymbol": "TEST",
    }
    record.update(changes)
    return record


def trade_data(trade_id="trade-1", **changes):
    record = {
        "trade_id": trade_id,
        "order_id": "broker-1",
        "quantity": 2,
        "average_price": 100.1,
        "transaction_type": "BUY",
        "instrument_token": "TEST_KEY",
        "exchange_timestamp": "04-Dec-2026 10:00:00",
        "exchange": "NSE",
        "exchange_order_id": "EXCHANGE-1",
        "product": "D",
        "order_type": "LIMIT",
        "order_timestamp": "2026-12-04 09:15:00",
        "trading_symbol": "TEST",
        "tradingsymbol": "TEST",
    }
    record.update(changes)
    return record


def intent(**changes):
    values = {
        "client_order_id": "client-1",
        "strategy_id": "offline.strategy.v1",
        "instrument_id": "NSE-CASH-14cfc95d85251914eae612536c350312",
        "venue": "NSE",
        "side": "buy",
        "order_type": "limit",
        "product": "D",
        "quantity": 10,
        "limit_price": Decimal("123.45"),
        "time_in_force": "day",
    }
    values.update(changes)
    return BrokerOrderIntent(**values)


def registry_revision(*, tick_size="0.05", lot_size="1"):
    fixture = json.loads(
        (ROOT / "contracts/fixtures/instrument-registry-revision.json").read_text()
    )
    rows = copy.deepcopy(fixture["revision"]["records"])
    definition = next(row for row in rows if row["record_kind"] == "INSTRUMENT_DEFINITION")
    fields = {
        **definition["payload"]["fields"],
        "tick_size": tick_size,
        "lot_size": lot_size,
    }
    definition["payload"]["fields"] = fields
    definition["payload"]["identity_definition_digest"] = identity_definition_digest(
        "CASH_EQUITY", "NSE", "NSE_EQ", fields
    )
    definition["payload_digest"] = sha256_hex(canonical_json(definition["payload"]))
    unsigned = {
        "identity_contract_digest": fixture["revision"]["identity_contract_digest"],
        "records": rows,
        "registry_version": fixture["revision"]["registry_version"],
        "resolver_algorithm_version": fixture["revision"]["resolver_algorithm_version"],
    }
    return RegistryRevision(
        records=tuple(RegistryRecord(**row) for row in rows),
        identity_contract_digest=fixture["revision"]["identity_contract_digest"],
        registry_revision_digest=sha256_hex(canonical_json(unsigned)),
        resolver_algorithm_version=fixture["revision"]["resolver_algorithm_version"],
        registry_version=fixture["revision"]["registry_version"],
    )


def valid_resolution(resolver=None):
    resolver = resolver or RegistryInstrumentResolver(registry_revision())
    return resolver.resolve(
        intent().instrument_id, market_date=MARKET_DATE, known_at_ns=KNOWN_AT_NS
    )


class FakeEgressAuthority:
    def __init__(self, source_ip=SOURCE_IP):
        self.source_ip = source_ip

    def current_evidence(self, *, now_ns):
        return NetworkEgressEvidence(
            source_ip=self.source_ip,
            evidence_id="offline-egress-evidence",
            observed_at_ns=now_ns - 1_000,
            expires_at_ns=now_ns + 60_000_000_000,
        )


class FakeSessionAuthority:
    def __init__(self, market_date=MARKET_DATE, status="NORMAL_OPEN"):
        self.market_date = market_date
        self.status = status

    def current_session(self, *, now_ns):
        return TradingSessionEvidence(
            market_date=self.market_date,
            session_id="offline-nse-normal-session",
            calendar_revision="offline-calendar-v1",
            status=self.status,
            valid_from_ns=now_ns - 1_000,
            valid_to_ns=now_ns + 60_000_000_000,
        )


class OfflineWriteLimiter:
    def __init__(self, limiter=None):
        self.limiter = limiter or RollingWindowRateLimiter(WRITE_TEST_LIMITS)
        self.operations = []
        self.responses = []

    def acquire(self, operation):
        self.operations.append(operation)
        self.limiter.acquire()

    def observe_response(self, status_code, headers):
        self.responses.append((status_code, dict(headers)))


WRITE_TEST_LIMITS = (RateLimit(100, 1.0), RateLimit(1_000, 60.0))


def json_route(data):
    def route(request):
        del request
        return json_response(copy.deepcopy(data))

    return route


def response_route(response):
    def route(request):
        if isinstance(response, Exception):
            raise response
        return response

    return route


def standard_routes():
    return {
        PROFILE_PATH: json_route(profile_data()),
        KILL_SWITCH_PATH: json_route(kill_switch_data()),
        IP_PATH: json_route(ip_data()),
        MARKET_PATH: json_route(market_data()),
        PLACE_PATH: json_route({"order_ids": ["broker-1"]}),
        CANCEL_PATH: json_route({"order_id": "broker-1"}),
    }


def make_handler(routes, requests):
    def handler(request):
        requests.append(request)
        try:
            route = routes[request.url.path]
        except KeyError as exc:
            raise AssertionError(f"unexpected offline route: {request.url}") from exc
        if isinstance(route, list):
            assert route, f"no queued response remains for {request.url.path}"
            route = route.pop(0)
        if callable(route):
            return route(request)
        if isinstance(route, Exception):
            raise route
        return route

    return handler


def make_client(routes=None, *, resolver=None, requests=None, **kwargs):
    requests = [] if requests is None else requests
    routes = standard_routes() if routes is None else routes
    transport = httpx.MockTransport(make_handler(routes, requests))
    resolver_calls = []
    resolver = resolver or RegistryInstrumentResolver(registry_revision())
    original_resolve = resolver.resolve

    def recording_resolve(canonical_instrument_id, *, market_date, known_at_ns):
        resolver_calls.append((canonical_instrument_id, market_date, known_at_ns))
        return original_resolve(
            canonical_instrument_id,
            market_date=market_date,
            known_at_ns=known_at_ns,
        )

    resolver.resolve = recording_resolve
    write_limiter = kwargs.pop("write_limiter", None)
    if write_limiter is not None and not callable(
        getattr(write_limiter, "observe_response", None)
    ):
        write_limiter = OfflineWriteLimiter(write_limiter)
    temporary = tempfile.TemporaryDirectory()
    ledger = AuthorizationUseLedger(Path(temporary.name) / "permit-uses.jsonl")
    client = UpstoxExecutionClient(
        token_provider=lambda: TEST_TOKEN,
        instrument_resolver=resolver,
        account_id="offline-user",
        write_environment=kwargs.pop("write_environment", "offline-mock"),
        egress_authority=FakeEgressAuthority(),
        session_authority=FakeSessionAuthority(),
        algo_name=kwargs.pop("algo_name", "nirnay-offline-test"),
        transport=transport,
        write_limiter=write_limiter or OfflineWriteLimiter(),
        **kwargs,
    )
    client._offline_test_temporary = temporary
    client._offline_test_ledger = ledger
    return client, requests, resolver_calls


def verified_authorization(order):
    order_hash = upstox_order_contract_sha256(order, account_id="offline-user")
    return VerifiedAuthorization(
        permit_id="offline-permit-" + order_hash[:16],
        permit_sha256="a" * 64,
        issuer_key_id="offline-issuer",
        approver_ids=("offline-risk", "offline-ops"),
        expires_at_utc_ns=NOW_NS + 60_000_000_000,
        notional_limit_paise=10**15,
        exposure_limit_paise=10**15,
        risk_service_key_id="offline-risk-service",
        runtime_evidence_sha256="b" * 64,
        order_contract_sha256=order_hash,
        verification_capability=VERIFIED_AUTHORIZATION_CAPABILITY,
    )


def dispatch_authorization(client, order, *, cancel=False):
    order_hash = upstox_order_contract_sha256(order, account_id="offline-user")
    verified = verified_authorization(order)
    method = (
        client._offline_test_ledger.consume_for_cancel
        if cancel
        else client._offline_test_ledger.consume_for_dispatch
    )
    return method(
        verified,
        client_order_id=order.client_order_id,
        order_contract_sha256=order_hash,
        now_utc_ns=NOW_NS,
    )


def submit(client, order=None, **changes):
    order = order or intent()
    market_date = changes.pop("market_date", MARKET_DATE)
    client._session_authority = FakeSessionAuthority(market_date)
    values = {"known_at_ns": KNOWN_AT_NS, "now_ns": NOW_NS}
    values.update(changes)
    prepared = client.prepare_submission(order, **values)
    authorization = dispatch_authorization(client, order)
    return client._submit_authorized(authorization, prepared, now_ns=values["now_ns"])


def cancel(client, order=None, **changes):
    order = order or intent()
    values = {"now_ns": NOW_NS}
    values.update(changes)
    authorization = dispatch_authorization(client, order, cancel=True)
    return client._cancel_authorized(
        authorization, order, "broker-1", now_ns=values["now_ns"]
    )


def test_place_exact_route_headers_and_decimal_numeric_token():
    captured = {}

    def place(request):
        captured["body"] = request.content
        captured["headers"] = request.headers
        captured["url"] = request.url
        return json_response({"order_ids": ["broker-1"]})

    high_precision = Decimal("123.450000000000000000000000000000")
    routes = standard_routes()
    routes[PLACE_PATH] = place
    client, requests, _ = make_client(routes)
    order = intent(limit_price=high_precision)
    assert submit(client, order) == "broker-1"
    assert str(captured["url"]) == "https://api-hft.upstox.com/v3/order/place"
    assert captured["headers"]["Authorization"] == f"Bearer {TEST_TOKEN}"
    assert captured["headers"]["X-Algo-Name"] == "nirnay-offline-test"
    assert captured["headers"]["Content-Type"] == "application/json"
    expected = (
        b'{"quantity":10,"product":"D","validity":"DAY",'
        b'"price":123.450000000000000000000000000000,"tag":"client-1",'
        b'"instrument_token":"TEST_KEY",'
        b'"order_type":"LIMIT","transaction_type":"BUY",'
        b'"disclosed_quantity":0,"trigger_price":0,"is_amo":false,'
        b'"slice":false,"market_protection":-1}'
    )
    assert captured["body"] == expected
    assert [request.url.path for request in requests].count(PLACE_PATH) == 1


def test_market_order_maps_side_product_ioc_and_zero_price():
    captured = {}

    def place(request):
        captured.update(json.loads(request.content))
        return json_response({"order_ids": ["broker-i"]})

    routes = standard_routes()
    routes[PLACE_PATH] = place
    client, _, _ = make_client(routes)
    result = submit(
        client,
        intent(
            side="sell",
            order_type="market",
            product="I",
            quantity=3,
            limit_price=None,
            time_in_force="ioc",
        ),
    )
    assert result == "broker-i"
    assert captured == {
        "quantity": 3,
        "product": "I",
        "validity": "IOC",
        "price": 0,
        "tag": "client-1",
        "instrument_token": "TEST_KEY",
        "order_type": "MARKET",
        "transaction_type": "SELL",
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": False,
        "slice": False,
        "market_protection": -1,
    }


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"venue": "BSE"}, "unsupported_venue"),
        ({"product": "CNC"}, "unsupported_product"),
        ({"product": "MIS"}, "unsupported_product"),
        ({"time_in_force": "gtc"}, "unsupported_time_in_force"),
        ({"time_in_force": "fok"}, "unsupported_time_in_force"),
        ({"order_type": "stop"}, "invalid_order_contract"),
    ],
)
def test_unsupported_intent_contract_is_definitive_before_http(changes, reason):
    client, requests, resolver_calls = make_client()
    with pytest.raises(DefinitiveBrokerRejection) as caught:
        submit(client, intent(**changes))
    assert caught.value.reason_code == reason
    assert requests == []
    assert resolver_calls == []


def test_tampered_resolution_proof_is_rejected_even_with_valid_wrapper():
    resolver = RegistryInstrumentResolver(registry_revision())
    valid = valid_resolution(resolver)
    forged = VerifiedInstrumentResolution(
        proof=replace(valid.proof, provider_instrument_id="FORGED_TOKEN"),
        tick_size=valid.tick_size,
        lot_size=valid.lot_size,
        registry_revision=valid.registry_revision,
    )
    resolver.resolve = lambda *args, **kwargs: forged
    client, requests, _ = make_client(resolver=resolver)
    with pytest.raises(DefinitiveBrokerRejection) as caught:
        submit(client)
    assert caught.value.reason_code == "instrument_resolution_failed"
    assert PLACE_PATH not in [request.url.path for request in requests]


def test_foreign_registry_resolution_and_public_write_bypass_are_rejected():
    trusted = RegistryInstrumentResolver(registry_revision(tick_size="0.05"))
    foreign_resolution = valid_resolution(
        RegistryInstrumentResolver(registry_revision(tick_size="0.10"))
    )
    trusted.resolve = lambda *args, **kwargs: foreign_resolution
    client, requests, _ = make_client(resolver=trusted)
    assert not hasattr(client, "submit")
    assert not hasattr(client, "cancel")
    with pytest.raises(DefinitiveBrokerRejection, match="instrument_resolution_failed"):
        submit(client)
    assert PLACE_PATH not in [request.url.path for request in requests]


def test_tick_lot_and_sub_paise_constraints_are_enforced():
    client, requests, _ = make_client(
        resolver=RegistryInstrumentResolver(registry_revision(tick_size="0.07"))
    )
    with pytest.raises(DefinitiveBrokerRejection) as caught:
        submit(client)
    assert caught.value.reason_code == "limit_price_not_tick_aligned"
    client, _, _ = make_client(
        resolver=RegistryInstrumentResolver(registry_revision(lot_size="2"))
    )
    with pytest.raises(DefinitiveBrokerRejection) as caught:
        submit(client, intent(quantity=3))
    assert caught.value.reason_code == "quantity_not_lot_aligned"
    client, requests, _ = make_client(
        resolver=RegistryInstrumentResolver(registry_revision(tick_size="0.001"))
    )
    with pytest.raises(DefinitiveBrokerRejection) as caught:
        submit(client, intent(limit_price=Decimal("123.456")))
    assert caught.value.reason_code == "sub_paise_limit_price"
    assert PLACE_PATH not in [request.url.path for request in requests]


@pytest.mark.parametrize(
    "case,reason",
    [
        ("inactive", "account_inactive"),
        ("exchange", "nse_not_entitled"),
        ("product", "product_not_entitled"),
        ("order_type", "order_type_not_entitled"),
        ("kill_switch", "kill_switch_active"),
        ("source_ip", "source_ip_not_registered"),
        ("segment_status", "nse_eq_account_segment_inactive"),
        ("session", "session_not_normal_open"),
        ("segment_missing", "nse_eq_kill_switch_status_missing"),
    ],
)
def test_submit_preflight_denials_fail_before_place(case, reason):
    routes = standard_routes()
    if case in {"inactive", "exchange", "product", "order_type"}:
        data = profile_data()
        if case == "inactive":
            data["is_active"] = False
        elif case == "exchange":
            data["exchanges"] = ["BSE"]
        elif case == "product":
            data["products"] = ["CO"]
        else:
            data["order_types"] = ["SL"]
        routes[PROFILE_PATH] = json_route(data)
    elif case == "kill_switch":
        routes[KILL_SWITCH_PATH] = json_route(kill_switch_data(enabled=True))
    elif case == "source_ip":
        routes[IP_PATH] = json_route({"primary_ip": "198.51.100.1"})
    elif case in {"segment_status", "segment_missing"}:
        data = kill_switch_data(segment_status="INACTIVE")
        if case == "segment_missing":
            data = [row for row in data if row["segment"] != "NSE_EQ"]
        routes[KILL_SWITCH_PATH] = json_route(data)
    else:
        data = market_data()
        data["status"] = "CLOSED"
        routes[MARKET_PATH] = json_route(data)
    client, requests, _ = make_client(routes)
    with pytest.raises(PreflightDenied) as caught:
        submit(client)
    assert reason in caught.value.denials
    assert PLACE_PATH not in [request.url.path for request in requests]


@pytest.mark.parametrize(
    "status,expected_error",
    [
        (401, DefinitiveBrokerRejection),
        (429, AmbiguousBrokerOutcome),
        (500, AmbiguousBrokerOutcome),
    ],
)
def test_preflight_read_failure_preserves_write_taxonomy(status, expected_error):
    routes = standard_routes()
    routes[PROFILE_PATH] = response_route(error_response(status))
    client, requests, _ = make_client(routes)
    with pytest.raises(expected_error):
        submit(client)
    assert PLACE_PATH not in [request.url.path for request in requests]
    assert len(requests) == 1


def test_submit_accepts_d_i_profile_entitlement_names():
    routes = standard_routes()
    data = profile_data()
    data["products"] = ["D", "I"]
    routes[PROFILE_PATH] = json_route(data)
    client, _, _ = make_client(routes)
    assert submit(client) == "broker-1"


def test_cancel_skips_kill_switch_and_market_but_checks_account_and_ip():
    routes = standard_routes()
    routes[KILL_SWITCH_PATH] = json_route(kill_switch_data(enabled=True))
    routes[MARKET_PATH] = json_route({**market_data(), "status": "CLOSED"})
    client, requests, _ = make_client(routes)
    acknowledgement = cancel(client)
    assert acknowledgement.order_id == "broker-1"
    paths = [request.url.path for request in requests]
    assert paths == [PROFILE_PATH, IP_PATH, CANCEL_PATH]
    cancel_request = requests[-1]
    assert cancel_request.method == "DELETE"
    assert str(cancel_request.url) == (
        "https://api-hft.upstox.com/v3/order/cancel?order_id=broker-1"
    )
    assert cancel_request.headers["X-Algo-Name"] == "nirnay-offline-test"
    assert cancel_request.headers["Authorization"] == f"Bearer {TEST_TOKEN}"


def test_cancel_still_denies_inactive_account_or_unregistered_ip():
    routes = standard_routes()
    routes[PROFILE_PATH] = json_route({**profile_data(), "is_active": False})
    routes[IP_PATH] = json_route({"primary_ip": "198.51.100.1"})
    client, requests, _ = make_client(routes)
    with pytest.raises(PreflightDenied) as caught:
        cancel(client)
    assert set(caught.value.denials) == {"account_inactive", "source_ip_not_registered"}
    assert CANCEL_PATH not in [request.url.path for request in requests]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_normal_write_4xx_is_definitive_and_not_retried(status):
    routes = standard_routes()
    routes[PLACE_PATH] = response_route(
        error_response(status, message=f"do not expose {TEST_TOKEN}")
    )
    client, requests, _ = make_client(routes)
    with pytest.raises(DefinitiveBrokerRejection) as caught:
        submit(client)
    assert caught.value.broker_reason_code == "UDAPI_TEST"
    assert caught.value.safe_for_definitive_rejection
    assert TEST_TOKEN not in str(caught.value)
    assert [request.url.path for request in requests].count(PLACE_PATH) == 1


@pytest.mark.parametrize("status", [408, 409, 425, 429, 500, 502, 503])
def test_timeout_status_and_5xx_write_outcomes_are_ambiguous(status):
    routes = standard_routes()
    routes[PLACE_PATH] = response_route(error_response(status))
    client, requests, _ = make_client(routes)
    with pytest.raises(AmbiguousBrokerOutcome) as caught:
        submit(client)
    assert caught.value.requires_reconciliation
    assert not caught.value.safe_for_definitive_rejection
    assert [request.url.path for request in requests].count(PLACE_PATH) == 1


@pytest.mark.parametrize("exception_type", [httpx.ReadTimeout, httpx.ConnectError])
def test_network_write_failures_are_ambiguous_and_not_retried(exception_type):
    def failure(request):
        raise exception_type("offline transport failure", request=request)

    routes = standard_routes()
    routes[PLACE_PATH] = failure
    client, requests, _ = make_client(routes)
    with pytest.raises(AmbiguousBrokerOutcome):
        submit(client)
    assert [request.url.path for request in requests].count(PLACE_PATH) == 1


@pytest.mark.parametrize(
    "response,reason",
    [
        (raw_response(b"not-json"), "malformed_success_response"),
        (
            raw_response('{"status":"success","data":{"order_ids":["a","b"]}}'),
            "single_order_id_required",
        ),
        (
            raw_response('{"status":"success","data":{"order_ids":[]}}'),
            "single_order_id_required",
        ),
        (
            raw_response('{"status":"success","data":{"order_ids":[4]}}'),
            "expected_nonempty_string",
        ),
        (
            raw_response('{"status":"error","data":{"order_ids":["a"]}}'),
            "malformed_success_response",
        ),
        (
            raw_response(
                '{"status":"success","data":{"order_ids":["a"]}}',
                content_type="text/plain",
            ),
            "unexpected_content_type",
        ),
    ],
)
def test_malformed_place_success_is_ambiguous(response, reason):
    routes = standard_routes()
    routes[PLACE_PATH] = response_route(response)
    client, requests, _ = make_client(routes)
    with pytest.raises(AmbiguousBrokerOutcome) as caught:
        submit(client)
    assert caught.value.reason_code == reason
    assert [request.url.path for request in requests].count(PLACE_PATH) == 1


def test_cancel_success_must_match_requested_order_id():
    routes = standard_routes()
    routes[CANCEL_PATH] = json_route({"order_id": "another-order"})
    client, requests, _ = make_client(routes)
    with pytest.raises(AmbiguousBrokerOutcome) as caught:
        cancel(client)
    assert caught.value.reason_code == "cancel_order_id_mismatch"
    assert [request.url.path for request in requests].count(CANCEL_PATH) == 1


def test_read_429_is_not_retried_and_has_typed_retryable_error():
    requests = []
    routes = {PROFILE_PATH: response_route(error_response(429))}
    client, requests, _ = make_client(routes, requests=requests)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_profile()
    assert caught.value.status_code == 429
    assert caught.value.retryable
    assert len(requests) == 1


def test_read_network_content_type_and_size_checks():
    timeout_routes = {
        PROFILE_PATH: lambda request: (_ for _ in ()).throw(
            httpx.ReadTimeout("offline", request=request)
        )
    }
    client, _, _ = make_client(timeout_routes)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_profile()
    assert caught.value.reason_code == "timeout" and caught.value.retryable

    wrong_type = {PROFILE_PATH: response_route(raw_response("{}", content_type="text/html"))}
    client, _, _ = make_client(wrong_type)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_profile()
    assert caught.value.reason_code == "unexpected_content_type"

    oversized = {PROFILE_PATH: json_route(profile_data())}
    client, _, _ = make_client(oversized, max_response_bytes=16)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_profile()
    assert caught.value.reason_code == "response_too_large"


def test_injected_httpx_client_is_supported_and_caller_owned():
    requests = []
    routes = {PROFILE_PATH: json_route(profile_data())}
    injected = httpx.Client(
        transport=httpx.MockTransport(make_handler(routes, requests)),
        timeout=2.0,
        follow_redirects=False,
    )
    client = UpstoxExecutionClient(
        token_provider=lambda: TEST_TOKEN,
        instrument_resolver=RegistryInstrumentResolver(registry_revision()),
        account_id="offline-user",
        egress_authority=FakeEgressAuthority(),
        session_authority=FakeSessionAuthority(),
        write_limiter=OfflineWriteLimiter(),
        client=injected,
    )
    assert client.get_profile().user_id == "offline-user"
    client.close()
    assert requests[0].url.path == PROFILE_PATH
    assert not injected.is_closed
    injected.close()


def test_order_read_paths_and_strict_typed_snapshots():
    history = [
        order_data(),
        order_data(
            status="open",
            filled_quantity=4,
            pending_quantity=6,
            average_price=100.15,
        ),
    ]
    trades = [
        trade_data("trade-1", quantity=2, average_price=100.1),
        trade_data("trade-2", quantity=2, average_price=100.2),
    ]
    routes = {
        "/v2/order/details": json_route(order_data()),
        "/v2/order/retrieve-all": json_route([order_data()]),
        "/v2/order/history": json_route(history),
        "/v2/order/trades": json_route(trades),
    }
    client, requests, _ = make_client(routes)
    details = client.get_order_details("broker-1")
    book = client.get_order_book()
    parsed_history = client.get_order_history("broker-1")
    parsed_trades = client.get_order_trades("broker-1")
    assert details.oms_status == "WORKING"
    assert details.average_price is None
    assert book.orders[0].order_id == "broker-1"
    assert [event.sequence for event in parsed_history.events] == [1, 2]
    assert parsed_history.events[-1].order.oms_status == "PARTIALLY_FILLED"
    assert parsed_history.events[-1].order.filled_quantity == 4
    assert parsed_history.events[-1].order.average_price == Decimal("100.15")
    assert [trade.trade_id for trade in parsed_trades.trades] == ["trade-1", "trade-2"]
    assert [trade.price for trade in parsed_trades.trades] == [
        Decimal("100.1"),
        Decimal("100.2"),
    ]
    assert [request.url.path for request in requests] == [
        "/v2/order/details",
        "/v2/order/retrieve-all",
        "/v2/order/history",
        "/v2/order/trades",
    ]
    assert requests[0].url.params["order_id"] == "broker-1"
    assert requests[2].url.params["order_id"] == "broker-1"
    assert requests[3].url.params["order_id"] == "broker-1"
    for event in parsed_history.events:
        assert event.event_id.startswith("upstox:order:broker-1:")
        assert len(event.raw_sha256) == 64
    for trade in parsed_trades.trades:
        assert trade.event_id.startswith("upstox:trade:broker-1:")


def test_response_fractional_numbers_never_pass_through_binary_float():
    precise = "0.123456789012345678901234567890123456789"
    record = order_data(
        status="complete", quantity=1, filled_quantity=1, pending_quantity=0
    )
    record.pop("average_price")
    record.pop("price")
    encoded = json.dumps(record, separators=(",", ":"))[:-1]
    payload = (
        '{"status":"success","data":'
        + encoded
        + f',"average_price":{precise},"price":{precise}'
        + "}}"
    )
    routes = {"/v2/order/details": response_route(raw_response(payload))}
    client, _, _ = make_client(routes)
    snapshot = client.get_order_details("broker-1")
    assert snapshot.average_price == Decimal(precise)
    assert snapshot.price == Decimal(precise)
    assert snapshot.oms_status == "FILLED"


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, "WORKING"),
        (
            {"filled_quantity": 4, "pending_quantity": 6, "average_price": 100},
            "PARTIALLY_FILLED",
        ),
        (
            {
                "status": "cancel pending",
                "filled_quantity": 4,
                "pending_quantity": 6,
                "average_price": 100,
            },
            "CANCEL_PENDING",
        ),
        (
            {
                "status": "complete",
                "filled_quantity": 10,
                "pending_quantity": 0,
                "average_price": 100,
            },
            "FILLED",
        ),
        (
            {
                "status": "cancelled",
                "filled_quantity": 4,
                "pending_quantity": 0,
                "cancelled_quantity": 6,
                "average_price": 100,
            },
            "CANCELLED",
        ),
        ({"status": "rejected"}, "REJECTED"),
        ({"status": "expired"}, "EXPIRED"),
        ({"status": "future appendix value"}, "UNKNOWN"),
    ],
)
def test_official_and_unknown_status_normalization(changes, expected):
    routes = {"/v2/order/details": json_route(order_data(**changes))}
    client, _, _ = make_client(routes)
    assert client.get_order_details("broker-1").oms_status == expected


def reconciliation_routes(history=None, trades=None):
    if history is None:
        history = [
            order_data(),
            order_data(filled_quantity=4, pending_quantity=6, average_price=100.15),
        ]
    if trades is None:
        trades = [
            trade_data("trade-1", quantity=2, average_price=100.1),
            trade_data("trade-2", quantity=2, average_price=100.2),
        ]
    return {
        "/v2/order/history": json_route(history),
        "/v2/order/trades": json_route(trades),
    }


def test_reconciliation_preserves_cumulative_state_actual_trades_and_stable_ids():
    client, _, _ = make_client(reconciliation_routes())
    first = client.reconcile_order("broker-1")
    second = client.reconcile_order("broker-1")
    assert first.oms_status == "PARTIALLY_FILLED"
    assert first.latest_order.filled_quantity == 4
    assert first.latest_order.pending_quantity == 6
    assert first.traded_quantity == 4
    assert [trade.trade_id for trade in first.trades] == ["trade-1", "trade-2"]
    assert [trade.price for trade in first.trades] == [Decimal("100.1"), Decimal("100.2")]
    assert [event.event_id for event in first.history] == [
        event.event_id for event in second.history
    ]
    assert [trade.event_id for trade in first.trades] == [
        trade.event_id for trade in second.trades
    ]


@pytest.mark.parametrize("same_record", [True, False])
def test_duplicate_trade_ids_or_raw_trades_are_rejected(same_record):
    first = trade_data("trade-1")
    second = copy.deepcopy(first) if same_record else trade_data("trade-1", average_price=100.2)
    routes = reconciliation_routes(trades=[first, second])
    client, _, _ = make_client(routes)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_order_trades("broker-1")
    assert caught.value.reason_code == "duplicate_trade"


def test_duplicate_history_event_is_rejected():
    record = order_data()
    client, _, _ = make_client(reconciliation_routes(history=[record, record], trades=[]))
    with pytest.raises(UpstoxReadError) as caught:
        client.get_order_history("broker-1")
    assert caught.value.reason_code == "duplicate_order_history_event"


def test_trade_overfill_is_rejected_and_delayed_records_are_unresolved():
    overfill_trades = [
        trade_data("trade-1", quantity=6),
        trade_data("trade-2", quantity=5),
    ]
    client, _, _ = make_client(reconciliation_routes(trades=overfill_trades))
    with pytest.raises(ReconciliationError) as caught:
        client.reconcile_order("broker-1")
    assert caught.value.reason_code == "trade_overfill"

    client, _, _ = make_client(reconciliation_routes(trades=[]))
    unresolved = client.reconcile_order("broker-1")
    assert not unresolved.consistent
    assert unresolved.oms_status == "UNKNOWN"
    assert "order_trade_observations_not_coincident" in unresolved.unresolved_reasons
    assert "order_pending_quantity_not_reconciled" in unresolved.unresolved_reasons


def test_rewound_cumulative_history_and_invalid_order_math_are_rejected():
    history = [
        order_data(filled_quantity=4, pending_quantity=6, average_price=100),
        order_data(filled_quantity=2, pending_quantity=8, average_price=100),
    ]
    client, _, _ = make_client(reconciliation_routes(history=history))
    with pytest.raises(ReconciliationError) as caught:
        client.reconcile_order("broker-1")
    assert caught.value.reason_code == "cumulative_fill_rewound"

    bad_math = order_data(filled_quantity=8, pending_quantity=5, average_price=100)
    routes = {"/v2/order/details": json_route(bad_math)}
    client, _, _ = make_client(routes)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_order_details("broker-1")
    assert caught.value.reason_code == "order_quantity_math_invalid"


def test_order_book_duplicate_and_order_id_mismatch_are_rejected():
    routes = {"/v2/order/retrieve-all": json_route([order_data(), order_data()])}
    client, _, _ = make_client(routes)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_order_book()
    assert caught.value.reason_code == "duplicate_order_id"

    routes = {"/v2/order/details": json_route(order_data(order_id="other"))}
    client, _, _ = make_client(routes)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_order_details("broker-1")
    assert caught.value.reason_code == "order_id_mismatch"


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay


def test_rolling_limiter_enforces_all_windows_with_injected_clock():
    clock = FakeClock()
    limiter = RollingWindowRateLimiter(
        (RateLimit(2, 1.0), RateLimit(3, 10.0)),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    limiter.acquire()
    limiter.acquire()
    limiter.acquire()
    assert clock.sleeps == [1.0]
    limiter.acquire()
    limiter.acquire()
    assert clock.sleeps == [1.0, 9.0]
    assert clock.now == 10.0


def test_rolling_limiter_is_thread_safe_under_contention():
    clock = FakeClock()
    limiter = RollingWindowRateLimiter(
        (RateLimit(10, 1.0),), monotonic=clock.monotonic, sleep=clock.sleep
    )
    barrier = threading.Barrier(20)

    def acquire():
        barrier.wait()
        limiter.acquire()

    with ThreadPoolExecutor(max_workers=20) as executor:
        list(executor.map(lambda _: acquire(), range(20)))
    assert clock.sleeps == [1.0]
    assert clock.now == 1.0


def test_place_and_cancel_share_the_write_limiter():
    clock = FakeClock()
    write_limiter = RollingWindowRateLimiter(
        (RateLimit(1, 60.0),), monotonic=clock.monotonic, sleep=clock.sleep
    )
    read_limiter = RollingWindowRateLimiter(
        (RateLimit(100, 1.0),), monotonic=clock.monotonic, sleep=clock.sleep
    )
    client, requests, _ = make_client(
        write_limiter=write_limiter,
        read_limiter=read_limiter,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    assert submit(client) == "broker-1"
    assert cancel(client).order_id == "broker-1"
    assert clock.sleeps == [60.0]
    paths = [request.url.path for request in requests]
    assert paths.count(PLACE_PATH) == paths.count(CANCEL_PATH) == 1


def test_profile_market_and_static_ip_response_shapes_are_strict():
    routes = {
        PROFILE_PATH: json_route(profile_data()),
        KILL_SWITCH_PATH: json_route(kill_switch_data()),
        IP_PATH: json_route({"static_ip": [SOURCE_IP, "203.0.113.11"]}),
        MARKET_PATH: json_route(market_data()),
    }
    client, _, _ = make_client(routes)
    assert client.get_static_ips().registered_ips == (SOURCE_IP, "203.0.113.11")
    status = client.get_market_status()
    assert status.status == "NORMAL_OPEN"
    assert status.cas_status == "CTS_CLOSE"
    assert client.get_kill_switch().segment("NSE_EQ").segment_status == "ACTIVE"

    routes[IP_PATH] = json_route({"primary_ip": "not-an-ip"})
    with pytest.raises(UpstoxReadError) as caught:
        client.get_static_ips()
    assert caught.value.reason_code == "invalid_registered_ip"

    routes[KILL_SWITCH_PATH] = json_route({"kill_switch": "UNKNOWN"})
    with pytest.raises(UpstoxReadError) as caught:
        client.get_kill_switch()
    assert caught.value.reason_code == "expected_array"


def test_documented_order_and_trade_examples_drive_parser_contract():
    documented_order = order_data(
        status="open",
        price=571.35,
        quantity=1,
        filled_quantity=1,
        average_price=0,
        instrument_token="NSE_EQ|INE062A01020",
        transaction_type="SELL",
        trading_symbol="SBIN",
        tradingsymbol="SBIN",
        tag=None,
        order_timestamp="2023-10-19 13:25:56",
        exchange_timestamp="2023-10-19 13:25:56",
    )
    documented_order.pop("pending_quantity")
    documented_order.pop("cancelled_quantity")
    complete = {
        **documented_order,
        "status": "complete",
        "average_price": 571.4,
    }
    routes = {"/v2/order/history": json_route([documented_order, complete])}
    client, _, _ = make_client(routes)
    history = client.get_order_history("broker-1")
    assert history.events[-2].order.oms_status == "UNKNOWN"
    assert history.events[-1].order.pending_quantity == 0
    assert history.events[-1].order.oms_status == "FILLED"

    documented_trade = trade_data(
        average_price=299.4,
        quantity=1,
        instrument_token="151064324",
        trading_symbol="GMRINFRA-EQ",
        tradingsymbol="GMRINFRA-EQ",
        order_type="MARKET",
        exchange_timestamp="03-Aug-2017 15:03:42",
        order_timestamp="23-Apr-2021 14:22:06",
        order_id="221013001021539",
        exchange_order_id="221013001021540",
        trade_id="50091502",
    )
    routes = {"/v2/order/trades": json_route([documented_trade])}
    client, _, _ = make_client(routes)
    trade = client.get_order_trades("221013001021539").trades[0]
    assert trade.price == Decimal("299.4")
    assert trade.exchange_timestamp == "03-Aug-2017 15:03:42"
    assert "price" not in trade.raw or trade.raw["average_price"] == 299.4


@pytest.mark.parametrize(
    "mutation,reason",
    [
        (lambda row: row.pop("average_price"), "expected_json_number"),
        (lambda row: row.pop("exchange_timestamp"), "trade_exchange_timestamp_missing"),
        (lambda row: row.update(average_price=None), "expected_json_number"),
        (lambda row: row.update(quantity=0), "nonpositive_quantity"),
        (lambda row: row.update(exchange_timestamp="not-a-time"), "invalid_trade_timestamp"),
        (lambda row: row.update(instrument_token=None), "expected_nonempty_string"),
    ],
)
def test_documented_trade_required_fields_and_nullability_are_strict(mutation, reason):
    row = trade_data()
    mutation(row)
    client, _, _ = make_client({"/v2/order/trades": json_route([row])})
    with pytest.raises(UpstoxReadError) as caught:
        client.get_order_trades("broker-1")
    assert caught.value.reason_code == reason


def test_tag_history_requires_exact_tag_and_one_order_for_recovery():
    routes = {"/v2/order/history": json_route([order_data(tag="other")])}
    client, _, _ = make_client(routes)
    with pytest.raises(UpstoxReadError) as caught:
        client.get_order_history_by_tag("client-1")
    assert caught.value.reason_code == "order_tag_mismatch"

    routes = {"/v2/order/history": json_route([])}
    client, _, _ = make_client(routes)
    assert client.find_submission_by_tag("client-1") is None

    other = order_data(order_id="broker-2")
    routes = {"/v2/order/history": json_route([order_data(), other])}
    client, _, _ = make_client(routes)
    with pytest.raises(ReconciliationError) as caught:
        client.find_submission_by_tag("client-1")
    assert caught.value.reason_code == "duplicate_orders_for_client_tag"


class WallClock:
    def __init__(self, now_ns=1_700_000_000_000_000_000):
        self.now_ns = now_ns
        self.sleeps = []

    def clock_ns(self):
        return self.now_ns

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now_ns += int(delay * 1_000_000_000)


def shared_limiter(path, clock, account="offline-user"):
    return SQLiteAccountRateLimiter(
        path,
        account_id=account,
        limits=(RateLimit(2, 1.0), RateLimit(3, 10.0)),
        clock_ns=clock.clock_ns,
        sleep=clock.sleep,
    )


def test_shared_limiter_spans_instances_operations_restart_and_accounts(tmp_path):
    path = tmp_path / "shared" / "rates.db"
    clock = WallClock()
    first = shared_limiter(path, clock)
    second = shared_limiter(path, clock)
    first.acquire("submit")
    second.acquire("cancel")
    # This reservation is deliberately abandoned without a network response.
    first.acquire("modify")
    assert clock.sleeps == [1.0]
    restarted = shared_limiter(path, clock)
    restarted.acquire("submit")
    assert clock.sleeps == [1.0, 9.0]
    separate_account_clock = WallClock()
    other = shared_limiter(path, separate_account_clock, account="other-account")
    other.acquire("submit")
    other.acquire("cancel")
    assert separate_account_clock.sleeps == []


def test_shared_limiter_retry_after_barrier_and_clock_regression(tmp_path):
    path = tmp_path / "shared" / "rates.db"
    clock = WallClock()
    limiter = shared_limiter(path, clock)
    limiter.acquire("submit")
    limiter.observe_response(429, {"Retry-After": "2"})
    limiter.acquire("cancel")
    assert clock.sleeps == [2.0]
    regressed = WallClock(clock.now_ns - 5_000_000_000)
    with pytest.raises(RateLimitError, match="clock regression"):
        shared_limiter(path, regressed).acquire("submit")
