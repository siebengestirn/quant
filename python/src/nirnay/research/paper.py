"""Deterministic daily paper-trading runner over explicit daily bars.

Targets are Decimal weights decided at a bar date close and executed at the
next bar date open. Accounting is Decimal-exact, long-only, and fail-closed:
a missing mark, a missing execution bar, duplicate bars, or a target without
a subsequent bar date raises before any fill for that transition is emitted.
This module contacts no provider or broker and grants no execution authority.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from nirnay.research.experiments.schema import content_hash

_EPOCH = date(1970, 1, 1)
_DAY_NS = 86_400_000_000_000
_ZERO = Decimal("0")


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
        if not isinstance(self.instrument_id, str) or not self.instrument_id.strip():
            raise ValueError("instrument_id must be a non-empty string")
        if isinstance(self.trade_date, datetime) or not isinstance(self.trade_date, date):
            raise ValueError("trade_date must be a calendar date")
        for name in ("open", "high", "low", "close"):
            price = _decimal(getattr(self, name), name)
            if not price.is_finite() or price <= 0:
                raise ValueError(f"{name} must be positive and finite")
            object.__setattr__(self, name, price)
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("high and low must bracket open and close")
        if self.volume is not None and (
            isinstance(self.volume, bool) or not isinstance(self.volume, int) or self.volume < 0
        ):
            raise ValueError("volume must be a non-negative integer or None")


@dataclass(frozen=True, slots=True)
class PaperConfig:
    """Starting cash and per-side paper cost assumptions in basis points."""

    starting_cash: Decimal
    fee_bps: Decimal = Decimal("2")
    spread_bps: Decimal = Decimal("1")
    impact_bps: Decimal = Decimal("1")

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

    @property
    def notional(self) -> Decimal:
        """Return traded notional before costs."""
        return self.price * self.quantity

    @property
    def total_cost(self) -> Decimal:
        """Return all per-side costs charged on this fill."""
        return self.fees + self.spread_cost + self.impact_cost

    @property
    def cash_delta(self) -> Decimal:
        """Return the signed cash effect of this fill."""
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
    record: dict


def _validate_targets(
    targets: Mapping[date, Mapping[str, Decimal]],
    bar_dates: list[date],
) -> dict[date, dict[str, Decimal]]:
    normalized: dict[date, dict[str, Decimal]] = {}
    known_dates = set(bar_dates)
    for decision_date, weights in targets.items():
        if isinstance(decision_date, datetime) or not isinstance(decision_date, date):
            raise ValueError("target dates must be calendar dates")
        if decision_date not in known_dates:
            raise ValueError(f"target date {decision_date} has no bars")
        if not isinstance(weights, Mapping) or not weights:
            raise ValueError("each target date must declare a non-empty weight mapping")
        cleaned: dict[str, Decimal] = {}
        total = _ZERO
        for instrument_id, weight in weights.items():
            if not isinstance(instrument_id, str) or not instrument_id.strip():
                raise ValueError("target instrument_id must be a non-empty string")
            value = _decimal(weight, f"weight[{instrument_id}]")
            if not value.is_finite() or value < 0:
                raise ValueError("target weights must be finite and non-negative")
            cleaned[instrument_id] = value
            total += value
        if total > Decimal("1"):
            raise ValueError("long-only target weights must not sum above 1")
        normalized[decision_date] = cleaned
    return normalized


def _bar_maps(
    bars: Sequence[DailyBar],
) -> tuple[list[date], dict[tuple[str, date], DailyBar], dict[date, dict[str, DailyBar]]]:
    if not bars:
        raise ValueError("bars must be non-empty")
    by_key: dict[tuple[str, date], DailyBar] = {}
    by_date: dict[date, dict[str, DailyBar]] = {}
    for bar in bars:
        if not isinstance(bar, DailyBar):
            raise ValueError("bars must be DailyBar instances")
        key = (bar.instrument_id, bar.trade_date)
        if key in by_key:
            raise ValueError(f"duplicate daily bar for {bar.instrument_id} on {bar.trade_date}")
        by_key[key] = bar
        by_date.setdefault(bar.trade_date, {})[bar.instrument_id] = bar
    return sorted(by_date), by_key, by_date


def _affordable_quantity(cash: Decimal, price: Decimal, total_rate: Decimal) -> int:
    if cash <= 0:
        return 0
    return int(cash // (price * (Decimal("1") + total_rate)))


def run_daily_paper(
    bars: Sequence[DailyBar],
    targets: Mapping[date, Mapping[str, Decimal]],
    *,
    config: PaperConfig,
    run_id: str = "daily-paper-v1",
) -> PaperRunResult:
    """Execute dated target weights at next-open prices with Decimal accounting."""
    if not isinstance(config, PaperConfig):
        raise ValueError("config must be a PaperConfig")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    bar_dates, _by_key, by_date = _bar_maps(bars)
    normalized_targets = _validate_targets(targets, bar_dates)
    executions: dict[date, dict[str, Decimal]] = {}
    for decision_date, weights in normalized_targets.items():
        position = bar_dates.index(decision_date)
        if position + 1 >= len(bar_dates):
            raise ValueError(f"target date {decision_date} has no subsequent bar date")
        executions[bar_dates[position + 1]] = weights

    cash = config.starting_cash
    positions: dict[str, int] = {}
    fills: list[PaperFill] = []
    daily_states: list[PaperDailyState] = []
    total_rate = config.total_cost_bps / Decimal("10000")
    fee_rate = config.fee_bps / Decimal("10000")
    spread_rate = config.spread_bps / Decimal("10000")
    impact_rate = config.impact_bps / Decimal("10000")

    for trade_date in bar_dates:
        day_bars = by_date[trade_date]
        weights = executions.get(trade_date)
        if weights is not None:
            universe = sorted(set(weights) | set(positions))
            for instrument_id in universe:
                if instrument_id not in day_bars:
                    raise ValueError(
                        f"missing execution bar for {instrument_id} on {trade_date}"
                    )
            equity_at_open = cash
            for instrument_id, quantity in positions.items():
                equity_at_open += day_bars[instrument_id].open * quantity
            desired: dict[str, int] = {}
            for instrument_id in universe:
                target_value = equity_at_open * weights.get(instrument_id, _ZERO)
                desired[instrument_id] = int(target_value // day_bars[instrument_id].open)
            for instrument_id in universe:
                delta = desired[instrument_id] - positions.get(instrument_id, 0)
                if delta >= 0:
                    continue
                bar = day_bars[instrument_id]
                quantity = min(-delta, positions[instrument_id])
                notional = bar.open * quantity
                fill = PaperFill(
                    event_id="",
                    client_order_id="",
                    trade_date=trade_date,
                    instrument_id=instrument_id,
                    side="sell",
                    quantity=quantity,
                    price=bar.open,
                    fees=notional * fee_rate,
                    spread_cost=notional * spread_rate,
                    impact_cost=notional * impact_rate,
                )
                cash += fill.cash_delta
                remaining = positions[instrument_id] - quantity
                if remaining:
                    positions[instrument_id] = remaining
                else:
                    del positions[instrument_id]
                fills.append(fill)
            for instrument_id in universe:
                delta = desired[instrument_id] - positions.get(instrument_id, 0)
                if delta <= 0:
                    continue
                bar = day_bars[instrument_id]
                affordable = _affordable_quantity(cash, bar.open, total_rate)
                quantity = min(delta, affordable)
                if quantity <= 0:
                    continue
                notional = bar.open * quantity
                fill = PaperFill(
                    event_id="",
                    client_order_id="",
                    trade_date=trade_date,
                    instrument_id=instrument_id,
                    side="buy",
                    quantity=quantity,
                    price=bar.open,
                    fees=notional * fee_rate,
                    spread_cost=notional * spread_rate,
                    impact_cost=notional * impact_rate,
                )
                cash += fill.cash_delta
                positions[instrument_id] = positions.get(instrument_id, 0) + quantity
                fills.append(fill)
        for instrument_id in positions:
            if instrument_id not in day_bars:
                raise ValueError(f"missing close mark for {instrument_id} on {trade_date}")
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

    numbered: list[PaperFill] = []
    for index, fill in enumerate(fills, 1):
        numbered.append(
            PaperFill(
                event_id=f"{run_id}:{index:06d}",
                client_order_id=f"{run_id}:order:{index:06d}",
                trade_date=fill.trade_date,
                instrument_id=fill.instrument_id,
                side=fill.side,
                quantity=fill.quantity,
                price=fill.price,
                fees=fill.fees,
                spread_cost=fill.spread_cost,
                impact_cost=fill.impact_cost,
            )
        )
    fills = numbered
    fees = sum((fill.fees for fill in fills), _ZERO)
    spread_cost = sum((fill.spread_cost for fill in fills), _ZERO)
    impact_cost = sum((fill.impact_cost for fill in fills), _ZERO)
    final_state = daily_states[-1]
    net_pnl = final_state.equity - config.starting_cash
    gross_pnl = net_pnl + fees + spread_cost + impact_cost
    result = PaperRunResult(
        run_id=run_id,
        fills=tuple(fills),
        daily_states=tuple(daily_states),
        ending_cash=cash,
        net_pnl=net_pnl,
        gross_pnl=gross_pnl,
        fees=fees,
        spread_cost=spread_cost,
        impact_cost=impact_cost,
        positions=final_state.positions,
        record={},
    )
    record = build_run_record(result, bars=bars, config=config)
    return PaperRunResult(
        run_id=result.run_id,
        fills=result.fills,
        daily_states=result.daily_states,
        ending_cash=result.ending_cash,
        net_pnl=result.net_pnl,
        gross_pnl=result.gross_pnl,
        fees=result.fees,
        spread_cost=result.spread_cost,
        impact_cost=result.impact_cost,
        positions=result.positions,
        record=record,
    )


def build_run_record(
    result: PaperRunResult,
    *,
    bars: Sequence[DailyBar],
    config: PaperConfig,
) -> dict:
    """Build the simulation-run-record v1 mapping for a completed paper run."""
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
        for bar in sorted(bars, key=lambda item: (item.trade_date, item.instrument_id))
    ]
    engine_config = {
        "starting_cash": str(config.starting_cash),
        "fee_bps": str(config.fee_bps),
        "spread_bps": str(config.spread_bps),
        "impact_bps": str(config.impact_bps),
    }
    model_config = {
        "execution": "next_open",
        "accounting": "decimal_long_only",
        "sells_before_buys": True,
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
    final_bars = {bar.instrument_id: bar for bar in bars if bar.trade_date == final_day}
    marks = {
        instrument_id: str(final_bars[instrument_id].close)
        for instrument_id, _quantity in result.positions
    }
    positions = [[instrument_id, quantity] for instrument_id, quantity in result.positions]
    record: dict = {
        "schema_version": 1,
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
            {"cash": str(result.ending_cash), "positions": positions, "marks": marks}
        ),
        "emitted_digest": content_hash({"fills": fill_rows, "cash_rows": cash_rows}),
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
        "unmarked_residual": False,
        "strategy_id": "daily-paper-target-weights-v1",
    }
    record["record_sha256"] = content_hash(record)
    return record
