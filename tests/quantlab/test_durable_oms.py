from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest

from nirnay.research.quantlab.durable_oms import (
    DurableOMSStore,
    OutboxError,
    PaperOutboxDispatcher,
)
from nirnay.research.quantlab.oms import (
    BrokerOrderIntent,
    IdempotencyConflict,
    OmsError,
)


class FakePaperBroker:
    broker_id = "paper"

    def __init__(self, *, submit_error=None, cancel_error=None):
        self.submit_error = submit_error
        self.cancel_error = cancel_error
        self.submits = []
        self.cancels = []

    def submit(self, intent, *, client_order_id):
        self.submits.append((intent, client_order_id))
        if self.submit_error:
            raise self.submit_error
        return f"broker-{client_order_id}"

    def cancel(self, broker_order_id, *, client_order_id):
        self.cancels.append((broker_order_id, client_order_id))
        if self.cancel_error:
            raise self.cancel_error


def intent(cid="c-1", *, quantity=10):
    return BrokerOrderIntent(
        cid,
        "strategy.v1",
        "NSE:SBIN",
        "NSE",
        "buy",
        "limit",
        "CNC",
        quantity,
        Decimal("500.00"),
        "day",
    )


def test_accept_intent_is_transactional_idempotent_and_detects_contract_reuse(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    first = store.accept_intent(intent(), broker="paper", now_ns=1)
    again = store.accept_intent(intent(), broker="paper", now_ns=2)
    assert first.client_order_id == again.client_order_id == "c-1"
    assert store.claim_next(worker_id="w1", now_ns=3).state == "CLAIMED"
    with pytest.raises(IdempotencyConflict):
        store.accept_intent(intent(quantity=9), broker="paper", now_ns=4)
    assert store.verify_event_chain()["event_count"] == 3


def test_paper_dispatcher_acknowledges_once_and_live_mode_refuses_before_claim(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    store.accept_intent(intent(), broker="paper", now_ns=1)
    fake = FakePaperBroker()
    with pytest.raises(OutboxError, match="LIVE_ROUTING_HARD_DISABLED"):
        PaperOutboxDispatcher(store, fake, mode="live").dispatch_one(worker_id="w", now_ns=2)
    assert fake.submits == []
    order = PaperOutboxDispatcher(store, fake).dispatch_one(worker_id="w", now_ns=2)
    assert order.status == "WORKING"
    assert order.broker_order_id == "broker-c-1"
    assert len(fake.submits) == 1
    assert PaperOutboxDispatcher(store, fake).dispatch_one(worker_id="w", now_ns=3) is None
    assert store.verify_event_chain()["status"] == "verified_internal_integrity"


def test_expired_claimed_command_can_be_reclaimed_before_side_effect(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    store.accept_intent(intent(), broker="paper", now_ns=1)
    first = store.claim_next(worker_id="dead-worker", now_ns=2, lease_ns=10)
    assert first.attempts == 1
    second = store.claim_next(worker_id="healthy-worker", now_ns=13, lease_ns=10)
    assert second.outbox_id == first.outbox_id
    assert second.attempts == 2
    assert second.lease_owner == "healthy-worker"


def test_expired_dispatching_command_becomes_unknown_and_is_never_requeued(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    store.accept_intent(intent(), broker="paper", now_ns=1)
    command = store.claim_next(worker_id="w", now_ns=2, lease_ns=10)
    store.mark_dispatch_started(command.outbox_id, worker_id="w", now_ns=3, dispatch_lease_ns=10)
    assert store.claim_next(worker_id="w2", now_ns=14) is None
    assert store.outbox(command.outbox_id).state == "UNKNOWN"
    assert store.order("c-1").status == "UNKNOWN"


def test_ambiguous_submit_failure_is_unknown_and_not_automatically_retried(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    store.accept_intent(intent(), broker="paper", now_ns=1)
    broker = FakePaperBroker(submit_error=TimeoutError("ambiguous after send"))
    order = PaperOutboxDispatcher(store, broker).dispatch_one(worker_id="w", now_ns=2)
    assert order.status == "UNKNOWN"
    assert store.claim_next(worker_id="w2", now_ns=10) is None
    assert len(broker.submits) == 1


def _working_order(store: DurableOMSStore):
    store.accept_intent(intent(), broker="paper", now_ns=1)
    broker = FakePaperBroker()
    PaperOutboxDispatcher(store, broker).dispatch_one(worker_id="w", now_ns=2)


def test_broker_events_are_idempotent_sequenced_and_execution_ids_unique(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    kwargs = {
        "broker": "paper",
        "client_order_id": "c-1",
        "broker_order_id": "broker-c-1",
        "event_id": "evt-1",
        "status": "PARTIALLY_FILLED",
        "sequence": 1,
        "fill_quantity": 4,
        "fill_price": "499.50",
        "execution_id": "exec-1",
        "now_ns": 10,
    }
    partial = store.apply_broker_event(**kwargs)
    assert partial.filled_quantity == 4 and partial.status == "PARTIALLY_FILLED"
    assert (
        store.apply_broker_event(**kwargs).filled_quantity == 4
    )  # Exact event replay is idempotent.
    with pytest.raises(IdempotencyConflict):
        store.apply_broker_event(**{**kwargs, "event_id": "evt-2", "sequence": 2})
    with pytest.raises(OutboxError, match="strictly increasing"):
        store.apply_broker_event(
            **{
                **kwargs,
                "event_id": "evt-3",
                "sequence": 1,
                "execution_id": "exec-3",
                "fill_quantity": 1,
            }
        )
    filled = store.apply_broker_event(
        **{
            **kwargs,
            "event_id": "evt-2",
            "sequence": 2,
            "status": "FILLED",
            "fill_quantity": 6,
            "fill_price": "500",
            "execution_id": "exec-2",
            "now_ns": 11,
        }
    )
    assert filled.status == "FILLED" and filled.filled_quantity == 10
    with pytest.raises(OutboxError, match="invalid broker order status transition"):
        store.apply_broker_event(
            **{
                **kwargs,
                "event_id": "evt-3",
                "sequence": 3,
                "status": "WORKING",
                "fill_quantity": 0,
                "fill_price": None,
                "execution_id": None,
                "now_ns": 12,
            }
        )


def test_cancel_is_an_outbox_command_and_ack_is_not_cancel_confirmation(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    broker = FakePaperBroker()
    command = store.request_cancel("c-1", now_ns=5)
    assert command.command_type == "CANCEL" and command.state == "PENDING"
    assert store.order("c-1").status == "CANCEL_PENDING"
    order = PaperOutboxDispatcher(store, broker).dispatch_one(worker_id="w2", now_ns=6)
    assert order.status == "CANCEL_PENDING"
    assert broker.cancels == [("broker-c-1", "c-1")]
    assert store.outbox(command.outbox_id).state == "ACKNOWLEDGED"
    cancelled = store.apply_broker_event(
        broker="paper",
        client_order_id="c-1",
        event_id="cancel-ack",
        status="CANCELLED",
        sequence=1,
        fill_quantity=0,
        fill_price=None,
        execution_id=None,
        broker_order_id="broker-c-1",
        now_ns=7,
    )
    assert cancelled.status == "CANCELLED"


def test_cancel_exception_becomes_unknown_not_auto_retried(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    command = store.request_cancel("c-1", now_ns=5)
    broker = FakePaperBroker(cancel_error=TimeoutError())
    order = PaperOutboxDispatcher(store, broker).dispatch_one(worker_id="w2", now_ns=6)
    assert order.status == "UNKNOWN"
    assert store.outbox(command.outbox_id).state == "UNKNOWN"
    assert store.claim_next(worker_id="w3", now_ns=100) is None


def test_sqlite_event_chain_detects_tampering_and_file_permissions(tmp_path):
    path = tmp_path / "oms.sqlite3"
    store = DurableOMSStore(path)
    store.accept_intent(intent(), broker="paper", now_ns=1)
    if hasattr(path, "stat"):
        assert path.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(path) as db:
        db.execute("UPDATE oms_events SET payload_json='{}' WHERE sequence=1")
    with pytest.raises(OmsError, match="record hash mismatch"):
        store.verify_event_chain()


def test_adapter_mismatch_is_a_definitive_pre_dispatch_rejection(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    store.accept_intent(intent(), broker="zerodha", now_ns=1)
    broker = FakePaperBroker()  # Configured paper adapter cannot service a Zerodha command.
    with pytest.raises(OutboxError, match="does not match"):
        PaperOutboxDispatcher(store, broker).dispatch_one(worker_id="w", now_ns=2)
    assert broker.submits == []
    assert store.order("c-1").status == "REJECTED"
    assert store.claim_next(worker_id="w2", now_ns=3) is None


def test_dispatch_cannot_start_at_exact_lease_expiry_boundary(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    store.accept_intent(intent(), broker="paper", now_ns=1)
    command = store.claim_next(worker_id="w", now_ns=2, lease_ns=10)
    with pytest.raises(OutboxError, match="expired"):
        store.mark_dispatch_started(command.outbox_id, worker_id="w", now_ns=12)
    assert store.outbox(command.outbox_id).state == "CLAIMED"
    # Claim expiry is safe to reclaim because no external side effect began.
    reclaimed = store.claim_next(worker_id="w2", now_ns=12, lease_ns=10)
    assert reclaimed.state == "CLAIMED" and reclaimed.lease_owner == "w2"


def test_definitive_cancel_rejection_restores_working_state_without_claiming_cancelled(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    command = store.request_cancel("c-1", now_ns=5)
    claimed = store.claim_next(worker_id="cancel-worker", now_ns=6)
    assert claimed.outbox_id == command.outbox_id
    store.record_definitive_rejection(
        command.outbox_id, now_ns=7, broker_reason_code="broker_rejected_cancel"
    )
    assert store.outbox(command.outbox_id).state == "REJECTED"
    assert store.order("c-1").status == "WORKING"


def test_definitive_cancel_rejection_can_be_retried_only_by_new_explicit_request(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    first = store.request_cancel("c-1", now_ns=5)
    store.claim_next(worker_id="cancel-worker-1", now_ns=6)
    store.record_definitive_rejection(
        first.outbox_id, now_ns=7, broker_reason_code="broker_rejected_cancel"
    )
    second = store.request_cancel("c-1", now_ns=8)
    assert second.outbox_id == first.outbox_id
    assert second.state == "PENDING"
    assert store.order("c-1").status == "CANCEL_PENDING"
    assert store.verify_event_chain()["event_count"] >= 6


def test_unknown_cancel_cannot_be_retried_without_reconciliation(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    command = store.request_cancel("c-1", now_ns=5)
    store.claim_next(worker_id="cancel-worker", now_ns=6)
    store.mark_dispatch_started(command.outbox_id, worker_id="cancel-worker", now_ns=6)
    store.mark_unknown(command.outbox_id, now_ns=7, reason_code="timeout")
    with pytest.raises(OutboxError, match="must be reconciled"):
        store.request_cancel("c-1", now_ns=8)


def test_submission_acknowledgement_cannot_acknowledge_cancel_command(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    command = store.request_cancel("c-1", now_ns=5)
    store.claim_next(worker_id="cancel-worker", now_ns=6)
    store.mark_dispatch_started(command.outbox_id, worker_id="cancel-worker", now_ns=6)
    with pytest.raises(OutboxError, match="SUBMIT"):
        store.acknowledge_submission(command.outbox_id, "should-not-bind", now_ns=7)
    assert store.outbox(command.outbox_id).state == "DISPATCHING"
    assert store.order("c-1").status == "CANCEL_PENDING"


def test_cancel_rejection_race_does_not_roll_terminal_fill_back_to_working(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    command = store.request_cancel("c-1", now_ns=5)
    store.claim_next(worker_id="cancel-worker", now_ns=6)
    store.mark_dispatch_started(command.outbox_id, worker_id="cancel-worker", now_ns=6)
    filled = store.apply_broker_event(
        broker="paper",
        client_order_id="c-1",
        event_id="fill-race",
        status="FILLED",
        sequence=1,
        fill_quantity=10,
        fill_price="500",
        execution_id="exec-race",
        broker_order_id="broker-c-1",
        now_ns=7,
    )
    assert filled.status == "FILLED"
    store.record_definitive_rejection(
        command.outbox_id, now_ns=8, broker_reason_code="cancel_too_late_order_filled"
    )
    assert store.order("c-1").status == "FILLED"


def test_cancel_timeout_after_terminal_fill_preserves_known_terminal_order_state(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    command = store.request_cancel("c-1", now_ns=5)
    store.claim_next(worker_id="cancel-worker", now_ns=6)
    store.mark_dispatch_started(command.outbox_id, worker_id="cancel-worker", now_ns=6)
    store.apply_broker_event(
        broker="paper",
        client_order_id="c-1",
        event_id="fill-before-timeout",
        status="FILLED",
        sequence=1,
        fill_quantity=10,
        fill_price="500",
        execution_id="exec-before-timeout",
        broker_order_id="broker-c-1",
        now_ns=7,
    )
    store.mark_unknown(command.outbox_id, now_ns=8, reason_code="late_cancel_timeout")
    assert store.outbox(command.outbox_id).state == "UNKNOWN"
    assert store.order("c-1").status == "FILLED"


def test_late_submit_return_recovers_after_crash_and_lease_expiry_without_resubmit(tmp_path):
    path = tmp_path / "oms.sqlite3"
    store = DurableOMSStore(path)
    order_intent = intent()
    store.accept_intent(order_intent, broker="paper", now_ns=1)
    claimed = store.claim_next(worker_id="worker-1", now_ns=2, lease_ns=10)
    started = store.mark_dispatch_started(
        claimed.outbox_id, worker_id="worker-1", now_ns=3, dispatch_lease_ns=10
    )
    broker = FakePaperBroker()
    returned_id = broker.submit(order_intent, client_order_id="c-1")
    assert returned_id == "broker-c-1"

    # Simulate a crash after the broker returned but before its ID was committed.
    with pytest.raises(OmsError, match="single-writer"):
        DurableOMSStore(path)
    store.close()
    restarted = DurableOMSStore(path)
    assert restarted.claim_next(worker_id="worker-2", now_ns=14) is None
    assert restarted.outbox(started.outbox_id).state == "UNKNOWN"
    with pytest.raises(OutboxError, match="attempt identity"):
        restarted.acknowledge_submission(
            started.outbox_id,
            returned_id,
            now_ns=15,
            attempt=started.attempts + 1,
            worker_id="worker-1",
        )
    with pytest.raises(OutboxError, match="requires its attempt identity"):
        restarted.acknowledge_submission(started.outbox_id, returned_id, now_ns=15)

    recovered = restarted.acknowledge_submission(
        started.outbox_id,
        returned_id,
        now_ns=16,
        attempt=started.attempts,
        worker_id="worker-1",
    )
    assert recovered.status == "WORKING"
    assert recovered.broker_order_id == returned_id
    assert restarted.outbox(started.outbox_id).state == "ACKNOWLEDGED"
    event_count = restarted.verify_event_chain()["event_count"]
    assert restarted.acknowledge_submission(
        started.outbox_id,
        returned_id,
        now_ns=17,
        attempt=started.attempts,
        worker_id="worker-1",
    ) == recovered
    assert restarted.verify_event_chain()["event_count"] == event_count
    with pytest.raises(IdempotencyConflict, match="changes the bound"):
        restarted.acknowledge_submission(
            started.outbox_id,
            "different-broker-id",
            now_ns=18,
            attempt=started.attempts,
        )
    assert len(broker.submits) == 1
    assert restarted.claim_next(worker_id="worker-2", now_ns=19) is None


def test_unknown_submit_can_be_closed_by_authoritative_broker_query(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    store.accept_intent(intent(), broker="paper", now_ns=1)
    command = store.claim_next(worker_id="w", now_ns=2)
    store.mark_dispatch_started(command.outbox_id, worker_id="w", now_ns=3)
    store.mark_unknown(command.outbox_id, now_ns=4, reason_code="connection_lost")

    recovered = store.reconcile_submission(
        command.outbox_id, "broker-from-query", now_ns=5, evidence_id="query-event-1"
    )
    assert recovered.status == "WORKING"
    assert recovered.broker_order_id == "broker-from-query"
    assert store.outbox(command.outbox_id).state == "ACKNOWLEDGED"
    event_count = store.verify_event_chain()["event_count"]
    assert store.reconcile_submission(
        command.outbox_id, "broker-from-query", now_ns=6, evidence_id="query-event-1"
    ) == recovered
    assert store.verify_event_chain()["event_count"] == event_count


def test_unknown_cancel_reconciles_to_working_and_allows_new_cancel_attempt(tmp_path):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    first = store.request_cancel("c-1", now_ns=5)
    store.claim_next(worker_id="cancel-worker-1", now_ns=6)
    first_started = store.mark_dispatch_started(
        first.outbox_id, worker_id="cancel-worker-1", now_ns=6
    )
    store.mark_unknown(first.outbox_id, now_ns=7, reason_code="timeout")

    working = store.apply_broker_event(
        broker="paper",
        client_order_id="c-1",
        event_id="authoritative-working",
        status="WORKING",
        sequence=1,
        fill_quantity=0,
        fill_price=None,
        execution_id=None,
        broker_order_id="broker-c-1",
        now_ns=8,
    )
    assert working.status == "WORKING"
    store.reconcile_cancel(
        first.outbox_id,
        broker_status="WORKING",
        broker_order_id="broker-c-1",
        evidence_id="authoritative-working",
        now_ns=9,
    )
    assert store.outbox(first.outbox_id).state == "REJECTED"

    second = store.request_cancel("c-1", now_ns=10)
    assert second.outbox_id == first.outbox_id and second.state == "PENDING"
    store.claim_next(worker_id="cancel-worker-2", now_ns=11)
    second_started = store.mark_dispatch_started(
        second.outbox_id, worker_id="cancel-worker-2", now_ns=11
    )
    assert second_started.attempts == first_started.attempts + 1
    with pytest.raises(OutboxError, match="attempt identity"):
        store.acknowledge_cancel_request(
            first.outbox_id,
            now_ns=12,
            attempt=first_started.attempts,
            worker_id="cancel-worker-1",
        )
    assert store.outbox(first.outbox_id).state == "DISPATCHING"
    store.acknowledge_cancel_request(
        first.outbox_id,
        now_ns=13,
        attempt=second_started.attempts,
        worker_id="cancel-worker-2",
    )
    assert store.outbox(first.outbox_id).state == "ACKNOWLEDGED"


@pytest.mark.parametrize("terminal_status", ["CANCELLED", "EXPIRED"])
def test_late_fill_on_same_terminal_update_is_monotonic_and_full_fill_wins(
    tmp_path, terminal_status
):
    store = DurableOMSStore(tmp_path / "oms.sqlite3")
    _working_order(store)
    common = {
        "broker": "paper",
        "client_order_id": "c-1",
        "broker_order_id": "broker-c-1",
        "status": terminal_status,
    }
    terminal = store.apply_broker_event(
        **common,
        event_id=f"{terminal_status}-partial",
        sequence=1,
        fill_quantity=4,
        fill_price="499",
        execution_id=f"{terminal_status}-exec-1",
        now_ns=5,
    )
    assert terminal.status == terminal_status
    assert terminal.filled_quantity == 4

    late_fill = {
        **common,
        "event_id": f"{terminal_status}-late-fill",
        "sequence": 2,
        "fill_quantity": 6,
        "fill_price": "501",
        "execution_id": f"{terminal_status}-exec-2",
        "now_ns": 6,
    }
    filled = store.apply_broker_event(**late_fill)
    assert filled.status == "FILLED"
    assert filled.filled_quantity == 10
    assert Decimal(filled.average_fill_price) == Decimal("500.2")
    assert store.apply_broker_event(**late_fill) == filled
    with pytest.raises(OutboxError, match="invalid broker order status transition"):
        store.apply_broker_event(
            **common,
            event_id=f"{terminal_status}-too-late",
            sequence=3,
            fill_quantity=0,
            fill_price=None,
            execution_id=None,
            now_ns=7,
        )
