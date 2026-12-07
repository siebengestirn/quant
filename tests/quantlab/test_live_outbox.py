from __future__ import annotations

import sqlite3
from decimal import Decimal

import httpx
import pytest
import test_upstox_execution as upx

from nirnay.research.quantlab.durable_oms import DurableOMSStore, OutboxError
from nirnay.research.quantlab.live_auth import AuthorizationError, DispatchAuthorization
from nirnay.research.quantlab.live_outbox import (
    ConfiguredUpstoxBroker,
    LiveOutboxDispatcher,
)
from nirnay.research.quantlab.upstox_execution import DefinitiveBrokerRejection


def make_dispatcher(tmp_path, routes=None):
    routes = upx.standard_routes() if routes is None else routes
    client, requests, _ = upx.make_client(routes)
    store = DurableOMSStore(tmp_path / "oms-state" / "oms.db")
    adapter = ConfiguredUpstoxBroker(client)
    order = upx.intent()
    dispatcher = LiveOutboxDispatcher(
        store,
        adapter,
        permit_ledger=client._offline_test_ledger,
        authorization_provider=lambda client_order_id: (
            upx.verified_authorization(order)
            if client_order_id == order.client_order_id
            else (_ for _ in ()).throw(KeyError(client_order_id))
        ),
        known_at_provider=lambda now_ns: upx.KNOWN_AT_NS,
    )
    return dispatcher, store, client, requests, routes, order


def accept(store, order):
    accepted = store.accept_intent(order, broker="upstox", now_ns=upx.NOW_NS)
    command = store.command_for_order(order.client_order_id, "SUBMIT")
    assert command is not None
    return accepted, command


def complete_recovery_routes(routes, *, price=123.45):
    routes["/v2/order/history"] = upx.json_route(
        [
            upx.order_data(price=price),
            upx.order_data(
                status="complete",
                price=price,
                filled_quantity=10,
                pending_quantity=0,
                average_price=100.15,
            ),
        ]
    )
    routes["/v2/order/trades"] = upx.json_route(
        [
            upx.trade_data("trade-1", quantity=4, average_price=100.1),
            upx.trade_data("trade-2", quantity=6, average_price=100.2),
        ]
    )


def test_authorized_dispatch_persists_proof_and_never_duplicates_submission(tmp_path):
    dispatcher, store, client, requests, _, order = make_dispatcher(tmp_path)
    accept(store, order)
    result = dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS)
    assert result.status == "WORKING"
    assert result.broker_order_id == "broker-1"
    command = store.command_for_order(order.client_order_id, "SUBMIT")
    assert command.state == "ACKNOWLEDGED"
    proof = command.dispatch_context["resolution_proof"]
    assert proof["canonical_instrument_id"] == order.instrument_id
    assert proof["provider_instrument_id"] == "TEST_KEY"
    assert len(command.dispatch_context["request_sha256"]) == 64
    with pytest.raises(TypeError):
        command.payload["client_order_id"] = "mutated"
    with pytest.raises(TypeError):
        command.dispatch_context["resolution_proof"]["provider_instrument_id"] = "mutated"
    with pytest.raises(TypeError):
        result.intent["instrument_id"] = "mutated"
    assert dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS + 2) is None
    assert [request.url.path for request in requests].count(upx.PLACE_PATH) == 1
    assert not hasattr(client, "submit") and not hasattr(client, "cancel")


def test_contract_mismatch_is_rejected_before_permit_use_or_broker_write(tmp_path):
    dispatcher, store, client, requests, _, order = make_dispatcher(tmp_path)
    altered = upx.intent(limit_price=Decimal("123.50"))
    dispatcher.authorization_provider = lambda _: upx.verified_authorization(altered)
    accept(store, order)
    result = dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS)
    assert result.status == "REJECTED"
    assert upx.PLACE_PATH not in [request.url.path for request in requests]
    assert client._offline_test_ledger.path.read_bytes() == b""


def test_timeout_is_unknown_then_tag_reconciliation_recovers_actual_trades(tmp_path):
    dispatcher, store, _, requests, routes, order = make_dispatcher(tmp_path)
    accept(store, order)

    def timeout(request):
        raise httpx.ReadTimeout("offline timeout", request=request)

    routes[upx.PLACE_PATH] = timeout
    result = dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS)
    assert result.status == "UNKNOWN"
    assert store.command_for_order(order.client_order_id, "SUBMIT").state == "UNKNOWN"
    assert dispatcher.dispatch_one(worker_id="worker-2", now_ns=upx.NOW_NS + 2) is None
    assert [request.url.path for request in requests].count(upx.PLACE_PATH) == 1

    complete_recovery_routes(routes)
    recovered = dispatcher.reconcile_one(order.client_order_id, now_ns=upx.NOW_NS + 3)
    assert recovered.status == "FILLED"
    assert recovered.broker_order_id == "broker-1"
    assert recovered.filled_quantity == 10
    assert recovered.average_fill_price == "100.16"
    assert store.command_for_order(order.client_order_id, "SUBMIT").state == "ACKNOWLEDGED"
    assert [request.url.path for request in requests].count(upx.PLACE_PATH) == 1
    with sqlite3.connect(store.path) as db:
        executions = db.execute(
            "SELECT execution_id FROM oms_execution_ids ORDER BY execution_id"
        ).fetchall()
    assert executions == [("trade-1",), ("trade-2",)]


