"""Deterministic daily paper-trading runner over explicit daily bars.

Targets are Decimal weights decided at a bar date close and submitted for
execution at the next bar date open. Every order quantity, mark and liquidity
cap is derived only from information available at the decision close. The
execution open is used only for fill price, price-band gating and binary
all-or-nothing cash affordability; it never resizes a submitted order. A
decision-day state can be exported as a content-addressed ``PaperCheckpoint``
and resumed without replaying or mutating already durable transitions.
Accounting is Decimal-exact, long-only, and fail-closed: a missing mark, a
missing execution bar, duplicate bars, or a target without a subsequent bar
date raises before a transition is committed. This module contacts no provider
or broker and grants no execution authority.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from nirnay.finance.charges import (
    CHARGE_TYPES,
    ESTIMATED,
    MAX_INT64,
    ChargeBreakdown,
    ChargeContext,
    ChargeSchedule,
    dp_settlement_key,
)
from nirnay.research.experiments.schema import content_hash

_EPOCH = date(1970, 1, 1)
_DAY_NS = 86_400_000_000_000
_ZERO = Decimal("0")


class ExecutionModel(StrEnum):
    """Named execution timing model for the paper runner."""

    DECISION_CLOSE_NEXT_OPEN_V1 = "decision_close_next_open_v1"


def _decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError(f"{field} must be a Decimal")
    return Decimal(value)


def _logical_time_ns(day: date) -> int:
    return (day - _EPOCH).days * _DAY_NS


@dataclass(frozen=True, slots=True)
class DailyBar:
    """One explicit daily OHLC observation for one instrument."""

    instrument_id: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.instrument_id, str)
            or not self.instrument_id.strip()
        ):
            raise ValueError("instrument_id must be a non-empty string")
        if isinstance(self.trade_date, datetime) or not isinstance(
            self.trade_date, date
        ):
            raise ValueError("trade_date must be a calendar date")
        for name in ("open", "high", "low", "close"):
            price = _decimal(getattr(self, name), name)
            if not price.is_finite() or price <= 0:
                raise ValueError(f"{name} must be positive and finite")
            object.__setattr__(self, name, price)
        if self.high < max(self.open, self.close) or self.low > min(
            self.open, self.close
        ):
            raise ValueError("high and low must bracket open and close")
        if self.volume is not None and (
            isinstance(self.volume, bool)
            or not isinstance(self.volume, int)
            or self.volume < 0
        ):
            raise ValueError("volume must be a non-negative integer or None")


@dataclass(frozen=True, slots=True)
class PaperConfig:
    """Starting cash, execution model and per-side paper cost assumptions."""

    starting_cash: Decimal
    fee_bps: Decimal = Decimal("2")
    spread_bps: Decimal = Decimal("1")
    impact_bps: Decimal = Decimal("1")
    participation_numerator: int = 1
    participation_denominator: int = 1
    max_open_gap_bps: int | None = None
    charge_schedule: ChargeSchedule | None = None
    expected_schedule_version: int | None = None
    expected_schedule_digest: str | None = None
    execution_model: ExecutionModel = (
        ExecutionModel.DECISION_CLOSE_NEXT_OPEN_V1
    )

    def __post_init__(self) -> None:
        cash = _decimal(self.starting_cash, "starting_cash")
        if not cash.is_finite() or cash <= 0:
            raise ValueError("starting_cash must be positive and finite")
        object.__setattr__(self, "starting_cash", cash)
        for name in ("fee_bps", "spread_bps", "impact_bps"):
            rate = _decimal(getattr(self, name), name)
            if not rate.is_finite() or rate < 0:
                raise ValueError(f"{name} must be finite and non-negative")
            object.__setattr__(self, name, rate)
        for name in ("participation_numerator", "participation_denominator"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive integer")
        if self.participation_numerator > self.participation_denominator:
            raise ValueError("participation must be within [0, 1]")
        if self.max_open_gap_bps is not None and (
            isinstance(self.max_open_gap_bps, bool)
            or not isinstance(self.max_open_gap_bps, int)
            or self.max_open_gap_bps < 0
        ):
            raise ValueError("max_open_gap_bps must be a non-negative integer")
        model = self.execution_model
        if not isinstance(model, ExecutionModel):
            if isinstance(model, str):
                try:
                    model = ExecutionModel(model)
                except ValueError as exc:
                    raise ValueError(
                        "unsupported paper execution_model"
                    ) from exc
            else:
                raise ValueError("execution_model must be an ExecutionModel")
        object.__setattr__(self, "execution_model", model)
        scheduled = self.charge_schedule is not None
        pinned = (
            self.expected_schedule_version is not None
            or self.expected_schedule_digest is not None
        )
        if scheduled != pinned or (
            scheduled
            and (
                self.expected_schedule_version is None
                or self.expected_schedule_digest is None
            )
        ):
            raise ValueError(
                "scheduled paper costs require a version and digest pin"
            )
        if scheduled:
            if not isinstance(self.charge_schedule, ChargeSchedule):
                raise ValueError("charge_schedule must be a ChargeSchedule")
            if any(
                getattr(self, name) != _ZERO
                for name in ("fee_bps", "spread_bps", "impact_bps")
            ):
                raise ValueError(
                    "legacy basis-point costs cannot mix with a schedule"
                )
            _integer_paise(cash, "starting_cash")

    @property
    def total_cost_bps(self) -> Decimal:
        """Return the combined per-side cost rate in basis points."""
        return self.fee_bps + self.spread_bps + self.impact_bps


@dataclass(frozen=True, slots=True)
class PaperDecisionOrder:
    """Immutable order sized only from decision-close information."""

    order_id: str
    decision_date: date
    instrument_id: str
    side: str
    requested_quantity: int
    decision_price: Decimal
    decision_volume: int | None
    participation_capacity: int

    def as_dict(self) -> dict[str, Any]:
        """Return a canonical JSON-ready representation for replay."""
        return {
            "order_id": self.order_id,
            "decision_date": self.decision_date.isoformat(),
            "instrument_id": self.instrument_id,
            "side": self.side,
            "requested_quantity": self.requested_quantity,
            "decision_price": str(self.decision_price),
            "decision_volume": self.decision_volume,
            "participation_capacity": self.participation_capacity,
        }


@dataclass(frozen=True, slots=True)
class PaperFill:
    """One executed paper fill at a bar open."""

    event_id: str
    client_order_id: str
    trade_date: date
    instrument_id: str
    side: str
    quantity: int
    price: Decimal
    fees: Decimal
    spread_cost: Decimal
    impact_cost: Decimal
    charges: ChargeBreakdown | None = None
    notional_paise: int | None = None

    @property
    def notional(self) -> Decimal:
        """Return traded notional before costs."""
        if self.notional_paise is not None:
            return _rupees(self.notional_paise)
        return self.price * self.quantity

    @property
    def total_cost(self) -> Decimal:
        """Return all per-side costs charged on this fill."""
        if self.charges is not None:
            return _rupees(self.charges.total_paise)
        return self.fees + self.spread_cost + self.impact_cost

    @property
    def cash_delta(self) -> Decimal:
        """Return the signed cash effect of this fill."""
        if self.notional_paise is not None and self.charges is not None:
            if self.side == "buy":
                required = self.notional_paise + self.charges.total_paise
                if required > MAX_INT64:
                    raise ValueError("signed 64-bit buy cash overflow")
                return -_rupees(required)
            return _rupees(self.notional_paise - self.charges.total_paise)
        if self.side == "buy":
            return -(self.notional + self.total_cost)
        return self.notional - self.total_cost


@dataclass(frozen=True, slots=True)
class PaperDailyState:
    """Close-of-day cash, marked equity and positions after any executions."""

    trade_date: date
    cash: Decimal
    equity: Decimal
    positions: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class PaperResidualOrder:
    """Unfilled target quantity retained as explicit non-completion evidence."""

    order_id: str
    decision_date: date
    execution_date: date
    instrument_id: str
    side: str
    requested_quantity: int
    filled_quantity: int
    unfilled_quantity: int
    volume: int | None
    participation_capacity: int
    reason: str
    liquidity_date: date

    def as_dict(self) -> dict[str, Any]:
        """Return the schema-shaped residual order."""
        return {
            "order_id": self.order_id,
            "decision_date": self.decision_date.isoformat(),
            "execution_date": self.execution_date.isoformat(),
            "instrument_id": self.instrument_id,
            "side": self.side,
            "requested_quantity": self.requested_quantity,
            "filled_quantity": self.filled_quantity,
            "unfilled_quantity": self.unfilled_quantity,
            "volume": self.volume,
            "participation_capacity": self.participation_capacity,
            "reason": self.reason,
            "liquidity_date": self.liquidity_date.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class PaperRunResult:
    """Typed paper-run outcome plus its schema-shaped run record."""

    run_id: str
    fills: tuple[PaperFill, ...]
    daily_states: tuple[PaperDailyState, ...]
    ending_cash: Decimal
    net_pnl: Decimal
    gross_pnl: Decimal
    fees: Decimal
    spread_cost: Decimal
    impact_cost: Decimal
    positions: tuple[tuple[str, int], ...]
    residual_orders: tuple[PaperResidualOrder, ...]
    completion_status: str
    orders: tuple[PaperDecisionOrder, ...]
    record: dict
    checkpoint: PaperCheckpoint | None = None


@dataclass(slots=True)
class _EngineState:
    cash: Decimal
    positions: dict[str, int]
    charged_settlements: set[str]
    previous_closes: dict[str, Decimal]
    pending_orders: list[PaperDecisionOrder]
    orders: list[PaperDecisionOrder]
    fills: list[PaperFill]
    residual_orders: list[PaperResidualOrder]
    daily_states: list[PaperDailyState]
    last_trade_date: date | None
    processed_bars: list[DailyBar]

    def clone(self) -> _EngineState:
        """Return an isolated working copy for one atomic transition."""
        return _EngineState(
            cash=self.cash,
            positions=dict(self.positions),
            charged_settlements=set(self.charged_settlements),
            previous_closes=dict(self.previous_closes),
            pending_orders=list(self.pending_orders),
            orders=list(self.orders),
            fills=list(self.fills),
            residual_orders=list(self.residual_orders),
            daily_states=list(self.daily_states),
            last_trade_date=self.last_trade_date,
            processed_bars=list(self.processed_bars),
        )


def _initial_state(config: PaperConfig) -> _EngineState:
    return _EngineState(
        cash=config.starting_cash,
        positions={},
        charged_settlements=set(),
        previous_closes={},
        pending_orders=[],
        orders=[],
        fills=[],
        residual_orders=[],
        daily_states=[],
        last_trade_date=None,
        processed_bars=[],
    )


def _validate_targets(
    targets: Mapping[date, Mapping[str, Decimal]],
    bar_dates: list[date],
) -> dict[date, dict[str, Decimal]]:
    normalized: dict[date, dict[str, Decimal]] = {}
    known_dates = set(bar_dates)
    for decision_date, weights in targets.items():
        if isinstance(decision_date, datetime) or not isinstance(
            decision_date, date
        ):
            raise ValueError("target dates must be calendar dates")
        if decision_date not in known_dates:
            raise ValueError(f"target date {decision_date} has no bars")
        if not isinstance(weights, Mapping) or not weights:
            raise ValueError(
                "each target date must declare a non-empty weight mapping"
            )
        cleaned: dict[str, Decimal] = {}
        total = _ZERO
        for instrument_id, weight in weights.items():
            if not isinstance(instrument_id, str) or not instrument_id.strip():
                raise ValueError(
                    "target instrument_id must be a non-empty string"
                )
            value = _decimal(weight, f"weight[{instrument_id}]")
            if not value.is_finite() or value < 0:
                raise ValueError(
                    "target weights must be finite and non-negative"
                )
            cleaned[instrument_id] = value
            total += value
        if total > Decimal("1"):
            raise ValueError("long-only target weights must not sum above 1")
        normalized[decision_date] = cleaned
    return normalized


def _bar_maps(
    bars: Sequence[DailyBar],
) -> tuple[
    list[date],
    dict[tuple[str, date], DailyBar],
    dict[date, dict[str, DailyBar]],
]:
    if not bars:
        raise ValueError("bars must be non-empty")
    by_key: dict[tuple[str, date], DailyBar] = {}
    by_date: dict[date, dict[str, DailyBar]] = {}
    for bar in bars:
        if not isinstance(bar, DailyBar):
            raise ValueError("bars must be DailyBar instances")
        key = (bar.instrument_id, bar.trade_date)
        if key in by_key:
            raise ValueError(
                f"duplicate daily bar for {bar.instrument_id} on {bar.trade_date}"
            )
        by_key[key] = bar
        by_date.setdefault(bar.trade_date, {})[bar.instrument_id] = bar
    return sorted(by_date), by_key, by_date


def _integer_paise(value: Decimal, field: str) -> int:
    numerator, denominator = value.as_integer_ratio()
    scaled = numerator * 100
    if scaled % denominator:
        raise ValueError(f"{field} must be an exact integer number of paise")
    result = scaled // denominator
    if result < 0 or result > MAX_INT64:
        raise ValueError(f"{field} is outside the signed 64-bit paise domain")
    return result


def _rupees(paise: int) -> Decimal:
    return Decimal(paise) / 100


def _charge_fill(
    config: PaperConfig,
    *,
    trade_date: date,
    instrument_id: str,
    side: str,
    quantity: int,
    price: Decimal,
    dp_already_charged: bool,
) -> PaperFill:
    schedule = config.charge_schedule
    if schedule is None:
        raise ValueError("an exact charge fill requires a schedule")
    turnover = _integer_paise(price, "price") * quantity
    context = ChargeContext(
        broker="UPSTOX",
        exchange="NSE",
        segment="CASH_EQUITY",
        product="DELIVERY",
        side=side.upper(),
        trade_date=trade_date,
        turnover_paise=turnover,
        instrument_id=instrument_id,
        dp_already_charged=dp_already_charged,
    )
    charges = schedule.estimate(
        context,
        expected_schedule_version=config.expected_schedule_version,
        expected_schedule_digest=config.expected_schedule_digest,
    )
    return PaperFill(
        event_id="",
        client_order_id="",
        trade_date=trade_date,
        instrument_id=instrument_id,
        side=side,
        quantity=quantity,
        price=price,
        fees=_rupees(charges.broker_total_paise),
        spread_cost=_ZERO,
        impact_cost=_rupees(charges.amount("SLIPPAGE")),
        charges=charges,
        notional_paise=turnover,
    )


def _scheduled_buy_required_cash(
    config: PaperConfig,
    *,
    price: Decimal,
    trade_date: date,
    instrument_id: str,
    quantity: int,
) -> Decimal:
    """Return exact fee-inclusive cash for one undisized scheduled buy."""
    fill = _charge_fill(
        config,
        trade_date=trade_date,
        instrument_id=instrument_id,
        side="buy",
        quantity=quantity,
        price=price,
        dp_already_charged=False,
    )
    required = -fill.cash_delta
    if required < 0:
        raise ArithmeticError("scheduled buy cash requirement is negative")
    return required


def _participation_capacity(config: PaperConfig, bar: DailyBar) -> int:
    if bar.volume is None:
        return 0
    return (
        bar.volume * config.participation_numerator
    ) // config.participation_denominator


def _open_gap_exceeds(
    config: PaperConfig, *, open_price: Decimal, previous_close: Decimal
) -> bool:
    if config.max_open_gap_bps is None:
        return False
    open_numerator, open_denominator = open_price.as_integer_ratio()
    close_numerator, close_denominator = previous_close.as_integer_ratio()
    difference = abs(
        open_numerator * close_denominator - close_numerator * open_denominator
    )
    return (
        difference * 10000
        > close_numerator * config.max_open_gap_bps * open_denominator
    )


def _order_payload(order: PaperDecisionOrder) -> dict[str, Any]:
    return order.as_dict()


def _fill_payload(fill: PaperFill) -> dict[str, Any]:
    return {
        "event_id": fill.event_id,
        "client_order_id": fill.client_order_id,
        "trade_date": fill.trade_date.isoformat(),
        "instrument_id": fill.instrument_id,
        "side": fill.side,
        "quantity": fill.quantity,
        "price": str(fill.price),
        "fees": str(fill.fees),
        "spread_cost": str(fill.spread_cost),
        "impact_cost": str(fill.impact_cost),
        "charges": fill.charges.as_dict() if fill.charges is not None else None,
        "notional_paise": fill.notional_paise,
    }


def _state_payload(state: _EngineState) -> dict[str, Any]:
    """Return the canonical complete replay checkpoint for a paper state."""
    return {
        "schema_version": 1,
        "cash": str(state.cash),
        "positions": [
            [instrument_id, quantity]
            for instrument_id, quantity in sorted(state.positions.items())
        ],
        "charged_settlements": sorted(state.charged_settlements),
        "previous_closes": {
            instrument_id: str(price)
            for instrument_id, price in sorted(
                state.previous_closes.items()
            )
        },
        "pending_orders": [
            _order_payload(order) for order in state.pending_orders
        ],
        "orders": [_order_payload(order) for order in state.orders],
        "fills": [_fill_payload(fill) for fill in state.fills],
        "residual_orders": [
            order.as_dict() for order in state.residual_orders
        ],
        "daily_states": [
            {
                "trade_date": item.trade_date.isoformat(),
                "cash": str(item.cash),
                "equity": str(item.equity),
                "positions": [
                    [instrument_id, quantity]
                    for instrument_id, quantity in item.positions
                ],
            }
            for item in state.daily_states
        ],
        "last_trade_date": (
            state.last_trade_date.isoformat()
            if state.last_trade_date is not None
            else None
        ),
        "processed_bars": [
            {
                "instrument_id": bar.instrument_id,
                "trade_date": bar.trade_date.isoformat(),
                "open": str(bar.open),
                "high": str(bar.high),
                "low": str(bar.low),
                "close": str(bar.close),
                "volume": bar.volume,
            }
            for bar in state.processed_bars
        ],
    }


def _engine_config(config: PaperConfig) -> dict[str, Any]:
    schedule = config.charge_schedule
    return {
        "execution_model": config.execution_model.value,
        "starting_cash": str(config.starting_cash),
        "fee_bps": str(config.fee_bps),
        "spread_bps": str(config.spread_bps),
        "impact_bps": str(config.impact_bps),
        "participation_numerator": config.participation_numerator,
        "participation_denominator": config.participation_denominator,
        "max_open_gap_bps": config.max_open_gap_bps,
        "charge_schedule_id": schedule.schedule_id if schedule else None,
        "charge_schedule_version": (
            schedule.schedule_version if schedule else None
        ),
        "charge_schedule_digest": schedule.digest if schedule else None,
    }


def _config_digest(config: PaperConfig) -> str:
    return content_hash(_engine_config(config))


_CHECKPOINT_FIELDS = frozenset(
    {
        "schema_version",
        "run_id",
        "execution_model",
        "config_digest",
        "state",
        "checkpoint_sha256",
    }
)
_STATE_FIELDS = frozenset(
    {
        "schema_version",
        "cash",
        "positions",
        "charged_settlements",
        "previous_closes",
        "pending_orders",
        "orders",
        "fills",
        "residual_orders",
        "daily_states",
        "last_trade_date",
        "processed_bars",
    }
)
_ORDER_FIELDS = frozenset(
    {
        "order_id",
        "decision_date",
        "instrument_id",
        "side",
        "requested_quantity",
        "decision_price",
        "decision_volume",
        "participation_capacity",
    }
)
_FILL_FIELDS = frozenset(
    {
        "event_id",
        "client_order_id",
        "trade_date",
        "instrument_id",
        "side",
        "quantity",
        "price",
        "fees",
        "spread_cost",
        "impact_cost",
        "charges",
        "notional_paise",
    }
)
_RESIDUAL_FIELDS = frozenset(
    {
        "order_id",
        "decision_date",
        "execution_date",
        "instrument_id",
        "side",
        "requested_quantity",
        "filled_quantity",
        "unfilled_quantity",
        "volume",
        "participation_capacity",
        "reason",
        "liquidity_date",
    }
)
_CHARGE_FIELDS = frozenset(
    {
        "componentsPaise",
        "scheduleDigest",
        "scheduleId",
        "scheduleVersion",
        "settlementKey",
        "status",
        "totalPaise",
    }
)
_DAILY_STATE_FIELDS = frozenset(
    {"trade_date", "cash", "equity", "positions"}
)
_BAR_FIELDS = frozenset(
    {"instrument_id", "trade_date", "open", "high", "low", "close", "volume"}
)
_RESIDUAL_REASONS = frozenset(
    {
        "INSUFFICIENT_CASH",
        "MISSING_OPEN_REFERENCE",
        "MISSING_VOLUME",
        "OPEN_PRICE_BAND",
        "PARTICIPATION_CAP",
        "ZERO_PARTICIPATION_CAPACITY",
    }
)


def _checkpoint_mapping(
    value: object, keys: frozenset[str], name: str
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise ValueError(f"{name} has missing or unknown fields")
    return value


def _checkpoint_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _checkpoint_sha256(value: object, name: str) -> str:
    text = _checkpoint_text(value, name)
    if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")
    return text


def _checkpoint_int(
    value: object, name: str, *, minimum: int = 0
) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _checkpoint_decimal(
    value: object,
    name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be canonical decimal text")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is not a decimal") from exc
    if not parsed.is_finite():
        raise ValueError(f"{name} must be finite")
    if str(parsed) != value:
        raise ValueError(f"{name} must be canonical decimal text")
    if positive and parsed <= 0:
        raise ValueError(f"{name} must be positive")
    if nonnegative and parsed < 0:
        raise ValueError(f"{name} must be non-negative")
    return parsed


def _checkpoint_date(value: object, name: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO date") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{name} must be a canonical ISO date")
    return parsed


def _checkpoint_pairs(
    value: object, name: str, *, positive_quantity: bool
) -> dict[str, int]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list of pairs")
    result: dict[str, int] = {}
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(f"{name} must contain two-element pairs")
        identifier = _checkpoint_text(item[0], f"{name} identifier")
        minimum = 1 if positive_quantity else 0
        quantity = _checkpoint_int(item[1], f"{name} quantity", minimum=minimum)
        if identifier in result:
            raise ValueError(f"{name} contains a duplicate identifier")
        result[identifier] = quantity
    return result


def _checkpoint_order(value: object, name: str) -> PaperDecisionOrder:
    data = _checkpoint_mapping(value, _ORDER_FIELDS, name)
    side = data["side"]
    if side not in {"buy", "sell"}:
        raise ValueError(f"{name} side must be buy or sell")
    volume = data["decision_volume"]
    if volume is not None:
        volume = _checkpoint_int(volume, f"{name} decision_volume")
    return PaperDecisionOrder(
        order_id=_checkpoint_text(data["order_id"], f"{name} order_id"),
        decision_date=_checkpoint_date(
            data["decision_date"], f"{name} decision_date"
        ),
        instrument_id=_checkpoint_text(
            data["instrument_id"], f"{name} instrument_id"
        ),
        side=side,
        requested_quantity=_checkpoint_int(
            data["requested_quantity"], f"{name} requested_quantity", minimum=1
        ),
        decision_price=_checkpoint_decimal(
            data["decision_price"], f"{name} decision_price", positive=True
        ),
        decision_volume=volume,
        participation_capacity=_checkpoint_int(
            data["participation_capacity"],
            f"{name} participation_capacity",
        ),
    )


def _checkpoint_charges(value: object, name: str) -> ChargeBreakdown | None:
    if value is None:
        return None
    data = _checkpoint_mapping(value, _CHARGE_FIELDS, name)
    components = _checkpoint_mapping(
        data["componentsPaise"],
        frozenset(CHARGE_TYPES),
        f"{name} componentsPaise",
    )
    values = {
        key: _checkpoint_int(
            components[key], f"{name} component {key}"
        )
        for key in CHARGE_TYPES
    }
    total = _checkpoint_int(data["totalPaise"], f"{name} totalPaise")
    if total != sum(values.values()):
        raise ValueError(f"{name} totalPaise differs from its components")
    if data["status"] != ESTIMATED:
        raise ValueError(f"{name} status must be ESTIMATED")
    settlement_key = data["settlementKey"]
    if settlement_key is not None:
        settlement_key = _checkpoint_text(
            settlement_key, f"{name} settlementKey"
        )
    return ChargeBreakdown(
        components_paise=values,
        total_paise=total,
        status=ESTIMATED,
        schedule_id=_checkpoint_text(
            data["scheduleId"], f"{name} scheduleId"
        ),
        schedule_version=_checkpoint_int(
            data["scheduleVersion"], f"{name} scheduleVersion", minimum=1
        ),
        schedule_digest=_checkpoint_sha256(
            data["scheduleDigest"], f"{name} scheduleDigest"
        ),
        settlement_key=settlement_key,
    )


def _checkpoint_fill(value: object, name: str) -> PaperFill:
    data = _checkpoint_mapping(value, _FILL_FIELDS, name)
    side = data["side"]
    if side not in {"buy", "sell"}:
        raise ValueError(f"{name} side must be buy or sell")
    charges = _checkpoint_charges(data["charges"], f"{name} charges")
    notional = data["notional_paise"]
    if notional is not None:
        notional = _checkpoint_int(notional, f"{name} notional_paise")
    if (charges is None) != (notional is None):
        raise ValueError(f"{name} charges and notional_paise must pair")
    return PaperFill(
        event_id=_checkpoint_text(data["event_id"], f"{name} event_id"),
        client_order_id=_checkpoint_text(
            data["client_order_id"], f"{name} client_order_id"
        ),
        trade_date=_checkpoint_date(data["trade_date"], f"{name} trade_date"),
        instrument_id=_checkpoint_text(
            data["instrument_id"], f"{name} instrument_id"
        ),
        side=side,
        quantity=_checkpoint_int(
            data["quantity"], f"{name} quantity", minimum=1
        ),
        price=_checkpoint_decimal(
            data["price"], f"{name} price", positive=True
        ),
        fees=_checkpoint_decimal(
            data["fees"], f"{name} fees", nonnegative=True
        ),
        spread_cost=_checkpoint_decimal(
            data["spread_cost"], f"{name} spread_cost", nonnegative=True
        ),
        impact_cost=_checkpoint_decimal(
            data["impact_cost"], f"{name} impact_cost", nonnegative=True
        ),
        charges=charges,
        notional_paise=notional,
    )


def _checkpoint_residual(value: object, name: str) -> PaperResidualOrder:
    data = _checkpoint_mapping(value, _RESIDUAL_FIELDS, name)
    side = data["side"]
    if side not in {"buy", "sell"}:
        raise ValueError(f"{name} side must be buy or sell")
    reason = data["reason"]
    if reason not in _RESIDUAL_REASONS:
        raise ValueError(f"{name} reason is unsupported")
    requested = _checkpoint_int(
        data["requested_quantity"], f"{name} requested_quantity", minimum=1
    )
    filled = _checkpoint_int(
        data["filled_quantity"], f"{name} filled_quantity"
    )
    unfilled = _checkpoint_int(
        data["unfilled_quantity"], f"{name} unfilled_quantity", minimum=1
    )
    if filled + unfilled != requested:
        raise ValueError(f"{name} quantities are inconsistent")
    volume = data["volume"]
    if volume is not None:
        volume = _checkpoint_int(volume, f"{name} volume")
    decision_date = _checkpoint_date(
        data["decision_date"], f"{name} decision_date"
    )
    liquidity_date = _checkpoint_date(
        data["liquidity_date"], f"{name} liquidity_date"
    )
    if liquidity_date != decision_date:
        raise ValueError(f"{name} liquidity date must equal decision date")
    return PaperResidualOrder(
        order_id=_checkpoint_text(data["order_id"], f"{name} order_id"),
        decision_date=decision_date,
        execution_date=_checkpoint_date(
            data["execution_date"], f"{name} execution_date"
        ),
        instrument_id=_checkpoint_text(
            data["instrument_id"], f"{name} instrument_id"
        ),
        side=side,
        requested_quantity=requested,
        filled_quantity=filled,
        unfilled_quantity=unfilled,
        volume=volume,
        participation_capacity=_checkpoint_int(
            data["participation_capacity"],
            f"{name} participation_capacity",
        ),
        reason=reason,
        liquidity_date=liquidity_date,
    )


def _checkpoint_daily_state(value: object, name: str) -> PaperDailyState:
    data = _checkpoint_mapping(value, _DAILY_STATE_FIELDS, name)
    positions = _checkpoint_pairs(
        data["positions"], f"{name} positions", positive_quantity=True
    )
    return PaperDailyState(
        trade_date=_checkpoint_date(data["trade_date"], f"{name} trade_date"),
        cash=_checkpoint_decimal(data["cash"], f"{name} cash"),
        equity=_checkpoint_decimal(data["equity"], f"{name} equity"),
        positions=tuple(sorted(positions.items())),
    )


def _checkpoint_bar(value: object, name: str) -> DailyBar:
    data = _checkpoint_mapping(value, _BAR_FIELDS, name)
    volume = data["volume"]
    if volume is not None:
        volume = _checkpoint_int(volume, f"{name} volume")
    return DailyBar(
        instrument_id=_checkpoint_text(
            data["instrument_id"], f"{name} instrument_id"
        ),
        trade_date=_checkpoint_date(data["trade_date"], f"{name} trade_date"),
        open=_checkpoint_decimal(data["open"], f"{name} open", positive=True),
        high=_checkpoint_decimal(data["high"], f"{name} high", positive=True),
        low=_checkpoint_decimal(data["low"], f"{name} low", positive=True),
        close=_checkpoint_decimal(
            data["close"], f"{name} close", positive=True
        ),
        volume=volume,
    )


def _checkpoint_state(value: object) -> _EngineState:
    data = _checkpoint_mapping(value, _STATE_FIELDS, "paper checkpoint state")
    if data["schema_version"] != 1 or type(data["schema_version"]) is not int:
        raise ValueError("paper checkpoint state schema_version must be 1")
    cash = _checkpoint_decimal(data["cash"], "paper checkpoint cash")
    positions = _checkpoint_pairs(
        data["positions"], "paper checkpoint positions", positive_quantity=True
    )
    settlements_raw = data["charged_settlements"]
    if not isinstance(settlements_raw, list):
        raise ValueError("paper checkpoint charged_settlements must be a list")
    settlements = {
        _checkpoint_text(item, "paper checkpoint settlement")
        for item in settlements_raw
    }
    if len(settlements) != len(settlements_raw):
        raise ValueError("paper checkpoint settlements contain duplicates")
    closes_raw = data["previous_closes"]
    if not isinstance(closes_raw, Mapping):
        raise ValueError("paper checkpoint previous_closes must be an object")
    previous_closes: dict[str, Decimal] = {}
    for identifier, price in closes_raw.items():
        key = _checkpoint_text(
            identifier, "paper checkpoint previous_closes key"
        )
        previous_closes[key] = _checkpoint_decimal(
            price, f"paper checkpoint close {key}", positive=True
        )
    pending = [
        _checkpoint_order(item, "paper checkpoint pending order")
        for item in _checkpoint_list(data["pending_orders"], "pending_orders")
    ]
    orders = [
        _checkpoint_order(item, "paper checkpoint order")
        for item in _checkpoint_list(data["orders"], "orders")
    ]
    fills = [
        _checkpoint_fill(item, "paper checkpoint fill")
        for item in _checkpoint_list(data["fills"], "fills")
    ]
    residuals = [
        _checkpoint_residual(item, "paper checkpoint residual")
        for item in _checkpoint_list(data["residual_orders"], "residual_orders")
    ]
    daily_states = [
        _checkpoint_daily_state(item, "paper checkpoint daily state")
        for item in _checkpoint_list(data["daily_states"], "daily_states")
    ]
    bars = [
        _checkpoint_bar(item, "paper checkpoint bar")
        for item in _checkpoint_list(data["processed_bars"], "processed_bars")
    ]
    last_raw = data["last_trade_date"]
    last_date = (
        None
        if last_raw is None
        else _checkpoint_date(last_raw, "paper checkpoint last_trade_date")
    )
    if len({fill.event_id for fill in fills}) != len(fills):
        raise ValueError("paper checkpoint fill identifiers are duplicated")
    if len({order.order_id for order in residuals}) != len(residuals):
        raise ValueError("paper checkpoint residual identifiers are duplicated")
    for earlier, later in zip(daily_states, daily_states[1:], strict=False):
        if later.trade_date <= earlier.trade_date:
            raise ValueError("paper checkpoint daily states are not ordered")
    for earlier, later in zip(bars, bars[1:], strict=False):
        if (later.trade_date, later.instrument_id) <= (
            earlier.trade_date,
            earlier.instrument_id,
        ):
            raise ValueError("paper checkpoint bars are not ordered")
    bar_dates = sorted({bar.trade_date for bar in bars})
    state_dates = [item.trade_date for item in daily_states]
    if bar_dates != state_dates:
        raise ValueError("paper checkpoint bars do not match daily states")
    if daily_states:
        final = daily_states[-1]
        if last_date != final.trade_date:
            raise ValueError("paper checkpoint last date mismatches its state")
        if final.cash != cash:
            raise ValueError("paper checkpoint cash mismatches its final state")
        if dict(final.positions) != positions:
            raise ValueError(
                "paper checkpoint positions mismatch its final state"
            )
    else:
        if last_date is not None:
            raise ValueError("paper checkpoint has a date without daily state")
        if pending or orders or fills or residuals or bars or positions:
            raise ValueError("empty paper checkpoint carries transitions")
    if any(order.decision_date != last_date for order in pending):
        raise ValueError("paper checkpoint pending orders predate its last date")
    if pending:
        tail = orders[len(orders) - len(pending) :]
        if tail != pending:
            raise ValueError("paper checkpoint pending orders are not durable")
    return _EngineState(
        cash=cash,
        positions=positions,
        charged_settlements=settlements,
        previous_closes=previous_closes,
        pending_orders=pending,
        orders=orders,
        fills=fills,
        residual_orders=residuals,
        daily_states=daily_states,
        last_trade_date=last_date,
        processed_bars=bars,
    )


def _checkpoint_list(value: object, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"paper checkpoint {name} must be a list")
    return value


def _checkpoint_body(
    run_id: str,
    execution_model: ExecutionModel,
    config_digest: str,
    state: _EngineState,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "run_id": run_id,
        "execution_model": execution_model.value,
        "config_digest": config_digest,
        "state": _state_payload(state),
    }


@dataclass(frozen=True, slots=True)
class PaperCheckpoint:
    """Content-addressed restart boundary after one durable day."""

    run_id: str
    execution_model: ExecutionModel
    config_digest: str
    _state: _EngineState = field(repr=False)
    _digest: str = field(repr=False)

    def __post_init__(self) -> None:
        body = _checkpoint_body(
            self.run_id, self.execution_model, self.config_digest, self._state
        )
        if content_hash(body) != self._digest:
            raise ValueError("paper checkpoint digest mismatch")

    @property
    def last_trade_date(self) -> date | None:
        """Return the last durably committed trade date."""
        return self._state.last_trade_date

    def pending_order_count(self) -> int:
        """Return the count of decision orders awaiting their next open."""
        return len(self._state.pending_orders)

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical checkpoint mapping with its digest."""
        body = _checkpoint_body(
            self.run_id, self.execution_model, self.config_digest, self._state
        )
        if content_hash(body) != self._digest:
            raise ValueError("paper checkpoint state was mutated")
        return {**body, "checkpoint_sha256": self._digest}

    def digest(self) -> str:
        """Return the checkpoint digest pin for external retention."""
        self.as_dict()
        return self._digest

    @classmethod
    def from_dict(cls, payload: object) -> PaperCheckpoint:
        """Decode one checkpoint, rejecting tampering or unknown fields."""
        data = _checkpoint_mapping(
            payload, _CHECKPOINT_FIELDS, "paper checkpoint"
        )
        digest = _checkpoint_sha256(
            data["checkpoint_sha256"], "paper checkpoint digest"
        )
        unsigned = {
            key: value
            for key, value in data.items()
            if key != "checkpoint_sha256"
        }
        if content_hash(unsigned) != digest:
            raise ValueError("paper checkpoint digest mismatch")
        if data["schema_version"] != 1 or type(data["schema_version"]) is not int:
            raise ValueError("paper checkpoint schema_version must be 1")
        run_id = _checkpoint_text(data["run_id"], "paper checkpoint run_id")
        model_raw = data["execution_model"]
        if not isinstance(model_raw, str):
            raise ValueError("paper checkpoint execution_model is invalid")
        try:
            model = ExecutionModel(model_raw)
        except ValueError as exc:
            raise ValueError(
                "paper checkpoint execution_model is unsupported"
            ) from exc
        config_digest = _checkpoint_sha256(
            data["config_digest"], "paper checkpoint config_digest"
        )
        state = _checkpoint_state(data["state"])
        body = _checkpoint_body(run_id, model, config_digest, state)
        if content_hash(body) != digest:
            raise ValueError("paper checkpoint digest mismatch")
        return cls(
            run_id=run_id,
            execution_model=model,
            config_digest=config_digest,
            _state=state,
            _digest=digest,
        )


