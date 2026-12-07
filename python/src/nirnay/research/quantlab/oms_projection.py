"""Independent reconstruction of durable OMS projections from ordered events."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

from .market import canonical_bytes


class ProjectionError(RuntimeError):
    pass


_TERMINAL = {"FILLED", "CANCELLED", "REJECTED", "EXPIRED"}
_ALLOWED = {
    "PENDING_NEW": {"WORKING", "PARTIALLY_FILLED", "FILLED", "CANCELLED", "REJECTED", "EXPIRED", "UNKNOWN"},
    "WORKING": {"WORKING", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELLED", "REJECTED", "EXPIRED", "UNKNOWN"},
    "PARTIALLY_FILLED": {"PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELLED", "EXPIRED", "UNKNOWN"},
    "CANCEL_PENDING": {"CANCEL_PENDING", "WORKING", "PARTIALLY_FILLED", "FILLED", "CANCELLED", "EXPIRED", "UNKNOWN"},
    "UNKNOWN": {"WORKING", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELLED", "REJECTED", "EXPIRED", "UNKNOWN"},
    "FILLED": {"FILLED"},
    "CANCELLED": {"CANCELLED"},
    "REJECTED": {"REJECTED"},
    "EXPIRED": {"EXPIRED"},
}


def _encoded(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _order(orders: dict[str, dict[str, Any]], entity: str) -> dict[str, Any]:
    try:
        return orders[entity]
    except KeyError as exc:
        raise ProjectionError(f"event references unknown order {entity}") from exc


def _outbox(
    outbox: dict[str, dict[str, Any]], outbox_id: str, entity: str
) -> dict[str, Any]:
    try:
        result = outbox[outbox_id]
    except KeyError as exc:
        raise ProjectionError(f"event references unknown outbox command {outbox_id}") from exc
    if result["client_order_id"] != entity:
        raise ProjectionError("outbox event entity identity mismatch")
    return result


def _broker_fill(order: dict[str, Any], payload: dict[str, Any], timestamp: int) -> None:
    status = payload["status"]
    sequence = payload["sequence"]
    delta = payload["fill_quantity"]
    if type(sequence) is not int or sequence <= order["last_update_sequence"]:
        raise ProjectionError("broker event sequence is not strictly increasing")
    if status not in _ALLOWED.get(order["status"], set()):
        raise ProjectionError("broker event contains an invalid order transition")
    if type(delta) is not int or delta < 0:
        raise ProjectionError("broker event fill delta is invalid")
    filled = order["filled_quantity"] + delta
    if filled > order["quantity"]:
        raise ProjectionError("broker event overfills the order")
    execution_ids = payload.get("execution_ids")
    if execution_ids is None:
        execution_ids = [] if payload.get("execution_id") is None else [payload["execution_id"]]
    if delta:
        if not execution_ids or payload.get("fill_price") is None:
            raise ProjectionError("fill event lacks execution evidence")
        price = Decimal(payload["fill_price"])
        if not price.is_finite() or price <= 0:
            raise ProjectionError("fill price is invalid")
        previous_value = Decimal(order["average_fill_price"] or "0") * order["filled_quantity"]
        average = (previous_value + price * delta) / filled
        order["average_fill_price"] = format(average, "f")
    elif execution_ids or payload.get("fill_price") is not None:
        raise ProjectionError("zero-fill event carries execution evidence")
    if filled == order["quantity"] and status in {"CANCELLED", "EXPIRED", "UNKNOWN"}:
        status = "FILLED"
    if status == "FILLED" and filled != order["quantity"]:
        raise ProjectionError("FILLED does not equal total order quantity")
    if status == "PARTIALLY_FILLED" and not 0 < filled < order["quantity"]:
        raise ProjectionError("invalid partial-fill projection")
    if status == "WORKING" and filled:
        raise ProjectionError("WORKING order contains fills")
    if status == "CANCEL_PENDING" and filled >= order["quantity"]:
        raise ProjectionError("CANCEL_PENDING order has no remainder")
    if status == "REJECTED" and filled:
        raise ProjectionError("REJECTED order contains fills")
    if filled == order["quantity"] and status != "FILLED":
        raise ProjectionError("fully executed order is not FILLED")
    order["status"] = status
    order["filled_quantity"] = filled
    order["last_update_sequence"] = sequence
    order["updated_at_ns"] = timestamp


def rebuild_projection(rows: list[dict[str, Any]]) -> dict[str, Any]:
    orders: dict[str, dict[str, Any]] = {}
    outbox: dict[str, dict[str, Any]] = {}
    broker_events: dict[tuple[str, str], dict[str, Any]] = {}
    executions: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        event_type = row["event_type"]
        entity = row["entity_id"]
        timestamp = row["timestamp_ns"]
        payload = row["payload"]
        if event_type == "INTENT_ACCEPTED":
            if entity in orders:
                raise ProjectionError("duplicate INTENT_ACCEPTED")
            intent = payload["intent"]
            orders[entity] = {
                "client_order_id": entity,
                "broker": payload["broker"],
                "status": "PENDING_NEW",
                "broker_order_id": None,
                "intent_json": _encoded(intent),
                "quantity": intent["quantity"],
                "filled_quantity": 0,
                "average_fill_price": None,
                "last_update_sequence": 0,
                "updated_at_ns": timestamp,
            }
        elif event_type == "OUTBOX_CREATED":
            order = _order(orders, entity)
            outbox_id = payload["outbox_id"]
            outbox[outbox_id] = {
                "outbox_id": outbox_id,
                "client_order_id": entity,
                "broker": order["broker"],
                "command_type": payload["command_type"],
                "payload_json": order["intent_json"],
                "state": "PENDING",
                "attempts": 0,
                "lease_owner": None,
                "lease_until_ns": None,
                "dispatch_attempt": None,
                "dispatch_worker_id": None,
                "dispatch_context_json": None,
                "created_at_ns": timestamp,
            }
        elif event_type == "OUTBOX_CLAIMED":
            command = _outbox(outbox, payload["outbox_id"], entity)
            command["state"] = "CLAIMED"
            command["attempts"] += 1
            command["lease_owner"] = payload["worker_id"]
            command["lease_until_ns"] = payload["lease_until_ns"]
        elif event_type in {"CANCEL_REQUESTED", "CANCEL_RETRY_REQUESTED"}:
            order = _order(orders, entity)
            outbox_id = payload["outbox_id"]
            if event_type == "CANCEL_REQUESTED":
                outbox[outbox_id] = {
                    "outbox_id": outbox_id,
                    "client_order_id": entity,
                    "broker": order["broker"],
                    "command_type": "CANCEL",
                    "payload_json": _encoded(
                        {
                            "client_order_id": entity,
                            "broker_order_id": payload["broker_order_id"],
                        }
                    ),
                    "state": "PENDING",
                    "attempts": 0,
                    "lease_owner": None,
                    "lease_until_ns": None,
                    "dispatch_attempt": None,
                    "dispatch_worker_id": None,
                    "dispatch_context_json": None,
                    "created_at_ns": timestamp,
                }
            else:
                command = _outbox(outbox, outbox_id, entity)
                command.update(
                    state="PENDING",
                    lease_owner=None,
                    lease_until_ns=None,
                    dispatch_attempt=None,
                    dispatch_worker_id=None,
                    dispatch_context_json=None,
                    created_at_ns=timestamp,
                )
                command["payload_json"] = _encoded(
                    {"client_order_id": entity, "broker_order_id": order["broker_order_id"]}
                )
            order["status"] = "CANCEL_PENDING"
            order["updated_at_ns"] = timestamp
        elif event_type == "SUBMISSION_ATTEMPT_STARTED":
            command = _outbox(outbox, payload["outbox_id"], entity)
            command["state"] = "DISPATCHING"
            command["dispatch_attempt"] = payload["attempt"]
            command["dispatch_worker_id"] = payload["worker_id"]
            command["lease_owner"] = payload["worker_id"]
            command["lease_until_ns"] = payload.get("lease_until_ns")
            context_hash = payload.get("dispatch_context_sha256")
            if context_hash is not None:
                command["_context_hash"] = context_hash
        elif event_type in {"SUBMISSION_ACKNOWLEDGED", "SUBMISSION_RECONCILED"}:
            order = _order(orders, entity)
            command = _outbox(outbox, payload["outbox_id"], entity)
            broker_order_id = payload["broker_order_id"]
            if order["broker_order_id"] not in {None, broker_order_id}:
                raise ProjectionError("submission changes broker order identity")
            if order["filled_quantity"] >= order["quantity"]:
                order["status"] = "FILLED"
            elif order["status"] in {"PENDING_NEW", "UNKNOWN"}:
                order["status"] = "WORKING"
            order["broker_order_id"] = broker_order_id
            order["updated_at_ns"] = timestamp
            command.update(state="ACKNOWLEDGED", lease_owner=None, lease_until_ns=None)
        elif event_type == "CANCEL_REQUEST_ACKNOWLEDGED":
            order = _order(orders, entity)
            command = _outbox(outbox, payload["outbox_id"], entity)
            command.update(state="ACKNOWLEDGED", lease_owner=None, lease_until_ns=None)
            order["updated_at_ns"] = timestamp
        elif event_type in {"SUBMISSION_OUTCOME_UNKNOWN", "CANCEL_OUTCOME_UNKNOWN"}:
            order = _order(orders, entity)
            command = _outbox(outbox, payload["outbox_id"], entity)
            command.update(state="UNKNOWN", lease_owner=None, lease_until_ns=None)
            if order["status"] not in _TERMINAL:
                order["status"] = "UNKNOWN"
                order["updated_at_ns"] = timestamp
        elif event_type == "BROKER_COMMAND_REJECTED":
            order = _order(orders, entity)
            command = _outbox(outbox, payload["outbox_id"], entity)
            command.update(state="REJECTED", lease_owner=None, lease_until_ns=None)
            if command["command_type"] == "SUBMIT":
                order["status"] = "REJECTED"
            elif order["status"] not in _TERMINAL:
                order["status"] = (
                    "FILLED"
                    if order["filled_quantity"] >= order["quantity"]
                    else "PARTIALLY_FILLED"
                    if order["filled_quantity"]
                    else "WORKING"
                )
            order["updated_at_ns"] = timestamp
        elif event_type == "CANCEL_OUTCOME_RECONCILED":
            command = _outbox(outbox, payload["outbox_id"], entity)
            command.update(
                state=payload["resolution"], lease_owner=None, lease_until_ns=None
            )
        elif event_type == "BROKER_EVENT_APPLIED":
            order = _order(orders, entity)
            if order["broker_order_id"] != payload["broker_order_id"]:
                raise ProjectionError("broker event order identity mismatch")
            _broker_fill(order, payload, timestamp)
            digest = hashlib.sha256(canonical_bytes(payload)).hexdigest()
            key = (payload["broker"], payload["event_id"])
            if key in broker_events:
                raise ProjectionError("duplicate broker event application")
            broker_events[key] = {
                "broker": payload["broker"],
                "event_id": payload["event_id"],
                "digest": digest,
                "client_order_id": entity,
                "created_at_ns": timestamp,
            }
            identifiers = payload.get("execution_ids")
            if identifiers is None:
                identifiers = (
                    [] if payload.get("execution_id") is None else [payload["execution_id"]]
                )
            for execution_id in identifiers:
                execution_key = (payload["broker"], execution_id)
                if execution_key in executions:
                    raise ProjectionError("duplicate execution identifier")
                executions[execution_key] = {
                    "broker": payload["broker"],
                    "execution_id": execution_id,
                    "client_order_id": entity,
                    "created_at_ns": timestamp,
                }
        else:
            raise ProjectionError(f"unsupported OMS event type {event_type}")
    return {
        "oms_orders": orders,
        "oms_outbox": outbox,
        "oms_broker_events": broker_events,
        "oms_execution_ids": executions,
    }


def compare_projection(current: dict[str, Any], rebuilt: dict[str, Any]) -> None:
    for table in ("oms_orders", "oms_outbox", "oms_broker_events", "oms_execution_ids"):
        actual_rows = current[table]
        expected_rows = rebuilt[table]
        if set(actual_rows) != set(expected_rows):
            raise ProjectionError(f"{table} projection row identities differ")
        for identity, expected in expected_rows.items():
            actual = actual_rows[identity]
            expected_context_hash = expected.get("_context_hash")
            for key, value in expected.items():
                if key == "_context_hash":
                    continue
                if key == "dispatch_context_json" and expected_context_hash is not None:
                    continue
                if key == "lease_until_ns":
                    # Lease expiry is an operational timeout, not financial state.
                    # Older events omit it; expiry can only fail closed to UNKNOWN.
                    continue
                if actual.get(key) != value:
                    raise ProjectionError(
                        f"{table} projection mismatch for {identity}: {key}"
                    )
            if expected_context_hash is not None:
                encoded = actual.get("dispatch_context_json")
                if encoded is None or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != expected_context_hash:
                    raise ProjectionError("dispatch context does not match its event digest")
