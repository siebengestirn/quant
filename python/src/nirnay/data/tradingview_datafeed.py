"""TradingView-compatible datafeed over Nirnay canonical daily bars.

This is a downstream visualization adapter only. It serves bars already
held by Nirnay in the TradingView UDF shape and never fetches, ingests or
accepts market data from TradingView or any other external source. The
pure request handler is dependency-free; the optional HTTP wrapper uses
only the Python standard library.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

_EPOCH_DAY = date(1970, 1, 1)
_SECONDS_PER_DAY = 86_400
_RESOLUTION_ALIASES = {
    "D": "D",
    "1D": "D",
    "W": "W",
    "1W": "W",
    "M": "M",
    "1M": "M",
}
_EXCHANGE_TIMEZONES = {
    "NSE": "Asia/Kolkata",
    "BSE": "Asia/Kolkata",
    "MSEI": "Asia/Kolkata",
    "NSEIX": "Asia/Kolkata",
    "INDIAINX": "Asia/Kolkata",
    "HKEX": "Asia/Hong_Kong",
    "SGX": "Asia/Singapore",
    "CBOE": "America/Chicago",
    "CFE": "America/Chicago",
    "ICEUS": "America/New_York",
    "NYMEX": "America/New_York",
    "CME": "America/Chicago",
    "NASDAQ": "America/New_York",
    "NYSE": "America/New_York",
}


def _epoch_seconds(day: date) -> int:
    return (day - _EPOCH_DAY).days * _SECONDS_PER_DAY


def _decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be a number") from exc
    if not number.is_finite():
        raise ValueError(f"{field} must be finite")
    return number


@dataclass(frozen=True, slots=True)
class DataFeedBar:
    """One canonical daily bar served to the visualization layer."""

    symbol: str
    exchange: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if not isinstance(self.exchange, str) or not self.exchange.strip():
            raise ValueError("exchange must be a non-empty string")
        if isinstance(self.trade_date, datetime) or not isinstance(self.trade_date, date):
            raise ValueError("trade_date must be a calendar date")
        for name in ("open", "high", "low", "close"):
            price = _decimal(getattr(self, name), name)
            if price <= 0:
                raise ValueError(f"{name} must be positive")
            object.__setattr__(self, name, price)
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("high and low must bracket open and close")
        if self.volume is not None:
            volume = _decimal(self.volume, "volume")
            if volume < 0:
                raise ValueError("volume must be non-negative")
            object.__setattr__(self, "volume", volume)


@dataclass(frozen=True, slots=True)
class SymbolInfo:
    """Display metadata for one canonical symbol."""

    symbol: str
    exchange: str
    description: str = ""
    symbol_type: str = "stock"

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if not isinstance(self.exchange, str) or not self.exchange.strip():
            raise ValueError("exchange must be a non-empty string")
        if not self.description:
            object.__setattr__(self, "description", self.symbol)

    @property
    def full_name(self) -> str:
        """Return the exchange-qualified display symbol."""
        return f"{self.exchange}:{self.symbol}"


class TradingViewDataFeed:
    """Serve Nirnay canonical daily bars in TradingView UDF shape."""

    def __init__(
        self,
        bars: Sequence[DataFeedBar],
        *,
        symbols: Sequence[SymbolInfo] | None = None,
    ) -> None:
        if not bars:
            raise ValueError("canonical bars must be non-empty")
        grouped: dict[str, list[DataFeedBar]] = {}
        seen: set[tuple[str, date]] = set()
        for bar in bars:
            if not isinstance(bar, DataFeedBar):
                raise ValueError("bars must be DataFeedBar instances")
            key = (bar.symbol, bar.trade_date)
            if key in seen:
                raise ValueError(f"duplicate canonical bar for {bar.symbol} on {bar.trade_date}")
            seen.add(key)
            grouped.setdefault(bar.symbol, []).append(bar)
        for symbol_bars in grouped.values():
            symbol_bars.sort(key=lambda item: item.trade_date)
        self._bars = grouped
        if symbols is not None:
            info_by_symbol: dict[str, SymbolInfo] = {}
            for info in symbols:
                if not isinstance(info, SymbolInfo):
                    raise ValueError("symbols must be SymbolInfo instances")
                if info.symbol in info_by_symbol:
                    raise ValueError(f"duplicate symbol info for {info.symbol}")
                info_by_symbol[info.symbol] = info
            unknown = sorted(set(grouped) - set(info_by_symbol))
            if unknown:
                raise ValueError(f"bars reference undeclared symbols: {', '.join(unknown)}")
            self._symbols = info_by_symbol
        else:
            self._symbols = {
                symbol: SymbolInfo(
                    symbol=symbol,
                    exchange=symbol_bars[0].exchange,
                    description=symbol,
                )
                for symbol, symbol_bars in grouped.items()
            }
        self._lookup: dict[str, SymbolInfo] = {}
        for info in self._symbols.values():
            self._lookup[info.symbol.lower()] = info
            self._lookup[info.full_name.lower()] = info

    def _info_for(self, symbol: object) -> SymbolInfo | None:
        if not isinstance(symbol, str):
            return None
        return self._lookup.get(symbol.strip().lower())

    def config(self) -> dict:
        """Return the UDF service configuration for this canonical feed."""
        return {
            "supports_search": True,
            "supports_group_request": False,
            "supports_marks": False,
            "supports_timescale_marks": False,
            "supports_time": True,
            "has_no_information": False,
            "supported_resolutions": ["D", "W", "M"],
            "exchanges": [
                {"name": exchange, "value": exchange, "desc": exchange}
                for exchange in sorted({info.exchange for info in self._symbols.values()})
            ],
            "symbols_types": [
                {"name": symbol_type, "value": symbol_type}
                for symbol_type in sorted(
                    {info.symbol_type for info in self._symbols.values()}
                )
            ],
            "data_status": "endofday",
        }

    def search(
        self,
        query: str = "",
        *,
        exchange: str = "",
        symbol_type: str = "",
    ) -> list[dict]:
        """Search canonical symbols by ticker, full name or description."""
        needle = query.strip().lower()
        results: list[dict] = []
        for info in sorted(self._symbols.values(), key=lambda item: item.full_name):
            if exchange and info.exchange.lower() != exchange.strip().lower():
                continue
            if symbol_type and info.symbol_type.lower() != symbol_type.strip().lower():
                continue
            haystack = f"{info.symbol} {info.full_name} {info.description}".lower()
            if needle and needle not in haystack:
                continue
            results.append(
                {
                    "symbol": info.symbol,
                    "ticker": info.symbol,
                    "full_name": info.full_name,
                    "description": info.description,
                    "exchange": info.exchange,
                    "type": info.symbol_type,
                }
            )
        return results

    def resolve(self, symbol: str) -> dict:
        """Resolve one canonical symbol to TradingView symbol metadata."""
        info = self._info_for(symbol)
        if info is None:
            raise KeyError(f"unknown symbol: {symbol!r}")
        return {
            "name": info.symbol,
            "ticker": info.symbol,
            "full_name": info.full_name,
            "description": info.description,
            "exchange": info.exchange,
            "listed_exchange": info.exchange,
            "type": info.symbol_type,
            "session": "any",
            "timezone": _EXCHANGE_TIMEZONES.get(info.exchange.upper(), "Etc/UTC"),
            "minmov": 1,
            "pricescale": 100,
            "has_intraday": False,
            "has_daily": True,
            "has_weekly_and_monthly": True,
            "supported_resolutions": ["D", "W", "M"],
            "data_status": "endofday",
            "currency": "INR" if info.exchange.upper() in {"NSE", "BSE", "MSEI", "NSEIX", "INDIAINX"} else "USD",
        }

    def _aggregate(self, symbol: str, resolution: str) -> list[dict]:
        buckets: dict[date, dict] = {}
        order: list[date] = []
        for bar in self._bars[symbol]:
            if resolution == "D":
                bucket_day = bar.trade_date
            elif resolution == "W":
                bucket_day = bar.trade_date - timedelta(days=bar.trade_date.weekday())
            else:
                bucket_day = bar.trade_date.replace(day=1)
            current = buckets.get(bucket_day)
            if current is None:
                current = {
                    "time": _epoch_seconds(bucket_day),
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                    "volume_complete": bar.volume is not None,
                }
                buckets[bucket_day] = current
                order.append(bucket_day)
                continue
            current["high"] = max(current["high"], bar.high)
            current["low"] = min(current["low"], bar.low)
            current["close"] = bar.close
            if bar.volume is None:
                current["volume_complete"] = False
            elif current["volume_complete"]:
                current["volume"] = (current["volume"] or _decimal(0, "volume")) + bar.volume
        return [buckets[day] for day in sorted(order)]

    def history(
        self,
        symbol: str,
        resolution: str,
        from_ts: int,
        to_ts: int,
        *,
        countback: int | None = None,
    ) -> dict:
        """Return aggregated canonical history in UDF arrays."""
        info = self._info_for(symbol)
        if info is None:
            return {"s": "error", "errmsg": f"unknown symbol: {symbol!r}"}
        normalized = _RESOLUTION_ALIASES.get(str(resolution).strip().upper())
        if normalized is None:
            return {"s": "error", "errmsg": f"unsupported resolution: {resolution!r}"}
        if (
            isinstance(from_ts, bool)
            or isinstance(to_ts, bool)
            or not isinstance(from_ts, int)
            or not isinstance(to_ts, int)
        ):
            return {"s": "error", "errmsg": "from and to must be integer epoch seconds"}
        if from_ts > to_ts:
            return {"s": "error", "errmsg": "from must not exceed to"}
        if countback is not None and (
            isinstance(countback, bool) or not isinstance(countback, int) or countback < 1
        ):
            return {"s": "error", "errmsg": "countback must be a positive integer"}
        selected = [
            bucket
            for bucket in self._aggregate(info.symbol, normalized)
            if from_ts <= bucket["time"] <= to_ts
        ]
        if countback is not None:
            selected = selected[-countback:]
        if not selected:
            return {"s": "no_data", "t": [], "o": [], "h": [], "l": [], "c": [], "v": []}
        payload: dict = {
            "s": "ok",
            "t": [bucket["time"] for bucket in selected],
            "o": [float(bucket["open"]) for bucket in selected],
            "h": [float(bucket["high"]) for bucket in selected],
            "l": [float(bucket["low"]) for bucket in selected],
            "c": [float(bucket["close"]) for bucket in selected],
        }
        if all(bucket["volume_complete"] for bucket in selected):
            payload["v"] = [float(bucket["volume"]) for bucket in selected]
        return payload

    def time(self, now_ts: int | None = None) -> int:
        """Return the service epoch second, optionally from an injected clock."""
        if now_ts is None:
            return int(time.time())
        if isinstance(now_ts, bool) or not isinstance(now_ts, int):
            raise ValueError("now_ts must be an integer epoch second")
        return now_ts

    def handle(
        self,
        path: str,
        query: Mapping[str, Sequence[str] | str] | None = None,
    ) -> tuple[int, dict]:
        """Dispatch one UDF request path without any network or I/O."""
        params: dict[str, str] = {}
        for key, value in (query or {}).items():
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                params[key] = str(value[0]) if value else ""
            else:
                params[key] = str(value)
        endpoint = "/" + path.strip().strip("/")
        if endpoint == "/config":
            return 200, self.config()
        if endpoint == "/time":
            return 200, {"time": self.time()}
        if endpoint == "/search":
            return 200, {
                "symbols": self.search(
                    params.get("query", ""),
                    exchange=params.get("exchange", ""),
                    symbol_type=params.get("type", params.get("symbol_type", "")),
                )
            }
        if endpoint == "/resolve":
            symbol = params.get("symbol", "")
            if not symbol:
                return 400, {"s": "error", "errmsg": "symbol is required"}
            try:
                return 200, self.resolve(symbol)
            except KeyError as exc:
                return 404, {"s": "error", "errmsg": str(exc)}
        if endpoint == "/history":
            try:
                from_ts = int(params.get("from", ""))
                to_ts = int(params.get("to", ""))
            except (TypeError, ValueError):
                return 400, {"s": "error", "errmsg": "from and to are required epoch seconds"}
            countback: int | None = None
            if params.get("countback"):
                try:
                    countback = int(params["countback"])
                except ValueError:
                    return 400, {"s": "error", "errmsg": "countback must be an integer"}
            payload = self.history(
                params.get("symbol", ""),
                params.get("resolution", ""),
                from_ts,
                to_ts,
                countback=countback,
            )
            status = 400 if payload.get("s") == "error" else 200
            return status, payload
        return 404, {"s": "error", "errmsg": f"unknown endpoint: {path!r}"}


def make_http_handler(feed: TradingViewDataFeed):
    """Build a stdlib HTTP handler class serving one feed instance."""

    class DataFeedHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            status, payload = feed.handle(parsed.path, parse_qs(parsed.query))
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    return DataFeedHandler


def create_server(
    feed: TradingViewDataFeed,
    host: str = "127.0.0.1",
    port: int = 0,
) -> HTTPServer:
    """Create (but do not start) a localhost visualization HTTP server."""
    return HTTPServer((host, port), make_http_handler(feed))