def _make_checkpoint(
    run_id: str, config: PaperConfig, state: _EngineState
) -> PaperCheckpoint:
    copied = state.clone()
    config_digest = _config_digest(config)
    body = _checkpoint_body(
        run_id, config.execution_model, config_digest, copied
    )
    return PaperCheckpoint(
        run_id=run_id,
        execution_model=config.execution_model,
        config_digest=config_digest,
        _state=copied,
        _digest=content_hash(body),
    )


def _execute_at_open(
    state: _EngineState,
    *,
    order: PaperDecisionOrder,
    bar: DailyBar,
    trade_date: date,
    config: PaperConfig,
    run_id: str,
    total_rate: Decimal,
) -> None:
    """Execute the fixed decision quantity at the next open or emit a residual."""
    side = order.side
    instrument_id = order.instrument_id
    if side not in {"buy", "sell"}:
        raise ValueError("paper order side must be buy or sell")
    requested = order.requested_quantity
    if side == "sell" and requested > state.positions.get(instrument_id, 0):
        raise ArithmeticError("paper sell exceeds current position")
    capacity = order.participation_capacity
    reason: str | None = None
    if config.max_open_gap_bps is not None:
        previous_close = state.previous_closes.get(instrument_id)
        if previous_close is None:
            reason = "MISSING_OPEN_REFERENCE"
        elif _open_gap_exceeds(
            config,
            open_price=bar.open,
            previous_close=previous_close,
        ):
            reason = "OPEN_PRICE_BAND"
    quantity = 0
    if reason is None:
        volume_reason = (
            "MISSING_VOLUME"
            if order.decision_volume is None
            else "ZERO_PARTICIPATION_CAPACITY"
        )
        if side == "sell":
            quantity = min(requested, capacity)
            if quantity == 0:
                reason = volume_reason
            elif quantity < requested:
                reason = "PARTICIPATION_CAP"
        else:
            executable = min(requested, capacity)
            if executable == 0:
                reason = volume_reason
            else:
                if config.charge_schedule is not None:
                    required = _scheduled_buy_required_cash(
                        config,
                        price=bar.open,
                        trade_date=trade_date,
                        instrument_id=instrument_id,
                        quantity=executable,
                    )
                else:
                    required = (
                        bar.open
                        * executable
                        * (Decimal("1") + total_rate)
                    )
                if required > state.cash:
                    reason = "INSUFFICIENT_CASH"
                else:
                    quantity = executable
                    if quantity < requested:
                        reason = "PARTICIPATION_CAP"
    if quantity > 0:
        notional = bar.open * quantity
        fill_index = len(state.fills) + 1
        if config.charge_schedule is not None:
            settlement_key = None
            if side == "sell":
                settlement_context = ChargeContext(
                    broker="UPSTOX",
                    exchange="NSE",
                    segment="CASH_EQUITY",
                    product="DELIVERY",
                    side="SELL",
                    trade_date=trade_date,
                    turnover_paise=(
                        _integer_paise(bar.open, "price") * quantity
                    ),
                    instrument_id=instrument_id,
                )
                settlement_key = dp_settlement_key(settlement_context)
            base = _charge_fill(
                config,
                trade_date=trade_date,
                instrument_id=instrument_id,
                side=side,
                quantity=quantity,
                price=bar.open,
                dp_already_charged=settlement_key in state.charged_settlements,
            )
            fill = replace(
                base,
                event_id=f"{run_id}:{fill_index:06d}",
                client_order_id=f"{run_id}:order:{fill_index:06d}",
            )
        else:
            fee_rate = config.fee_bps / Decimal("10000")
            spread_rate = config.spread_bps / Decimal("10000")
            impact_rate = config.impact_bps / Decimal("10000")
            fill = PaperFill(
                event_id=f"{run_id}:{fill_index:06d}",
                client_order_id=f"{run_id}:order:{fill_index:06d}",
                trade_date=trade_date,
                instrument_id=instrument_id,
                side=side,
                quantity=quantity,
                price=bar.open,
                fees=notional * fee_rate,
                spread_cost=notional * spread_rate,
                impact_cost=notional * impact_rate,
            )
        state.cash += fill.cash_delta
        if fill.charges is not None and fill.charges.settlement_key:
            state.charged_settlements.add(fill.charges.settlement_key)
        if side == "sell":
            remaining = state.positions[instrument_id] - quantity
            if remaining < 0:
                raise ArithmeticError("paper sell exceeds current position")
            if remaining:
                state.positions[instrument_id] = remaining
            else:
                del state.positions[instrument_id]
        else:
            state.positions[instrument_id] = (
                state.positions.get(instrument_id, 0) + quantity
            )
        state.fills.append(fill)
    unfilled = requested - quantity
    if unfilled == 0:
        return
    if reason is None:
        raise ArithmeticError("paper residual requires an explicit reason")
    state.residual_orders.append(
        PaperResidualOrder(
            order_id=(
                f"{run_id}:residual:{order.decision_date}:"
                f"{trade_date}:{instrument_id}:{side}"
            ),
            decision_date=order.decision_date,
            execution_date=trade_date,
            instrument_id=instrument_id,
            side=side,
            requested_quantity=requested,
            filled_quantity=quantity,
            unfilled_quantity=unfilled,
            volume=order.decision_volume,
            participation_capacity=capacity,
            reason=reason,
            liquidity_date=order.decision_date,
        )
    )


