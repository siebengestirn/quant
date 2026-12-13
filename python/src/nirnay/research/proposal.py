"""Broker-neutral strategy proposal values; no execution or financial authority."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
from typing import Protocol

from nirnay.research.market import MarketEvent, canonical_bytes


@dataclass(frozen=True, slots=True)
class ProposalContext:
    """Read-only strategy-input snapshot, never an authoritative account state."""

    position_quantity: int
    has_open_order: bool
    cash: Decimal


@dataclass(frozen=True, slots=True)
class OrderProposal:
    """One proposed action for independent C++ validation, not a risk permit."""

    client_order_id: str
    instrument_id: str
    side: str
    quantity: int
    limit_price: Decimal
    time_in_force_ns: int = 60_000_000_000

    def validate(self) -> None:
        if not self.client_order_id or not self.instrument_id:
            raise ValueError("proposal identity is required")
        if self.side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if type(self.quantity) is not int or self.quantity <= 0:
            raise ValueError("quantity must be a positive integer")
        if (
            not isinstance(self.limit_price, Decimal)
            or not self.limit_price.is_finite()
            or self.limit_price <= 0
        ):
            raise ValueError("limit_price must be a positive finite Decimal")
        if type(self.time_in_force_ns) is not int or self.time_in_force_ns <= 0:
            raise ValueError("time_in_force must be positive nanoseconds")


def cost_assumptions_digest(costs: object) -> str:
    """Digest declared research assumptions without executing their model."""
    if is_dataclass(costs) and not isinstance(costs, type):
        body: object = asdict(costs)
    elif isinstance(costs, dict):
        body = costs
    else:
        raise ValueError("cost assumptions must be a dataclass or object")
    return hashlib.sha256(canonical_bytes(body)).hexdigest()


class ProposalStrategy(Protocol):
    strategy_id: str

    def on_event(
        self, event: MarketEvent, context: ProposalContext
    ) -> OrderProposal | None: ...
