"""Cross-provider reconciliation with explicit comparability and quality states."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from nirnay.contracts.canonical_json import canonical_json_bytes
from nirnay.research.market import MarketEvent


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    instrument_id: str
    status: str
    providers: tuple[str, ...]
    receive_skew_ns: int | None
    source_skew_ns: int | None
    price_difference_bps: Decimal | None
    price_basis: str | None
    detail: str


def reconcile_pair(
    a: MarketEvent,
    b: MarketEvent,
    *,
    now_ns: int,
    max_age_ns: int = 5_000_000_000,
    max_receive_skew_ns: int = 2_000_000_000,
    max_source_skew_ns: int = 2_000_000_000,
    max_price_difference_bps: Decimal = Decimal("5"),
) -> ReconciliationResult:
    if not a.instrument_id or a.instrument_id != b.instrument_id:
        raise ValueError("reconciliation requires the same resolved canonical instrument")
    if a.provider == b.provider:
        raise ValueError("cross-feed reconciliation requires two distinct providers")
    if a.provider not in {"upstox", "fyers"} or b.provider not in {"upstox", "fyers"}:
        raise ValueError("only supported broker market-data providers can be cross-reconciled")
    if a.event_kind not in {"quote", "depth"} or b.event_kind not in {"quote", "depth"}:
        raise ValueError(
            "reconciliation requires quote/depth state observations, not inferred trade events"
        )
    if now_ns <= 0 or min(max_age_ns, max_receive_skew_ns, max_source_skew_ns) < 0:
        raise ValueError("reconciliation clock and tolerances must be valid")
    if (
        not isinstance(max_price_difference_bps, Decimal)
        or not max_price_difference_bps.is_finite()
        or max_price_difference_bps < 0
    ):
        raise ValueError("price tolerance must be a finite non-negative Decimal")
    if a.venue is None or b.venue is None or a.venue != b.venue:
        return ReconciliationResult(
            a.instrument_id,
            "venue_mismatch",
            tuple(sorted((a.provider, b.provider))),
            None,
            None,
            None,
            None,
            "canonical instrument mapping does not resolve both observations to the same venue",
        )
    if a.last_trade_time_semantics is None or b.last_trade_time_semantics is None:
        return ReconciliationResult(
            a.instrument_id,
            "source_time_incomparable",
            tuple(sorted((a.provider, b.provider))),
            None,
            None,
            None,
            None,
            "both feeds must expose explicit last-trade timestamp semantics",
        )
    providers = tuple(sorted((a.provider, b.provider)))
    age_a, age_b = now_ns - a.received_utc_ns, now_ns - b.received_utc_ns
    if min(age_a, age_b) < 0:
        return ReconciliationResult(
            a.instrument_id,
            "future_receive_timestamp",
            providers,
            None,
            None,
            None,
            None,
            "runtime clock precedes a receive timestamp",
        )
    if max(age_a, age_b) > max_age_ns:
        return ReconciliationResult(
            a.instrument_id,
            "stale",
            providers,
            None,
            None,
            None,
            None,
            f"provider observation age exceeds {max_age_ns} ns",
        )
    receive_skew = abs(a.received_utc_ns - b.received_utc_ns)
    if receive_skew > max_receive_skew_ns:
        return ReconciliationResult(
            a.instrument_id,
            "receive_time_incomparable",
            providers,
            receive_skew,
            None,
            None,
            None,
            "observations are too far apart in local receive time",
        )



    if a.last_trade_time_ns is None or b.last_trade_time_ns is None:
        return ReconciliationResult(
            a.instrument_id,
            "source_time_incomparable",
            providers,
            receive_skew,
            None,
            None,
            None,
            "one or both providers lack comparable last-trade timestamps",
        )
    source_skew = abs(a.last_trade_time_ns - b.last_trade_time_ns)
    if source_skew > max_source_skew_ns:
        return ReconciliationResult(
            a.instrument_id,
            "source_time_incomparable",
            providers,
            receive_skew,
            source_skew,
            None,
            None,
            "source timestamps exceed configured clock/skew tolerance",
        )
    if "crossed_book" in a.quality_flags or "crossed_book" in b.quality_flags:
        return ReconciliationResult(
            a.instrument_id,
            "invalid_book",
            providers,
            receive_skew,
            source_skew,
            None,
            None,
            "at least one provider reports a crossed book",
        )


    if (
        a.best_bid is not None
        and a.best_ask is not None
        and b.best_bid is not None
        and b.best_ask is not None
    ):
        pa = (a.best_bid.price + a.best_ask.price) / Decimal(2)
        pb = (b.best_bid.price + b.best_ask.price) / Decimal(2)
        price_basis = "two_sided_book_midpoint"
    elif a.last_price is not None and b.last_price is not None:
        pa, pb = a.last_price, b.last_price
        price_basis = "last_traded_price"
    else:
        return ReconciliationResult(
            a.instrument_id,
            "price_basis_incomparable",
            providers,
            receive_skew,
            source_skew,
            None,
            None,
            "both providers must expose comparable two-sided midpoints or last-traded prices",
        )
    if pa <= 0 or pb <= 0:
        return ReconciliationResult(
            a.instrument_id,
            "price_unavailable",
            providers,
            receive_skew,
            source_skew,
            None,
            price_basis,
            "one or both selected price values are non-positive",
        )
    diff_bps = abs(pa - pb) / ((pa + pb) / Decimal(2)) * Decimal(10_000)
    if diff_bps > max_price_difference_bps:
        return ReconciliationResult(
            a.instrument_id,
            "price_divergence",
            providers,
            receive_skew,
            source_skew,
            diff_bps,
            price_basis,
            "cross-provider price difference exceeds tolerance",
        )
    return ReconciliationResult(
        a.instrument_id,
        "consistent_within_tolerance",
        providers,
        receive_skew,
        source_skew,
        diff_bps,
        price_basis,
        "observations are comparable and within configured tolerance",
    )


def reconcile_latest(
    events: list[MarketEvent],
    *,
    now_ns: int,
    max_age_ns: int = 5_000_000_000,
    max_receive_skew_ns: int = 2_000_000_000,
    max_source_skew_ns: int = 2_000_000_000,
    max_price_difference_bps: Decimal = Decimal("5"),
) -> list[ReconciliationResult]:
    """Reconcile latest comparable quote/depth *state*, never inferred LTP events.

    Provider callbacks can emit several canonical observations at one receive
    timestamp (for example a depth snapshot and an LTP observation). Selection
    is deterministic and prefers a two-sided book, then a valid last-trade
    timestamp, then provider-local sequence and event id.
    """
    grouped: dict[str, dict[str, MarketEvent]] = defaultdict(dict)

    def rank(event: MarketEvent) -> tuple[int, int, int, int, str]:
        two_sided = int(event.best_bid is not None and event.best_ask is not None)
        timed = int(
            event.last_trade_time_ns is not None and event.last_trade_time_semantics is not None
        )
        seq = event.local_sequence if event.local_sequence is not None else -1
        return (event.received_utc_ns, two_sided, timed, seq, event.event_id)

    for event in events:
        if event.instrument_id and event.event_kind in {"quote", "depth"}:
            prior = grouped[event.instrument_id].get(event.provider)
            if prior is None or rank(event) > rank(prior):
                grouped[event.instrument_id][event.provider] = event
    results = []
    instruments = sorted({e.instrument_id for e in events if e.instrument_id})
    for instrument in instruments:
        providers = grouped.get(instrument, {})
        if "upstox" in providers and "fyers" in providers:
            results.append(reconcile_pair(
                providers["upstox"],
                providers["fyers"],
                now_ns=now_ns,
                max_age_ns=max_age_ns,
                max_receive_skew_ns=max_receive_skew_ns,
                max_source_skew_ns=max_source_skew_ns,
                max_price_difference_bps=max_price_difference_bps,
            ))
        else:
            present = tuple(sorted(providers))
            results.append(
                ReconciliationResult(
                    instrument,
                    "provider_missing",
                    present,
                    None,
                    None,
                    None,
                    None,
                    "both Upstox and FYERS quote/depth state observations are required",
                )
            )
    return results


@dataclass(frozen=True, slots=True)
class DailyCandle:
    """One normalized daily candle for cross-provider reconciliation."""

    session_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None

    def __post_init__(self) -> None:
        if isinstance(self.session_date, datetime) or not isinstance(
            self.session_date, date
        ):
            raise ValueError("session_date must be a calendar date")
        for name in ("open", "high", "low", "close"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, Decimal):
                raise ValueError(f"{name} must be a Decimal")
            if not value.is_finite() or value <= 0:
                raise ValueError(f"{name} must be positive and finite")
        if self.high < max(self.open, self.close) or self.low > min(
            self.open, self.close
        ):
            raise ValueError("high and low must bracket open and close")
        if self.volume is not None:
            if isinstance(self.volume, bool) or not isinstance(self.volume, Decimal):
                raise ValueError("volume must be a Decimal or None")
            if not self.volume.is_finite() or self.volume < 0:
                raise ValueError("volume must be finite and non-negative")


@dataclass(frozen=True, slots=True)
class DailyDivergence:
    """One field whose two provider values exceed the declared tolerance."""

    session_date: date
    field: str
    primary: str
    secondary: str
    difference: str


@dataclass(frozen=True, slots=True)
class DailyReconciliationReport:
    """Session-denominator reconciliation outcome for one evidence entry."""

    entry_id: str
    status: str
    expected_sessions: int
    primary_sessions: int
    secondary_sessions: int
    matched_sessions: int
    missing_primary: tuple[date, ...]
    missing_secondary: tuple[date, ...]
    extra_primary: tuple[date, ...]
    extra_secondary: tuple[date, ...]
    divergences: tuple[DailyDivergence, ...]
    price_tolerance_bps: Decimal
    volume_tolerance: Decimal | None
    report_digest: str

    def to_dict(self) -> dict:
        """Return the canonical report mapping without its digest field."""
        return {
            "entry_id": self.entry_id,
            "status": self.status,
            "expected_sessions": self.expected_sessions,
            "primary_sessions": self.primary_sessions,
            "secondary_sessions": self.secondary_sessions,
            "matched_sessions": self.matched_sessions,
            "missing_primary": [day.isoformat() for day in self.missing_primary],
            "missing_secondary": [day.isoformat() for day in self.missing_secondary],
            "extra_primary": [day.isoformat() for day in self.extra_primary],
            "extra_secondary": [day.isoformat() for day in self.extra_secondary],
            "divergences": [
                {
                    "session_date": item.session_date.isoformat(),
                    "field": item.field,
                    "primary": item.primary,
                    "secondary": item.secondary,
                    "difference": item.difference,
                }
                for item in self.divergences
            ],
            "price_tolerance_bps": str(self.price_tolerance_bps),
            "volume_tolerance": str(self.volume_tolerance)
            if self.volume_tolerance is not None
            else None,
        }


def _daily_by_date(
    rows: Sequence[DailyCandle], label: str
) -> dict[date, DailyCandle]:
    by_date: dict[date, DailyCandle] = {}
    for row in rows:
        if not isinstance(row, DailyCandle):
            raise ValueError(f"{label} rows must be DailyCandle instances")
        if row.session_date in by_date:
            raise ValueError(f"duplicate {label} candle for {row.session_date}")
        by_date[row.session_date] = row
    return by_date


def reconcile_daily_candles(
    primary: Sequence[DailyCandle],
    secondary: Sequence[DailyCandle],
    *,
    expected_sessions: Sequence[date],
    price_tolerance_bps: Decimal,
    volume_tolerance: Decimal | None = None,
    entry_id: str,
) -> DailyReconciliationReport:
    """Reconcile two daily-candle sets against an expected session denominator."""
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ValueError("entry_id must be a non-empty string")
    if isinstance(price_tolerance_bps, bool) or not isinstance(
        price_tolerance_bps, Decimal
    ):
        raise ValueError("price_tolerance_bps must be a Decimal")
    if not price_tolerance_bps.is_finite() or price_tolerance_bps < 0:
        raise ValueError("price_tolerance_bps must be finite and non-negative")
    if volume_tolerance is not None:
        if isinstance(volume_tolerance, bool) or not isinstance(
            volume_tolerance, Decimal
        ):
            raise ValueError("volume_tolerance must be a Decimal or None")
        if not volume_tolerance.is_finite() or volume_tolerance < 0:
            raise ValueError("volume_tolerance must be finite and non-negative")
    expected = set(expected_sessions)
    if not expected:
        raise ValueError("expected_sessions must be non-empty")
    primary_by_date = _daily_by_date(primary, "primary")
    secondary_by_date = _daily_by_date(secondary, "secondary")
    primary_dates = set(primary_by_date)
    secondary_dates = set(secondary_by_date)
    divergences: list[DailyDivergence] = []
    matched = 0
    for day in sorted(expected & primary_dates & secondary_dates):
        left = primary_by_date[day]
        right = secondary_by_date[day]
        day_divergences: list[DailyDivergence] = []
        for field in ("open", "high", "low", "close"):
            primary_value = getattr(left, field)
            secondary_value = getattr(right, field)
            diff_bps = abs(primary_value - secondary_value) / primary_value * Decimal("10000")
            if diff_bps > price_tolerance_bps:
                day_divergences.append(
                    DailyDivergence(
                        session_date=day,
                        field=field,
                        primary=str(primary_value),
                        secondary=str(secondary_value),
                        difference=str(diff_bps),
                    )
                )
        if (
            volume_tolerance is not None
            and left.volume is not None
            and right.volume is not None
            and abs(left.volume - right.volume) > volume_tolerance
        ):
            day_divergences.append(
                DailyDivergence(
                    session_date=day,
                    field="volume",
                    primary=str(left.volume),
                    secondary=str(right.volume),
                    difference=str(abs(left.volume - right.volume)),
                )
            )
        divergences.extend(day_divergences)
        if not day_divergences:
            matched += 1
    missing_primary = tuple(sorted(expected - primary_dates))
    missing_secondary = tuple(sorted(expected - secondary_dates))
    extra_primary = tuple(sorted(primary_dates - expected))
    extra_secondary = tuple(sorted(secondary_dates - expected))
    passed = (
        not missing_primary
        and not missing_secondary
        and not extra_primary
        and not extra_secondary
        and not divergences
    )
    payload = {
        "entry_id": entry_id,
        "status": "PASS" if passed else "FAIL",
        "expected_sessions": len(expected),
        "primary_sessions": len(primary_by_date),
        "secondary_sessions": len(secondary_by_date),
        "matched_sessions": matched,
        "missing_primary": [day.isoformat() for day in missing_primary],
        "missing_secondary": [day.isoformat() for day in missing_secondary],
        "extra_primary": [day.isoformat() for day in extra_primary],
        "extra_secondary": [day.isoformat() for day in extra_secondary],
        "divergences": [
            {
                "session_date": item.session_date.isoformat(),
                "field": item.field,
                "primary": item.primary,
                "secondary": item.secondary,
                "difference": item.difference,
            }
            for item in divergences
        ],
        "price_tolerance_bps": str(price_tolerance_bps),
        "volume_tolerance": str(volume_tolerance)
        if volume_tolerance is not None
        else None,
    }
    return DailyReconciliationReport(
        entry_id=entry_id,
        status="PASS" if passed else "FAIL",
        expected_sessions=len(expected),
        primary_sessions=len(primary_by_date),
        secondary_sessions=len(secondary_by_date),
        matched_sessions=matched,
        missing_primary=missing_primary,
        missing_secondary=missing_secondary,
        extra_primary=extra_primary,
        extra_secondary=extra_secondary,
        divergences=tuple(divergences),
        price_tolerance_bps=price_tolerance_bps,
        volume_tolerance=volume_tolerance,
        report_digest=hashlib.sha256(canonical_json_bytes(payload)).hexdigest(),
    )