def _advance_day(
    state: _EngineState,
    *,
    day_bars: Mapping[str, DailyBar],
    trade_date: date,
    decision_weights: Mapping[str, Decimal] | None,
    config: PaperConfig,
    run_id: str,
) -> None:
    pending = list(state.pending_orders)
    state.pending_orders = []
    for order in pending:
        if order.instrument_id not in day_bars:
            raise ValueError(
                f"missing execution bar for {order.instrument_id} "
                f"on {trade_date}"
            )
    if state.last_trade_date is not None and trade_date <= state.last_trade_date:
        raise ValueError("paper trade dates must be strictly increasing")
    total_rate = config.total_cost_bps / Decimal("10000")
    for order in pending:
        _execute_at_open(
            state,
            order=order,
            bar=day_bars[order.instrument_id],
            trade_date=trade_date,
            config=config,
            run_id=run_id,
            total_rate=total_rate,
        )
    for instrument_id in state.positions:
        if instrument_id not in day_bars:
            raise ValueError(
                f"missing close mark for {instrument_id} on {trade_date}"
            )
    equity = state.cash
    for instrument_id, quantity in state.positions.items():
        equity += day_bars[instrument_id].close * quantity
    state.daily_states.append(
        PaperDailyState(
            trade_date=trade_date,
            cash=state.cash,
            equity=equity,
            positions=tuple(sorted(state.positions.items())),
        )
    )
    state.previous_closes = {
        instrument_id: bar.close
        for instrument_id, bar in day_bars.items()
    }
    if decision_weights is not None:
        universe = sorted(set(decision_weights) | set(state.positions))
        for instrument_id in universe:
            if instrument_id not in day_bars:
                raise ValueError(
                    f"missing decision close mark for {instrument_id} "
                    f"on {trade_date}"
                )
        if equity < 0:
            raise ValueError("negative equity cannot create new paper orders")
        desired: dict[str, int] = {}
        capacities: dict[str, int] = {}
        for instrument_id in universe:
            bar = day_bars[instrument_id]
            desired[instrument_id] = int(
                (equity * decision_weights.get(instrument_id, _ZERO))
                // bar.close
            )
            capacities[instrument_id] = _participation_capacity(config, bar)
        sells: list[PaperDecisionOrder] = []
        buys: list[PaperDecisionOrder] = []
        for instrument_id in universe:
            bar = day_bars[instrument_id]
            held = state.positions.get(instrument_id, 0)
            delta = desired[instrument_id] - held
            if delta < 0:
                requested = min(-delta, held)
                order = PaperDecisionOrder(
                    order_id=(
                        f"{run_id}:order:{trade_date}:"
                        f"{instrument_id}:sell"
                    ),
                    decision_date=trade_date,
                    instrument_id=instrument_id,
                    side="sell",
                    requested_quantity=requested,
                    decision_price=bar.close,
                    decision_volume=bar.volume,
                    participation_capacity=capacities[instrument_id],
                )
                sells.append(order)
            elif delta > 0:
                order = PaperDecisionOrder(
                    order_id=(
                        f"{run_id}:order:{trade_date}:"
                        f"{instrument_id}:buy"
                    ),
                    decision_date=trade_date,
                    instrument_id=instrument_id,
                    side="buy",
                    requested_quantity=delta,
                    decision_price=bar.close,
                    decision_volume=bar.volume,
                    participation_capacity=capacities[instrument_id],
                )
                buys.append(order)
        state.pending_orders = sells + buys
        state.orders.extend(sells)
        state.orders.extend(buys)
    state.processed_bars.extend(
        day_bars[instrument_id]
        for instrument_id in sorted(day_bars)
    )
    state.last_trade_date = trade_date


