"""Deterministic, temporally consistent daily paper-trading simulation.

Targets are Decimal weights decided after a bar date close. Orders are sized
only from decision-session equity, closing prices, completed-session volume,
and configured cost/gap buffers. They execute at the next session open with
partial fills and explicit residuals. Next-session prices and volume can
change execution outcomes, never the already-submitted order quantity.

This is a conservative daily approximation, not an opening-auction or intraday
execution claim. Accounting is Decimal-exact, long-only, and fail-closed. The
module contacts no provider or broker and grants no execution authority.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal

from nirnay.finance.charges import (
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
_BPS = Decimal("10000")
DAILY_APPROXIMATION_PRIOR_CLOSE_V1 = "DAILY_APPROXIMATION_PRIOR_CLOSE_V1"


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
    """Starting cash and per-side paper cost assumptions in basis points."""

    starting_cash: Decimal
    fee_bps: Decimal = Decimal("2")
    spread_bps: Decimal = Decimal("1")
    impact_bps: Decimal = Decimal("1")
    participation_numerator: int = 1
    participation_denominator: int = 1
    max_open_gap_bps: int | None = None
    execution_model: str = DAILY_APPROXIMATION_PRIOR_CLOSE_V1
    cash_buffer_bps: Decimal = Decimal("100")
    charge_schedule: ChargeSchedule | None = None
    expected_schedule_version: int | None = None
    expected_schedule_digest: str | None = None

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
        if self.execution_model != DAILY_APPROXIMATION_PRIOR_CLOSE_V1:
            raise ValueError(
                "execution_model requires auction or intraday evidence; only "
                "DAILY_APPROXIMATION_PRIOR_CLOSE_V1 is implemented"
            )
        cash_buffer = _decimal(self.cash_buffer_bps, "cash_buffer_bps")
        if not cash_buffer.is_finite() or not _ZERO <= cash_buffer <= _BPS:
            raise ValueError("cash_buffer_bps must be within [0, 10000]")
        object.__setattr__(self, "cash_buffer_bps", cash_buffer)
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
class PaperOrder:
    """An immutable order created before the execution session is observed."""

    order_id: str
    decision_date: date
    execution_date: date
    instrument_id: str
    side: str
    submitted_quantity: int
    target_quantity: int
    previous_quantity: int
    decision_equity: Decimal
    reference_price: Decimal
    sizing_price: Decimal
    liquidity_reference_date: date
    liquidity_reference_volume: int | None
    participation_capacity: int
    cash_buffer_bps: Decimal

    def as_dict(self) -> dict:
        """Return the complete pre-trade quantity and liquidity evidence."""
        return {
            "order_id": self.order_id,
            "decision_date": self.decision_date.isoformat(),
            "execution_date": self.execution_date.isoformat(),
            "instrument_id": self.instrument_id,
            "side": self.side,
            "submitted_quantity": self.submitted_quantity,
            "target_quantity": self.target_quantity,
            "previous_quantity": self.previous_quantity,
            "decision_equity": str(self.decision_equity),
            "reference_price": str(self.reference_price),
            "sizing_price": str(self.sizing_price),
            "liquidity_reference_date": self.liquidity_reference_date.isoformat(),
            "liquidity_reference_volume": self.liquidity_reference_volume,
            "participation_capacity": self.participation_capacity,
            "cash_buffer_bps": str(self.cash_buffer_bps),
        }


@dataclass(frozen=True, slots=True)
class PaperResidualOrder:
    """Unfilled submitted quantity retained as non-completion evidence."""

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
    liquidity_reference_date: date

    def as_dict(self) -> dict:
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
            "liquidity_reference_date": self.liquidity_reference_date.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class PaperRunResult:
    """Typed paper-run outcome plus its schema-shaped run record."""

    run_id: str
    orders: tuple[PaperOrder, ...]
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
    record: dict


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


def _affordable_quantity(
    cash: Decimal, price: Decimal, total_rate: Decimal
) -> int:
    if cash <= 0:
        return 0
    return int(cash // (price * (Decimal("1") + total_rate)))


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


def _affordable_scheduled_quantity(
    config: PaperConfig,
    *,
    cash: Decimal,
    price: Decimal,
    trade_date: date,
    instrument_id: str,
    maximum: int,
) -> int:
    cash_paise = _integer_paise(cash, "cash")
    price_paise = _integer_paise(price, "price")
    upper = min(maximum, cash_paise // price_paise, MAX_INT64 // price_paise)
    lower = 0
    while lower < upper:
        candidate = (lower + upper + 1) // 2
        fill = _charge_fill(
            config,
            trade_date=trade_date,
            instrument_id=instrument_id,
            side="buy",
            quantity=candidate,
            price=price,
            dp_already_charged=False,
        )
        required = _integer_paise(-fill.cash_delta, "required cash")
        if required <= cash_paise:
            lower = candidate
        else:
            upper = candidate - 1
    return lower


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


def _decision_orders(
    *,
    run_id: str,
    decision_date: date,
    execution_date: date,
    weights: Mapping[str, Decimal],
    positions: Mapping[str, int],
    cash: Decimal,
    decision_bars: Mapping[str, DailyBar],
    config: PaperConfig,
) -> tuple[PaperOrder, ...]:
    """Create orders without access to any execution-session observation."""
    universe = sorted(set(weights) | set(positions))
    for instrument_id in universe:
        if instrument_id not in decision_bars:
            raise ValueError(
                f"missing decision bar for {instrument_id} on {decision_date}"
            )
    decision_equity = cash
    for instrument_id, quantity in positions.items():
        decision_equity += decision_bars[instrument_id].close * quantity
    if decision_equity < 0:
        raise ValueError("negative equity cannot create new paper orders")

    buffer_rate = config.cash_buffer_bps / _BPS
    target: dict[str, int] = {}
    sizing_prices: dict[str, Decimal] = {}
    for instrument_id in universe:
        reference = decision_bars[instrument_id].close
        sizing_price = reference * (Decimal("1") + buffer_rate)
        sizing_prices[instrument_id] = sizing_price
        target[instrument_id] = int(
            (decision_equity * weights.get(instrument_id, _ZERO))
            // sizing_price
        )

    orders: list[PaperOrder] = []
    for side in ("sell", "buy"):
        for instrument_id in universe:
            previous = positions.get(instrument_id, 0)
            delta = target[instrument_id] - previous
            if (side == "sell" and delta >= 0) or (
                side == "buy" and delta <= 0
            ):
                continue
            reference_bar = decision_bars[instrument_id]
            capacity = _participation_capacity(config, reference_bar)
            orders.append(
                PaperOrder(
                    order_id=(
                        f"{run_id}:order:{decision_date}:{execution_date}:"
                        f"{instrument_id}:{side}"
                    ),
                    decision_date=decision_date,
                    execution_date=execution_date,
                    instrument_id=instrument_id,
                    side=side,
                    submitted_quantity=abs(delta),
                    target_quantity=target[instrument_id],
                    previous_quantity=previous,
                    decision_equity=decision_equity,
                    reference_price=reference_bar.close,
                    sizing_price=sizing_prices[instrument_id],
                    liquidity_reference_date=decision_date,
                    liquidity_reference_volume=reference_bar.volume,
                    participation_capacity=capacity,
                    cash_buffer_bps=config.cash_buffer_bps,
                )
            )
    return tuple(orders)


def run_daily_paper(
    bars: Sequence[DailyBar],
    targets: Mapping[date, Mapping[str, Decimal]],
    *,
    config: PaperConfig,
    run_id: str = "daily-paper-v1",
) -> PaperRunResult:
    """Submit at decision close and execute fixed orders at the next open."""
    if not isinstance(config, PaperConfig):
        raise ValueError("config must be a PaperConfig")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    bar_dates, _by_key, by_date = _bar_maps(bars)
    if config.charge_schedule is not None:
        for bar in bars:
            for name in ("open", "high", "low", "close"):
                _integer_paise(
                    getattr(bar, name), f"{bar.instrument_id}.{name}"
                )
    normalized_targets = _validate_targets(targets, bar_dates)
    executions: dict[date, dict[str, Decimal]] = {}
    execution_decisions: dict[date, date] = {}
    for decision_date, weights in normalized_targets.items():
        position = bar_dates.index(decision_date)
        if position + 1 >= len(bar_dates):
            raise ValueError(
                f"target date {decision_date} has no subsequent bar date"
            )
        execution_date = bar_dates[position + 1]
        executions[execution_date] = weights
        execution_decisions[execution_date] = decision_date

    cash = config.starting_cash
    positions: dict[str, int] = {}
    orders: list[PaperOrder] = []
    fills: list[PaperFill] = []
    residual_orders: list[PaperResidualOrder] = []
    charged_settlements: set[str] = set()
    daily_states: list[PaperDailyState] = []
    total_rate = config.total_cost_bps / _BPS
    fee_rate = config.fee_bps / _BPS
    spread_rate = config.spread_bps / _BPS
    impact_rate = config.impact_bps / _BPS

    for trade_date in bar_dates:
        day_bars = by_date[trade_date]
        weights = executions.get(trade_date)
        if weights is not None:
            decision_date = execution_decisions[trade_date]
            decision_bars = by_date[decision_date]
            submitted = _decision_orders(
                run_id=run_id,
                decision_date=decision_date,
                execution_date=trade_date,
                weights=weights,
                positions=positions,
                cash=cash,
                decision_bars=decision_bars,
                config=config,
            )
            orders.extend(submitted)
            universe = sorted(set(weights) | set(positions))
            for instrument_id in universe:
                if instrument_id not in day_bars:
                    raise ValueError(
                        f"missing execution bar for {instrument_id} on {trade_date}"
                    )

            equity_at_open = cash
            for instrument_id, quantity in positions.items():
                equity_at_open += day_bars[instrument_id].open * quantity
            if equity_at_open < 0:
                raise ValueError("negative equity cannot execute paper orders")

            def make_fill(
                order: PaperOrder,
                quantity: int,
                *,
                day_bars=day_bars,
                trade_date=trade_date,
            ) -> PaperFill:
                bar = day_bars[order.instrument_id]
                notional = bar.open * quantity
                if config.charge_schedule is not None:
                    settlement_key = None
                    if order.side == "sell":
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
                            instrument_id=order.instrument_id,
                        )
                        settlement_key = dp_settlement_key(settlement_context)
                    return replace(
                        _charge_fill(
                            config,
                            trade_date=trade_date,
                            instrument_id=order.instrument_id,
                            side=order.side,
                            quantity=quantity,
                            price=bar.open,
                            dp_already_charged=(
                                settlement_key in charged_settlements
                            ),
                        ),
                        client_order_id=order.order_id,
                    )
                return PaperFill(
                    event_id="",
                    client_order_id=order.order_id,
                    trade_date=trade_date,
                    instrument_id=order.instrument_id,
                    side=order.side,
                    quantity=quantity,
                    price=bar.open,
                    fees=notional * fee_rate,
                    spread_cost=notional * spread_rate,
                    impact_cost=notional * impact_rate,
                )

            def execute(
                order: PaperOrder, quantity: int, *, make_fill=make_fill
            ) -> None:
                nonlocal cash
                instrument_id = order.instrument_id
                if order.side == "sell" and quantity > positions.get(
                    instrument_id, 0
                ):
                    raise ArithmeticError("paper sell exceeds current position")
                fill = make_fill(order, quantity)
                cash += fill.cash_delta
                if fill.charges is not None and fill.charges.settlement_key:
                    charged_settlements.add(fill.charges.settlement_key)
                if order.side == "sell":
                    remaining = positions[instrument_id] - quantity
                    if remaining < 0:
                        raise ArithmeticError(
                            "paper sell exceeds current position"
                        )
                    if remaining:
                        positions[instrument_id] = remaining
                    else:
                        del positions[instrument_id]
                else:
                    positions[instrument_id] = (
                        positions.get(instrument_id, 0) + quantity
                    )
                fills.append(fill)

            def restriction(
                order: PaperOrder, *, day_bars=day_bars
            ) -> str | None:
                if config.max_open_gap_bps is None:
                    return None
                if _open_gap_exceeds(
                    config,
                    open_price=day_bars[order.instrument_id].open,
                    previous_close=order.reference_price,
                ):
                    return "OPEN_PRICE_BAND"
                return None

            def record_residual(
                order: PaperOrder,
                filled: int,
                reason: str | None,
            ) -> None:
                requested = order.submitted_quantity
                if not 0 <= filled <= requested:
                    raise ArithmeticError(
                        "fill quantity exceeds requested quantity"
                    )
                unfilled = requested - filled
                if unfilled == 0:
                    return
                if reason is None:
                    raise ArithmeticError(
                        "unfilled order lacks a residual reason"
                    )
                residual_orders.append(
                    PaperResidualOrder(
                        order_id=order.order_id,
                        decision_date=order.decision_date,
                        execution_date=order.execution_date,
                        instrument_id=order.instrument_id,
                        side=order.side,
                        requested_quantity=requested,
                        filled_quantity=filled,
                        unfilled_quantity=unfilled,
                        volume=order.liquidity_reference_volume,
                        participation_capacity=order.participation_capacity,
                        reason=reason,
                        liquidity_reference_date=order.liquidity_reference_date,
                    )
                )

            for order in submitted:
                requested = order.submitted_quantity
                capacity = order.participation_capacity
                blocked = restriction(order)
                eligible = 0 if blocked else min(requested, capacity)
                quantity = eligible
                if order.side == "buy" and not blocked:
                    bar = day_bars[order.instrument_id]
                    if config.charge_schedule is not None:
                        quantity = _affordable_scheduled_quantity(
                            config,
                            cash=cash,
                            price=bar.open,
                            trade_date=trade_date,
                            instrument_id=order.instrument_id,
                            maximum=quantity,
                        )
                    else:
                        affordable = _affordable_quantity(
                            cash, bar.open, total_rate
                        )
                        quantity = min(quantity, affordable)
                if quantity > 0:
                    execute(order, quantity)
                reason = blocked
                if reason is None and order.liquidity_reference_volume is None:
                    reason = "MISSING_VOLUME"
                if reason is None and capacity == 0:
                    reason = "ZERO_PARTICIPATION_CAPACITY"
                if reason is None and quantity < eligible:
                    reason = "INSUFFICIENT_CASH"
                if reason is None and quantity < requested:
                    reason = "PARTICIPATION_CAP"
                record_residual(order, quantity, reason)

        for instrument_id in positions:
            if instrument_id not in day_bars:
                raise ValueError(
                    f"missing close mark for {instrument_id} on {trade_date}"
                )
        equity = cash
        for instrument_id, quantity in positions.items():
            equity += day_bars[instrument_id].close * quantity
        daily_states.append(
            PaperDailyState(
                trade_date=trade_date,
                cash=cash,
                equity=equity,
                positions=tuple(sorted(positions.items())),
            )
        )

    fills = [
        replace(fill, event_id=f"{run_id}:{index:06d}")
        for index, fill in enumerate(fills, 1)
    ]
    fees = sum((fill.fees for fill in fills), _ZERO)
    spread_cost = sum((fill.spread_cost for fill in fills), _ZERO)
    impact_cost = sum((fill.impact_cost for fill in fills), _ZERO)
    final_state = daily_states[-1]
    net_pnl = final_state.equity - config.starting_cash
    gross_pnl = net_pnl + fees + spread_cost + impact_cost
    result = PaperRunResult(
        run_id=run_id,
        orders=tuple(orders),
        fills=tuple(fills),
        daily_states=tuple(daily_states),
        ending_cash=cash,
        net_pnl=net_pnl,
        gross_pnl=gross_pnl,
        fees=fees,
        spread_cost=spread_cost,
        impact_cost=impact_cost,
        positions=final_state.positions,
        residual_orders=tuple(residual_orders),
        completion_status=(
            "PARTIAL_UNFILLED" if residual_orders else "COMPLETE"
        ),
        record={},
    )
    record = build_run_record(result, bars=bars, config=config)
    return replace(result, record=record)


def build_run_record(
    result: PaperRunResult,
    *,
    bars: Sequence[DailyBar],
    config: PaperConfig,
) -> dict:
    """Build the simulation-run-record v3 mapping for a completed paper run."""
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
    engine_config = {
        "starting_cash": str(config.starting_cash),
        "fee_bps": str(config.fee_bps),
        "spread_bps": str(config.spread_bps),
        "impact_bps": str(config.impact_bps),
        "participation_numerator": config.participation_numerator,
        "participation_denominator": config.participation_denominator,
        "max_open_gap_bps": config.max_open_gap_bps,
        "execution_model": config.execution_model,
        "cash_buffer_bps": str(config.cash_buffer_bps),
        "charge_schedule_id": schedule.schedule_id if schedule else None,
        "charge_schedule_version": (
            schedule.schedule_version if schedule else None
        ),
        "charge_schedule_digest": schedule.digest if schedule else None,
    }
    model_config = {
        "execution": "daily_approximation_decision_close_to_next_open_v1",
        "order_quantity_timing": "decision_close_fixed_before_execution_session",
        "liquidity_timing": "decision_session_completed_volume",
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
        "participation": "exact_prior_session_volume_rational_floor",
        "cash_buffer": "decision_reference_price_buffer_bps",
        "price_band": "decision_close_to_execution_open_gap_bps",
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
    order_rows = [order.as_dict() for order in result.orders]
    residual_rows = [order.as_dict() for order in result.residual_orders]
    filled_quantity = sum(fill.quantity for fill in result.fills)
    unfilled_quantity = sum(
        order.unfilled_quantity for order in result.residual_orders
    )
    record: dict = {
        "schema_version": 3,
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
                "orders": order_rows,
                "fills": fill_rows,
                "cash_rows": cash_rows,
                "residual_orders": residual_rows,
            }
        ),
        "orders_digest": content_hash(order_rows),
        "order_rows": order_rows,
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
