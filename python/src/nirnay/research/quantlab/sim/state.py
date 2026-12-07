"""Immutable simulation state and its deterministic content hash."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from .events import ExecutionReport, SimBookLevel, UnmarkedResidual, digest, to_jsonable
from .execution.base import BaselineParams

_ACTIVE_STATUSES = frozenset({"pending_new", "working", "partially_filled", "pending_cancel"})


def frozen_map(items: Mapping[Any, Any] | None = None) -> Mapping[Any, Any]:
    """Return a sorted, read-only copy of a mapping."""
    if not items:
        return MappingProxyType({})
    return MappingProxyType(dict(sorted(items.items(), key=lambda pair: str(pair[0]))))


def _levels_map(levels: tuple[SimBookLevel, ...]) -> dict[Decimal, int]:
    return {level.price: level.quantity for level in levels}


def _increments(
    previous: dict[Decimal, int], current: dict[Decimal, int]
) -> tuple[tuple[Decimal, int], ...]:
    rows = [
        (price, quantity - previous.get(price, 0))
        for price, quantity in current.items()
        if quantity > previous.get(price, 0)
    ]
    return tuple(sorted((price, amount) for price, amount in rows if amount > 0))


@dataclass(frozen=True, slots=True)
class QueueState:
    """Displayed queue ahead of a resting order, with a high-water ceiling."""

    ahead: int = 0
    high_water: int = 0

    def __post_init__(self) -> None:
        for name in ("ahead", "high_water"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class BookState:
    """Full displayed book plus the net new liquidity of the latest update."""

    bids: tuple[SimBookLevel, ...] = ()
    asks: tuple[SimBookLevel, ...] = ()
    new_bid_liquidity: tuple[tuple[Decimal, int], ...] = ()
    new_ask_liquidity: tuple[tuple[Decimal, int], ...] = ()
    last_update_ns: int = 0
    depth_granularity: str = "mbp"

    def apply_snapshot(
        self,
        bids: tuple[SimBookLevel, ...],
        asks: tuple[SimBookLevel, ...],
        update_ns: int,
        depth_granularity: str,
    ) -> BookState:
        """Replace displayed levels and derive positive-only new increments."""
        bid_increments = _increments(_levels_map(self.bids), _levels_map(bids))
        ask_increments = _increments(_levels_map(self.asks), _levels_map(asks))
        return BookState(
            bids=bids,
            asks=asks,
            new_bid_liquidity=bid_increments,
            new_ask_liquidity=ask_increments,
            last_update_ns=update_ns,
            depth_granularity=depth_granularity,
        )

    def apply_delta(
        self, side: str, updates: tuple[SimBookLevel, ...], update_ns: int, depth_granularity: str
    ) -> BookState:
        """Apply one-sided level updates with positive-only new increments."""
        current = _levels_map(self.bids if side == "bid" else self.asks)
        increments = _increments(current, _levels_map(updates))
        for level in updates:
            if level.quantity == 0:
                current.pop(level.price, None)
            else:
                current[level.price] = level.quantity
        rebuilt = tuple(
            sorted(
                (SimBookLevel(price, quantity) for price, quantity in current.items()),
                key=lambda level: level.price,
                reverse=side == "bid",
            )
        )
        if side == "bid":
            return BookState(
                bids=rebuilt,
                asks=self.asks,
                new_bid_liquidity=increments,
                new_ask_liquidity=(),
                last_update_ns=update_ns,
                depth_granularity=depth_granularity,
            )
        return BookState(
            bids=self.bids,
            asks=rebuilt,
            new_bid_liquidity=(),
            new_ask_liquidity=increments,
            last_update_ns=update_ns,
            depth_granularity=depth_granularity,
        )

    def displayed(self, side: str) -> dict[Decimal, int]:
        """Return the displayed levels for one side."""
        return _levels_map(self.bids if side == "bid" else self.asks)


@dataclass(frozen=True, slots=True)
class MarkState:
    """A mark derived from an explicit two-sided book or trade observation."""

    price: Decimal
    mark_time_ns: int
    source_event_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.price, Decimal) or not self.price.is_finite() or self.price <= 0:
            raise ValueError("mark price must be a positive finite Decimal")
        if type(self.mark_time_ns) is not int or self.mark_time_ns <= 0:
            raise ValueError("mark_time_ns must be a positive integer")
        if not isinstance(self.source_event_id, str) or not self.source_event_id:
            raise ValueError("source_event_id is required")


@dataclass(frozen=True, slots=True)
class CalendarAdmission:
    """One explicit calendar-backed availability window for deterministic replay."""

    venue: str
    instrument_id: str
    session_id: str
    calendar_revision: str
    source_class: str
    valid_from_ns: int
    valid_to_ns: int

    def __post_init__(self) -> None:
        if self.venue != "NSE" or not self.instrument_id:
            raise ValueError("calendar admission requires NSE and an instrument scope")
        if not self.session_id or not self.calendar_revision:
            raise ValueError("calendar session identity and revision are required")
        if self.source_class not in {"verified_calendar", "synthetic_test_calendar"}:
            raise ValueError("calendar admission source is not verified or labelled synthetic")
        if (
            type(self.valid_from_ns) is not int
            or type(self.valid_to_ns) is not int
            or not 0 < self.valid_from_ns < self.valid_to_ns
        ):
            raise ValueError("calendar admission interval is invalid")

    @classmethod
    def for_nse_session(
        cls, calendar: Any, market_date: str, *, instrument_id: str = "*"
    ) -> CalendarAdmission:
        """Bind a verified trading date to declared NSE normal-session hours."""
        from datetime import datetime, time
        from zoneinfo import ZoneInfo

        from verified_calendar import VerifiedSessionCalendar

        if not isinstance(calendar, VerifiedSessionCalendar):
            raise ValueError("a VerifiedSessionCalendar is required")
        if (
            calendar.exchange != "NSE"
            or calendar.segment != "NSE_EQ"
            or calendar.timezone not in {"Asia/Kolkata", "Asia/Calcutta"}
            or market_date not in calendar.sessions
        ):
            raise ValueError("verified calendar does not cover this NSE session")
        local_date = datetime.fromisoformat(market_date).date()
        zone = ZoneInfo("Asia/Kolkata")
        opened = datetime.combine(local_date, time(9, 15), zone)
        closed = datetime.combine(local_date, time(15, 30), zone)
        return cls(
            venue="NSE",
            instrument_id=instrument_id,
            session_id=f"NSE_EQ|{market_date}|NORMAL_OPEN",
            calendar_revision=calendar.capture_manifest_digest,
            source_class="verified_calendar",
            valid_from_ns=int(opened.timestamp() * 1_000_000_000),
            valid_to_ns=int(closed.timestamp() * 1_000_000_000),
        )


@dataclass(frozen=True, slots=True)
class MarketStatusState:
    """One declared status interval; absence/expiry never proves availability."""

    status: str
    effective_from_ns: int
    effective_until_ns: int | None = None
    origin_class: str = "unknown"

    def __post_init__(self) -> None:
        if self.status not in {
            "halt",
            "circuit",
            "resume",
            "open",
            "closed",
            "suspended",
            "unknown",
        }:
            raise ValueError("unsupported market status")
        if type(self.effective_from_ns) is not int or self.effective_from_ns <= 0:
            raise ValueError("effective_from_ns must be a positive integer")
        if self.effective_until_ns is not None and (
            type(self.effective_until_ns) is not int
            or self.effective_until_ns < self.effective_from_ns
        ):
            raise ValueError("effective_until_ns must not precede effective_from_ns")

    def status_at(self, ns: int) -> str:
        """Resolve a half-open interval, failing closed outside its coverage."""
        if ns < self.effective_from_ns:
            return "not_yet_effective"
        if self.effective_until_ns is not None and ns >= self.effective_until_ns:
            return "stale_status"
        if self.status in {"open", "resume"} and self.origin_class not in {
            "exchange_event",
            "raw_wire_frame",
            "sdk_callback",
        }:
            return "unverified_status"
        return self.status


@dataclass(frozen=True, slots=True)
class OrderState:
    """Lifecycle of one simulated order, advanced only by typed events."""

    client_order_id: str
    venue: str
    instrument_id: str
    side: str
    quantity: int
    remaining: int
    limit_price: Decimal
    created_ns: int
    activates_ns: int
    expires_ns: int
    venue_order_id: str | None = None
    status: str = "pending_new"
    acknowledged: bool = False
    announced: bool = False
    cancel_effective_ns: int | None = None
    last_reason: str | None = None

    @property
    def active(self) -> bool:
        """Return whether the order can still trade."""
        return self.remaining > 0 and self.status in _ACTIVE_STATUSES


@dataclass(frozen=True, slots=True)
class ExposureState:
    """One net instrument exposure with a time basis for research charges."""

    instrument: str
    side: str
    quantity: int
    notional: Decimal
    opened_ns: int
    accrued_to_ns: int

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, str) or not self.instrument:
            raise ValueError("exposure instrument is required")
        if self.side not in {"long", "short"}:
            raise ValueError("exposure side must be long or short")
        if type(self.quantity) is not int or self.quantity <= 0:
            raise ValueError("exposure quantity must be a positive integer")
        if not isinstance(self.notional, Decimal) or not self.notional.is_finite():
            raise ValueError("exposure notional must be a finite Decimal")
        if self.notional < 0:
            raise ValueError("exposure notional cannot be negative")
        for name in ("opened_ns", "accrued_to_ns"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.accrued_to_ns < self.opened_ns:
            raise ValueError("accrued_to_ns cannot precede opened_ns")


@dataclass(frozen=True, slots=True)
class ChargeRecord:
    """One research-only borrow or funding charge derived from held exposure."""

    instrument: str
    kind: str
    amount: Decimal
    held_ns: int
    as_of_ns: int
    rate_bps_per_day: Decimal
    assumption: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, str) or not self.instrument:
            raise ValueError("charge instrument is required")
        if self.kind not in {"borrow", "funding"}:
            raise ValueError("charge kind must be borrow or funding")
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite() or self.amount < 0:
            raise ValueError("charge amount must be a non-negative finite Decimal")
        for name in ("held_ns", "as_of_ns"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(self.rate_bps_per_day, Decimal) or not self.rate_bps_per_day.is_finite():
            raise ValueError("rate_bps_per_day must be a finite Decimal")
        if self.assumption is not None and not isinstance(self.assumption, str):
            raise ValueError("assumption must be a string or None")


@dataclass(frozen=True, slots=True)
class RiskBudgets:
    """Notional, gross and participation ceilings used by the reducer."""

    max_notional: Decimal = Decimal("1000000")
    max_gross_exposure: Decimal = Decimal("1000000")
    max_participation: Decimal = Decimal("0.10")

    def __post_init__(self) -> None:
        for name in ("max_notional", "max_gross_exposure", "max_participation"):
            value = getattr(self, name)
            if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
                raise ValueError(f"{name} must be a positive finite Decimal")
        if self.max_participation > Decimal("1"):
            raise ValueError("max_participation cannot exceed 1")


@dataclass(frozen=True, slots=True)
class SimState:
    """Complete immutable simulation state; no wall clock and no floats."""

    cash: Decimal
    starting_cash: Decimal
    params: BaselineParams
    positions: Mapping[str, int] = MappingProxyType({})
    books: Mapping[tuple[str, str], BookState] = MappingProxyType({})
    queues: Mapping[tuple[str, str], QueueState] = MappingProxyType({})
    orders: Mapping[str, OrderState] = MappingProxyType({})
    marks: Mapping[str, MarkState] = MappingProxyType({})
    fills: tuple[ExecutionReport, ...] = ()
    execution_report_digests: Mapping[str, str] = MappingProxyType({})
    risk_budgets: RiskBudgets = RiskBudgets()
    market_status: Mapping[tuple[str, str], MarketStatusState] = MappingProxyType({})
    calendar_admissions: tuple[CalendarAdmission, ...] = ()
    effective_configs: Mapping[str, tuple[tuple[int, str], ...]] = MappingProxyType({})
    unmarked_residual: tuple[UnmarkedResidual, ...] = ()
    consumed_event_ids: tuple[str, ...] = ()
    latency_seed: int = 0
    exposures: Mapping[str, ExposureState] = MappingProxyType({})
    charges: tuple[ChargeRecord, ...] = ()
    borrow_cost: Decimal = Decimal("0")
    funding_cost: Decimal = Decimal("0")
    tick_rows: Mapping[str, tuple[tuple[int, Decimal], ...]] = MappingProxyType({})

    def __post_init__(self) -> None:
        if not isinstance(self.cash, Decimal) or not self.cash.is_finite():
            raise ValueError("cash must be a finite Decimal")
        if self.cash < 0:
            raise ValueError("cash cannot be negative")
        if not isinstance(self.starting_cash, Decimal) or self.starting_cash <= 0:
            raise ValueError("starting_cash must be a positive finite Decimal")
        if not isinstance(self.params, BaselineParams):
            raise ValueError("params must be a BaselineParams")
        if type(self.latency_seed) is not int:
            raise ValueError("latency_seed must be an integer")
        for name in ("borrow_cost", "funding_cost"):
            if not isinstance(getattr(self, name), Decimal) or not getattr(self, name).is_finite():
                raise ValueError(f"{name} must be a finite Decimal")
        if not isinstance(self.calendar_admissions, tuple) or any(
            not isinstance(item, CalendarAdmission) for item in self.calendar_admissions
        ):
            raise ValueError("calendar_admissions must be typed immutable windows")
        identities = [
            (item.venue, item.instrument_id, item.session_id)
            for item in self.calendar_admissions
        ]
        if len(identities) != len(set(identities)):
            raise ValueError("duplicate calendar session scope")
        for index, left in enumerate(self.calendar_admissions):
            for right in self.calendar_admissions[index + 1 :]:
                if (left.venue, left.instrument_id) == (right.venue, right.instrument_id) and (
                    left.valid_from_ns < right.valid_to_ns
                    and right.valid_from_ns < left.valid_to_ns
                ):
                    raise ValueError("calendar admission scopes overlap")

    def updated(self, **changes: Any) -> SimState:
        """Return a new state with selected fields replaced and maps frozen.

        ``replace`` re-runs ``__post_init__``, so an invalid change is refused
        before it can reach replay state.
        """
        applied: dict[str, Any] = dict(changes)
        for name in (
            "positions",
            "books",
            "queues",
            "orders",
            "marks",
            "execution_report_digests",
            "market_status",
            "effective_configs",
            "exposures",
            "tick_rows",
        ):
            if name in applied:
                applied[name] = frozen_map(applied[name])
        updated: SimState = replace(self, **applied)
        return updated


def empty_state(
    starting_cash: Decimal,
    params: BaselineParams,
    risk_budgets: RiskBudgets | None = None,
    *,
    latency_seed: int = 0,
) -> SimState:
    """Build the initial state for a replay run."""
    return SimState(
        cash=starting_cash,
        starting_cash=starting_cash,
        params=params,
        risk_budgets=risk_budgets or RiskBudgets(),
        latency_seed=latency_seed,
    )


def queue_key(venue: str, client_order_id: str) -> tuple[str, str]:
    """Return the venue-scoped queue key for an order."""
    return venue, client_order_id


def book_key(venue: str, instrument_id: str) -> tuple[str, str]:
    """Return the venue-scoped book key for an instrument."""
    return venue, instrument_id


def state_hash(state: SimState) -> str:
    """Return the deterministic SHA-256 of the canonical state representation."""
    return digest(to_jsonable(state))