def run_daily_paper(
    bars: Sequence[DailyBar],
    targets: Mapping[date, Mapping[str, Decimal]],
    *,
    config: PaperConfig,
    run_id: str = "daily-paper-v1",
    checkpoint: PaperCheckpoint | None = None,
    allow_pending_at_end: bool = False,
) -> PaperRunResult:
    """Execute decision-close targets at next-open prices with exact accounting.

    ``checkpoint`` resumes one durable run from a previously committed state.
    Resumed bars and targets must be strictly after the checkpoint date; the
    already durable history is retained verbatim in the result and record.
    ``allow_pending_at_end`` permits a decision on the final supplied bar to
    remain pending inside the returned checkpoint for a later session.
    """
    if not isinstance(config, PaperConfig):
        raise ValueError("config must be a PaperConfig")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    if type(allow_pending_at_end) is not bool:
        raise ValueError("allow_pending_at_end must be a boolean")
    bar_dates, _by_key, by_date = _bar_maps(bars)
    if config.charge_schedule is not None:
        for bar in bars:
            for name in ("open", "high", "low", "close"):
                _integer_paise(
                    getattr(bar, name), f"{bar.instrument_id}.{name}"
                )
    if checkpoint is not None:
        if not isinstance(checkpoint, PaperCheckpoint):
            raise ValueError("checkpoint must be a PaperCheckpoint")
        if checkpoint.run_id != run_id:
            raise ValueError("paper checkpoint run_id mismatch")
        if checkpoint.execution_model != config.execution_model:
            raise ValueError("paper checkpoint execution model mismatch")
        if checkpoint.config_digest != _config_digest(config):
            raise ValueError("paper checkpoint configuration mismatch")
        durable = checkpoint.last_trade_date
        if durable is not None:
            if bar_dates[0] <= durable:
                raise ValueError("resumed bars overlap checkpoint history")
            state = checkpoint._state.clone()
        else:
            state = _initial_state(config)
    else:
        durable = None
        state = _initial_state(config)
    if durable is not None:
        for raw_date in targets:
            if (
                not isinstance(raw_date, datetime)
                and isinstance(raw_date, date)
                and raw_date <= durable
            ):
                raise ValueError("resumed targets overlap checkpoint history")
    normalized_targets = _validate_targets(targets, bar_dates)
    for decision_date in normalized_targets:
        if durable is not None and decision_date <= durable:
            raise ValueError("resumed targets overlap checkpoint history")
        position = bar_dates.index(decision_date)
        if position + 1 >= len(bar_dates) and not allow_pending_at_end:
            raise ValueError(
                f"target date {decision_date} has no subsequent bar date"
            )
    for trade_date in bar_dates:
        working = state.clone()
        _advance_day(
            working,
            day_bars=by_date[trade_date],
            trade_date=trade_date,
            decision_weights=normalized_targets.get(trade_date),
            config=config,
            run_id=run_id,
        )
        state = working
    if state.pending_orders and not allow_pending_at_end:
        raise ValueError("paper run ended with unexecuted decision orders")
    fills = tuple(state.fills)
    daily_states = tuple(state.daily_states)
    fees = sum((fill.fees for fill in fills), _ZERO)
    spread_cost = sum((fill.spread_cost for fill in fills), _ZERO)
    impact_cost = sum((fill.impact_cost for fill in fills), _ZERO)
    final_state = daily_states[-1]
    net_pnl = final_state.equity - config.starting_cash
    gross_pnl = net_pnl + fees + spread_cost + impact_cost
    residual_orders = tuple(state.residual_orders)
    if residual_orders:
        completion_status = "PARTIAL_UNFILLED"
    elif state.pending_orders:
        completion_status = "PENDING_EXECUTION"
    else:
        completion_status = "COMPLETE"
    result = PaperRunResult(
        run_id=run_id,
        fills=fills,
        daily_states=daily_states,
        ending_cash=state.cash,
        net_pnl=net_pnl,
        gross_pnl=gross_pnl,
        fees=fees,
        spread_cost=spread_cost,
        impact_cost=impact_cost,
        positions=final_state.positions,
        residual_orders=residual_orders,
        completion_status=completion_status,
        orders=tuple(state.orders),
        record={},
        checkpoint=_make_checkpoint(run_id, config, state),
    )
    record = build_run_record(
        result, bars=state.processed_bars, config=config
    )
    return replace(result, record=record)


