"""Authorization-bound durable Upstox dispatch and broker reconciliation.

Only the ``offline-test`` environment is admitted. The HTTP client independently
requires an explicit mock transport, so this module cannot enable real-money or
external sandbox writes. Unknown external outcomes are resolved by reads, never
by blind write retries.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any, Protocol

from ...instrument_identity import ResolutionProof, verify_resolution_proof
from .durable_oms import DurableOMSStore, DurableOrder, OutboxCommand, OutboxError
from .live_auth import (
    AuthorizationError,
    AuthorizationUseLedger,
    VerifiedAuthorization,
)
from .oms import BrokerOrderIntent
from .upstox_execution import (
    DefinitiveBrokerRejection,
    PreparedUpstoxOrder,
    ReconciliationError,
    ReconciliationSnapshot,
    UpstoxExecutionClient,
    UpstoxExecutionError,
    upstox_order_contract_sha256,
)


class AuthorizationProvider(Protocol):
    def __call__(self, client_order_id: str) -> VerifiedAuthorization: ...


class ConfiguredUpstoxBroker:
    """The sole adapter between the central outbox and the private HTTP writes."""

    broker_id = "upstox"

    def __init__(self, client: UpstoxExecutionClient) -> None:
        if not isinstance(client, UpstoxExecutionClient):
            raise TypeError("ConfiguredUpstoxBroker requires an UpstoxExecutionClient")
        self._client = client

    @property
    def account_id(self) -> str:
        return self._client.account_id

    def prepare_submission(
        self, intent: BrokerOrderIntent, *, known_at_ns: int, now_ns: int
    ) -> PreparedUpstoxOrder:
        return self._client.prepare_submission(
            intent, known_at_ns=known_at_ns, now_ns=now_ns
        )

    def _submit_for_outbox(
        self,
        authorization: Any,
        prepared: PreparedUpstoxOrder,
        *,
        now_ns: int,
    ) -> str:
        return self._client._submit_authorized(
            authorization, prepared, now_ns=now_ns
        )

    def _cancel_for_outbox(
        self,
        authorization: Any,
        intent: BrokerOrderIntent,
        broker_order_id: str,
        *,
        now_ns: int,
    ) -> None:
        self._client._cancel_authorized(
            authorization, intent, broker_order_id, now_ns=now_ns
        )

    def query_submission(
        self, *, client_order_id: str
    ) -> ReconciliationSnapshot | None:
        return self._client.find_submission_by_tag(client_order_id)

    def query_order(
        self, broker_order_id: str, *, client_order_id: str
    ) -> ReconciliationSnapshot:
        snapshot = self._client.reconcile_order(broker_order_id)
        if snapshot.latest_order.tag != client_order_id:
            raise ReconciliationError("query_order", "order_tag_mismatch")
        return snapshot

    def validate_snapshot(
        self,
        intent: BrokerOrderIntent,
        snapshot: ReconciliationSnapshot,
        dispatch_context: Mapping[str, Any] | None,
    ) -> None:
        if not isinstance(dispatch_context, Mapping) or dispatch_context.get(
            "schema_version"
        ) != 1:
            raise ReconciliationError("reconcile", "dispatch_identity_context_missing")
        try:
            proof = ResolutionProof(**dispatch_context["resolution_proof"])
            verify_resolution_proof(proof, self._client.instrument_resolver.revision)
        except Exception as exc:
            raise ReconciliationError(
                "reconcile", "dispatch_identity_proof_unavailable_or_invalid"
            ) from exc
        latest = snapshot.latest_order
        expected_price = (
            Decimal(0) if intent.order_type == "market" else intent.limit_price
        )
        expected = {
            "tag": intent.client_order_id,
            "instrument_token": proof.provider_instrument_id,
            "transaction_type": intent.side.upper(),
            "product": intent.product,
            "order_type": intent.order_type.upper(),
            "validity": intent.time_in_force.upper(),
            "quantity": intent.quantity,
            "price": expected_price,
            "exchange": proof.exchange,
        }
        for name, value in expected.items():
            if getattr(latest, name) != value:
                raise ReconciliationError(
                    "reconcile", f"authorized_order_identity_mismatch:{name}"
                )
        if (
            proof.canonical_instrument_id != intent.instrument_id
            or latest.is_amo is not False
            or latest.trigger_price not in {None, Decimal(0)}
            or latest.product not in {"D", "I"}
        ):
            raise ReconciliationError(
                "reconcile", "authorized_order_contract_mismatch"
            )
        listings = [
            row
            for row in self._client.instrument_resolver.revision.records
            if row.record_kind == "LISTING"
            and row.payload_digest == proof.listing_observation_digest
            and row.payload.get("listing_id") == proof.listing_id
        ]
        if len(listings) != 1 or latest.trading_symbol != listings[0].payload.get(
            "trading_symbol"
        ):
            raise ReconciliationError("reconcile", "broker_listing_identity_mismatch")


class LiveOutboxDispatcher:
    """Single-writer authorized dispatcher admitted only for offline qualification."""

    def __init__(
        self,
        store: DurableOMSStore,
        adapter: ConfiguredUpstoxBroker,
        *,
        permit_ledger: AuthorizationUseLedger,
        authorization_provider: AuthorizationProvider,
        known_at_provider: Callable[[int], int],
        environment: str = "offline-test",
    ) -> None:
        if environment != "offline-test":
            raise OutboxError(
                "LIVE_ROUTING_HARD_DISABLED: external writes require separate qualification"
            )
        if not isinstance(adapter, ConfiguredUpstoxBroker):
            raise TypeError("a configured Upstox broker is required")
        if not callable(authorization_provider) or not callable(known_at_provider):
            raise TypeError("authorization and registry-knowledge providers are required")
        self.store = store
        self.adapter = adapter
        self.permit_ledger = permit_ledger
        self.authorization_provider = authorization_provider
        self.known_at_provider = known_at_provider
        self.environment = environment

    @staticmethod
    def _intent(raw: dict[str, Any]) -> BrokerOrderIntent:
        values = dict(raw)
        values["limit_price"] = (
            None if values["limit_price"] is None else Decimal(values["limit_price"])
        )
        intent = BrokerOrderIntent(**values)
        intent.validate()
        return intent

    def _order_hash(self, intent: BrokerOrderIntent) -> str:
        return upstox_order_contract_sha256(
            intent, account_id=self.adapter.account_id
        )

    def _reject(self, command: OutboxCommand, now_ns: int, reason: str) -> DurableOrder:
        self.store.record_definitive_rejection(
            command.outbox_id, now_ns=now_ns, broker_reason_code=reason
        )
        order = self.store.order(command.client_order_id)
        assert order is not None
        return order

    def _authorization_for_submit(
        self, intent: BrokerOrderIntent, now_ns: int
    ) -> Any:
        authorization = self.authorization_provider(intent.client_order_id)
        return self.permit_ledger.consume_for_dispatch(
            authorization,
            client_order_id=intent.client_order_id,
            order_contract_sha256=self._order_hash(intent),
            now_utc_ns=now_ns,
        )

    def _authorization_for_cancel(
        self, intent: BrokerOrderIntent, now_ns: int
    ) -> Any:
        authorization = self.authorization_provider(intent.client_order_id)
        return self.permit_ledger.consume_for_cancel(
            authorization,
            client_order_id=intent.client_order_id,
            order_contract_sha256=self._order_hash(intent),
            now_utc_ns=now_ns,
        )

    def dispatch_one(self, *, worker_id: str, now_ns: int) -> DurableOrder | None:
        command = self.store.claim_next(worker_id=worker_id, now_ns=now_ns)
        if command is None:
            return None
        if command.broker != self.adapter.broker_id:
            self._reject(command, now_ns + 1, "adapter_mismatch")
            raise OutboxError("outbox command does not match the configured broker adapter")
        if command.command_type == "SUBMIT":
            return self._dispatch_submit(command, worker_id=worker_id, now_ns=now_ns)
        if command.command_type == "CANCEL":
            return self._dispatch_cancel(command, worker_id=worker_id, now_ns=now_ns)
        self._reject(command, now_ns + 1, "unsupported_command")
        raise OutboxError("unsupported outbox command")

    def _dispatch_submit(
        self, command: OutboxCommand, *, worker_id: str, now_ns: int
    ) -> DurableOrder:
        try:
            intent = self._intent(command.payload)
            known_at_ns = self.known_at_provider(now_ns)
            prepared = self.adapter.prepare_submission(
                intent, known_at_ns=known_at_ns, now_ns=now_ns
            )
        except Exception as exc:
            reason = (
                exc.reason_code
                if isinstance(exc, DefinitiveBrokerRejection)
                else "submission_preflight_failed"
            )
            return self._reject(command, now_ns + 1, reason)
        started = self.store.mark_dispatch_started(
            command.outbox_id,
            worker_id=worker_id,
            now_ns=now_ns,
            dispatch_context=prepared.dispatch_context(),
        )
        try:
            authorization = self._authorization_for_submit(intent, now_ns)
        except (AuthorizationError, KeyError, TypeError, ValueError):
            return self._reject(command, now_ns + 1, "authorization_denied")
        except Exception:
            return self._reject(command, now_ns + 1, "authorization_unavailable")
        try:
            broker_order_id = self.adapter._submit_for_outbox(
                authorization, prepared, now_ns=now_ns
            )
        except DefinitiveBrokerRejection as exc:
            return self._reject(command, now_ns + 1, exc.reason_code)
        except Exception as exc:
            reason = (
                exc.reason_code
                if isinstance(exc, UpstoxExecutionError)
                else type(exc).__name__
            )
            self.store.mark_unknown(
                command.outbox_id, now_ns=now_ns + 1, reason_code=reason
            )
            order = self.store.order(intent.client_order_id)
            assert order is not None
            return order
        return self.store.acknowledge_submission(
            command.outbox_id,
            broker_order_id,
            now_ns=now_ns + 1,
            attempt=started.attempts,
            worker_id=worker_id,
        )

    def _dispatch_cancel(
        self, command: OutboxCommand, *, worker_id: str, now_ns: int
    ) -> DurableOrder:
        order = self.store.order(command.client_order_id)
        broker_order_id = command.payload.get("broker_order_id")
        submit = self.store.command_for_order(command.client_order_id, "SUBMIT")
        if (
            order is None
            or submit is None
            or submit.dispatch_context is None
            or not isinstance(broker_order_id, str)
            or broker_order_id != order.broker_order_id
        ):
            return self._reject(command, now_ns + 1, "cancel_identity_context_missing")
        intent = self._intent(order.intent)
        started = self.store.mark_dispatch_started(
            command.outbox_id,
            worker_id=worker_id,
            now_ns=now_ns,
            dispatch_context=submit.dispatch_context,
        )
        try:
            authorization = self._authorization_for_cancel(intent, now_ns)
        except (AuthorizationError, KeyError, TypeError, ValueError):
            return self._reject(command, now_ns + 1, "authorization_denied")
        except Exception:
            return self._reject(command, now_ns + 1, "authorization_unavailable")
        try:
            self.adapter._cancel_for_outbox(
                authorization, intent, broker_order_id, now_ns=now_ns
            )
        except DefinitiveBrokerRejection as exc:
            return self._reject(command, now_ns + 1, exc.reason_code)
        except Exception as exc:
            reason = (
                exc.reason_code
                if isinstance(exc, UpstoxExecutionError)
                else type(exc).__name__
            )
            self.store.mark_unknown(
                command.outbox_id, now_ns=now_ns + 1, reason_code=reason
            )
            current = self.store.order(command.client_order_id)
            assert current is not None
            return current
        self.store.acknowledge_cancel_request(
            command.outbox_id,
            now_ns=now_ns + 1,
            attempt=started.attempts,
            worker_id=worker_id,
        )
        current = self.store.order(command.client_order_id)
        assert current is not None
        return current

    def reconcile_one(self, client_order_id: str, *, now_ns: int) -> DurableOrder | None:
        """Apply only a consistent broker snapshot; unresolved states stay contained."""

        order = self.store.order(client_order_id)
        if order is None:
            return None
        submit = self.store.command_for_order(client_order_id, "SUBMIT")
        cancel = self.store.command_for_order(client_order_id, "CANCEL")
        if submit is None:
            raise OutboxError("order has no durable submission command")
        snapshot: ReconciliationSnapshot | None
        if order.broker_order_id is None:
            if submit.state != "UNKNOWN":
                return order
            snapshot = self.adapter.query_submission(client_order_id=client_order_id)
        else:
            snapshot = self.adapter.query_order(
                order.broker_order_id, client_order_id=client_order_id
            )
        if snapshot is None or not snapshot.consistent:
            return order
        self.adapter.validate_snapshot(order_intent := self._intent(order.intent), snapshot, submit.dispatch_context)
        if order.broker_order_id is None:
            self.store.reconcile_submission(
                submit.outbox_id,
                snapshot.order_id,
                now_ns=now_ns,
                evidence_id=snapshot.history[-1].event_id,
            )
        self._apply_snapshot(client_order_id, snapshot, now_ns=now_ns)
        current = self.store.order(client_order_id)
        assert current is not None
        if cancel is not None and cancel.state == "UNKNOWN":
            if current.status not in {
                "WORKING",
                "PARTIALLY_FILLED",
                "CANCEL_PENDING",
                "FILLED",
                "CANCELLED",
                "EXPIRED",
            }:
                return current
            self.store.reconcile_cancel(
                cancel.outbox_id,
                broker_status=current.status,
                broker_order_id=snapshot.order_id,
                evidence_id=snapshot.history[-1].event_id,
                now_ns=now_ns + 1,
            )
            current = self.store.order(client_order_id)
            assert current is not None
        # Keep the validated local intent referenced explicitly in this boundary.
        assert order_intent.client_order_id == client_order_id
        return current

    def _apply_snapshot(
        self,
        client_order_id: str,
        snapshot: ReconciliationSnapshot,
        *,
        now_ns: int,
    ) -> None:
        if not snapshot.consistent:
            raise ReconciliationError("apply_snapshot", "snapshot_is_unresolved")
        previous_filled = 0
        trade_index = 0
        for event in snapshot.history:
            order = event.order
            delta = order.filled_quantity - previous_filled
            if delta < 0:
                raise ReconciliationError("apply_snapshot", "cumulative_fill_rewound")
            executions = []
            execution_quantity = 0
            execution_value = Decimal(0)
            while execution_quantity < delta:
                if trade_index >= len(snapshot.trades):
                    raise ReconciliationError(
                        "apply_snapshot", "order_fill_has_no_trade_evidence"
                    )
                trade = snapshot.trades[trade_index]
                executions.append(trade)
                execution_quantity += trade.quantity
                execution_value += trade.price * trade.quantity
                trade_index += 1
                if execution_quantity > delta:
                    raise ReconciliationError(
                        "apply_snapshot", "trade_does_not_align_with_order_transition"
                    )
            identifiers = tuple(item.trade_id for item in executions)
            average = (
                None
                if not executions
                else format(execution_value / execution_quantity, "f")
            )
            self.store.apply_broker_event(
                broker="upstox",
                client_order_id=client_order_id,
                event_id=event.event_id,
                status=order.oms_status,
                sequence=event.sequence,
                fill_quantity=delta,
                fill_price=average,
                execution_id=identifiers[0] if len(identifiers) == 1 else None,
                execution_ids=identifiers,
                broker_order_id=snapshot.order_id,
                now_ns=now_ns,
            )
            previous_filled = order.filled_quantity
        if trade_index != len(snapshot.trades):
            raise ReconciliationError(
                "apply_snapshot", "not_all_trade_evidence_was_projected"
            )
        projected = self.store.order(client_order_id)
        if projected is None or projected.filled_quantity != snapshot.traded_quantity:
            raise ReconciliationError("apply_snapshot", "projected_fill_mismatch")