def test_delayed_order_trade_observations_remain_unknown_until_consistent(tmp_path):
    dispatcher, store, _, _, routes, order = make_dispatcher(tmp_path)
    accept(store, order)
    routes[upx.PLACE_PATH] = upx.response_route(
        httpx.ReadTimeout("offline", request=httpx.Request("POST", "https://offline"))
    )
    dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS)
    partial = upx.order_data(
        price=123.45, filled_quantity=4, pending_quantity=6, average_price=100.1
    )
    routes["/v2/order/history"] = upx.json_route([upx.order_data(price=123.45), partial])
    routes["/v2/order/trades"] = upx.json_route([])
    unresolved = dispatcher.reconcile_one(order.client_order_id, now_ns=upx.NOW_NS + 1)
    assert unresolved.status == "UNKNOWN"
    assert unresolved.broker_order_id is None
    routes["/v2/order/trades"] = upx.json_route([upx.trade_data(quantity=4)])
    recovered = dispatcher.reconcile_one(order.client_order_id, now_ns=upx.NOW_NS + 2)
    assert recovered.status == "PARTIALLY_FILLED"
    assert recovered.filled_quantity == 4


def test_unknown_cancel_is_resolved_by_order_evidence_without_second_cancel(tmp_path):
    dispatcher, store, _, requests, routes, order = make_dispatcher(tmp_path)
    accept(store, order)
    dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS)
    store.request_cancel(order.client_order_id, now_ns=upx.NOW_NS + 1)
    routes[upx.CANCEL_PATH] = upx.response_route(
        httpx.ReadTimeout("offline", request=httpx.Request("DELETE", "https://offline"))
    )
    unknown = dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS + 2)
    assert unknown.status == "UNKNOWN"
    routes["/v2/order/history"] = upx.json_route(
        [
            upx.order_data(price=123.45),
            upx.order_data(
                status="cancelled",
                price=123.45,
                pending_quantity=0,
                cancelled_quantity=10,
            ),
        ]
    )
    routes["/v2/order/trades"] = upx.json_route([])
    recovered = dispatcher.reconcile_one(order.client_order_id, now_ns=upx.NOW_NS + 3)
    assert recovered.status == "CANCELLED"
    assert store.command_for_order(order.client_order_id, "CANCEL").state == "ACKNOWLEDGED"
    assert [request.url.path for request in requests].count(upx.CANCEL_PATH) == 1


def test_cancel_after_original_permit_expiry_uses_short_lived_cancel_binding(tmp_path):
    dispatcher, store, _, requests, _, order = make_dispatcher(tmp_path)
    accept(store, order)
    dispatcher.dispatch_one(worker_id="worker-1", now_ns=upx.NOW_NS)
    later = upx.NOW_NS + 61_000_000_000
    store.request_cancel(order.client_order_id, now_ns=later)
    result = dispatcher.dispatch_one(worker_id="worker-1", now_ns=later + 1)
    assert result.status == "CANCEL_PENDING"
    assert [request.url.path for request in requests].count(upx.CANCEL_PATH) == 1


def test_forged_dispatch_token_cannot_reach_private_write():
    client, requests, _ = upx.make_client()
    prepared = client.prepare_submission(
        upx.intent(), known_at_ns=upx.KNOWN_AT_NS, now_ns=upx.NOW_NS
    )
    with pytest.raises(AuthorizationError):
        client._submit_authorized(
            DispatchAuthorization("forged", "client-1", "0" * 64, "0" * 64, upx.NOW_NS + 1),
            prepared,
            now_ns=upx.NOW_NS,
        )
    assert upx.PLACE_PATH not in [request.url.path for request in requests]


def test_external_environment_remains_hard_disabled(tmp_path):
    _, store, client, _, _, order = make_dispatcher(tmp_path)
    with pytest.raises(OutboxError, match="LIVE_ROUTING_HARD_DISABLED"):
        LiveOutboxDispatcher(
            store,
            ConfiguredUpstoxBroker(client),
            permit_ledger=client._offline_test_ledger,
            authorization_provider=lambda _: upx.verified_authorization(order),
            known_at_provider=lambda _: upx.KNOWN_AT_NS,
            environment="live",
        )
    disabled, _, _ = upx.make_client(write_environment="disabled")
    with pytest.raises(DefinitiveBrokerRejection, match="external_writes_hard_disabled"):
        disabled._write_data("POST", upx.PLACE_PATH, "submit")