def build_run_record(
    result: PaperRunResult,
    *,
    bars: Sequence[DailyBar],
    config: PaperConfig,
) -> dict:
    """Build the simulation-run-record v2 mapping for a completed paper run."""
    input_events = [
        {
            "instrument_id": bar.instrument_id,
            "trade_date": bar.trade_date.isoformat(),
            "open": str(bar.open),
            "high": str(bar.high),
            "low": str(bar.low),
            "close": str(bar.close),
            "volume": bar.volume,
        }
        for bar in sorted(
            bars, key=lambda item: (item.trade_date, item.instrument_id)
        )
    ]
    schedule = config.charge_schedule
    engine_config = _engine_config(config)
    model_config = {
        "execution": config.execution_model.value,
        "execution_model": config.execution_model.value,
        "decision_information_set": "decision_bar_close_and_volume",
        "liquidity_observation": "decision_bar_volume",
        "order_quantity_observation": "decision_bar_close_and_equity",
        "accounting": (
            "integer_paise_long_only" if schedule else "decimal_long_only"
        ),
        "cost_status": ESTIMATED,
        "cost_model": (
            "BROKER_CHARGE_SCHEDULE_V1"
            if schedule
            else "LEGACY_ESTIMATED_DECIMAL_BPS"
        ),
        "sells_before_buys": True,
        "participation": "decision_bar_volume_rational_floor",
        "price_band": "previous_close_to_execution_open_gap_bps",
    }
    seeds: dict = {}
    fill_rows = [
        {
            "event_id": fill.event_id,
            "client_order_id": fill.client_order_id,
            "quantity": fill.quantity,
            "price": str(fill.price),
            "fees": str(fill.fees),
            "impact_cost": str(fill.impact_cost),
            "spread_cost": str(fill.spread_cost),
            "broker_charges": (
                fill.charges.as_dict() if fill.charges is not None else None
            ),
            "liquidity": "taker",
            "logical_time_ns": _logical_time_ns(fill.trade_date),
            "side": fill.side,
        }
        for fill in result.fills
    ]
    cash_rows = [
        {
            "event_id": fill.event_id,
            "kind": "fill",
            "delta": str(fill.cash_delta),
            "logical_time_ns": _logical_time_ns(fill.trade_date),
        }
        for fill in result.fills
    ]
    final_day = result.daily_states[-1].trade_date
    final_bars = {
        bar.instrument_id: bar for bar in bars if bar.trade_date == final_day
    }
    marks = {
        instrument_id: str(final_bars[instrument_id].close)
        for instrument_id, _quantity in result.positions
    }
    positions = [
        [instrument_id, quantity]
        for instrument_id, quantity in result.positions
    ]
    residual_rows = [order.as_dict() for order in result.residual_orders]
    filled_quantity = sum(fill.quantity for fill in result.fills)
    unfilled_quantity = sum(
        order.unfilled_quantity for order in result.residual_orders
    )
    record: dict = {
        "schema_version": 2,
        "run_id": result.run_id,
        "input_events": input_events,
        "engine_config": engine_config,
        "model_config": model_config,
        "seeds": seeds,
        "input_digest": content_hash(input_events),
        "config_hash": content_hash(engine_config),
        "model_digests": [
            content_hash(model_config),
            content_hash(engine_config),
        ],
        "seeds_digest": content_hash(seeds),
        "initial_state_hash": content_hash(
            {"cash": str(config.starting_cash), "positions": []}
        ),
        "final_state_hash": content_hash(
            {
                "cash": str(result.ending_cash),
                "positions": positions,
                "marks": marks,
            }
        ),
        "emitted_digest": content_hash(
            {
                "fills": fill_rows,
                "cash_rows": cash_rows,
                "residual_orders": residual_rows,
            }
        ),
        "fills_digest": content_hash(fill_rows),
        "fill_rows": fill_rows,
        "cash_rows": cash_rows,
        "charge_rows": [],
        "marks": marks,
        "starting_cash": str(config.starting_cash),
        "ending_cash": str(result.ending_cash),
        "positions": positions,
        "net_pnl": str(result.net_pnl),
        "gross_pnl": str(result.gross_pnl),
        "fees": str(result.fees),
        "impact_cost": str(result.impact_cost),
        "spread_cost": str(result.spread_cost),
        "completion_status": result.completion_status,
        "residual_orders": residual_rows,
        "filled_quantity": filled_quantity,
        "unfilled_quantity": unfilled_quantity,
        "requested_quantity": filled_quantity + unfilled_quantity,
        "unmarked_residual": False,
        "strategy_id": "daily-paper-target-weights-v1",
    }
    record["record_sha256"] = content_hash(record)
    return record
