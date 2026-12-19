"""TradingView datafeed over canonical bars tests."""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import date
from decimal import Decimal

import pytest

from nirnay.data.tradingview_datafeed import (
    DataFeedBar,
    SymbolInfo,
    TradingViewDataFeed,
    create_server,
)

REAL_URLOPEN = urllib.request.urlopen

D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)
D3 = date(2026, 1, 12)
D4 = date(2026, 2, 2)


def _bar(
    symbol: str,
    exchange: str,
    day: date,
    open_price: str,
    high_price: str,
    low_price: str,
    close_price: str,
    volume: str | None,
) -> DataFeedBar:
    return DataFeedBar(
        symbol=symbol,
        exchange=exchange,
        trade_date=day,
        open=Decimal(open_price),
        high=Decimal(high_price),
        low=Decimal(low_price),
        close=Decimal(close_price),
        volume=Decimal(volume) if volume is not None else None,
    )


def _feed() -> TradingViewDataFeed:
    rows = [
        _bar("RELIANCE", "NSE", D1, "100", "110", "95", "105", "1000"),
        _bar("RELIANCE", "NSE", D2, "105", "115", "100", "112", "1500"),
        _bar("RELIANCE", "NSE", D3, "112", "120", "108", "118", "2000"),
        _bar("RELIANCE", "NSE", D4, "118", "125", "110", "121", "500"),
        _bar("ZC", "NYMEX", D1, "50", "55", "48", "52", None),
    ]
    symbols = [
        SymbolInfo("RELIANCE", "NSE", "Reliance Industries", "stock"),
        SymbolInfo("ZC", "NYMEX", "Corn Future", "futures"),
    ]
    return TradingViewDataFeed(rows, symbols=symbols)


def test_config_search_and_resolve_are_canonical_only():
    feed = _feed()
    config = feed.config()
    assert config["supported_resolutions"] == ["D", "W", "M"]
    assert config["supports_search"] is True
    assert [item["value"] for item in config["exchanges"]] == ["NSE", "NYMEX"]
    found = feed.search("reliance")
    assert found == [
        {
            "symbol": "RELIANCE",
            "ticker": "RELIANCE",
            "full_name": "NSE:RELIANCE",
            "description": "Reliance Industries",
            "exchange": "NSE",
            "type": "stock",
        }
    ]
    assert feed.search("", exchange="nymex")[0]["symbol"] == "ZC"
    assert feed.search("", symbol_type="stock")[0]["symbol"] == "RELIANCE"
    resolved = feed.resolve("nse:reliance")
    assert resolved["name"] == "RELIANCE"
    assert resolved["timezone"] == "Asia/Kolkata"
    assert resolved["has_intraday"] is False
    assert resolved["supported_resolutions"] == ["D", "W", "M"]
    with pytest.raises(KeyError, match="unknown symbol"):
        feed.resolve("TCS")


def test_daily_weekly_monthly_history_aggregation():
    feed = _feed()
    daily = feed.history("RELIANCE", "D", 0, 2_000_000_000)
    assert daily["s"] == "ok"
    assert daily["o"] == [100.0, 105.0, 112.0, 118.0]
    assert daily["v"] == [1000.0, 1500.0, 2000.0, 500.0]
    weekly = feed.history("NSE:RELIANCE", "W", 0, 2_000_000_000)
    assert weekly["t"] == [1767571200, 1768176000, 1769990400]
    assert weekly["o"] == [100.0, 112.0, 118.0]
    assert weekly["h"] == [115.0, 120.0, 125.0]
    assert weekly["l"] == [95.0, 108.0, 110.0]
    assert weekly["c"] == [112.0, 118.0, 121.0]
    assert weekly["v"] == [2500.0, 2000.0, 500.0]
    monthly = feed.history("RELIANCE", "1M", 0, 2_000_000_000, countback=1)
    assert monthly["t"] == [1769904000]
    assert monthly["c"] == [121.0]
    futures = feed.history("ZC", "D", 0, 2_000_000_000)
    assert futures["s"] == "ok"
    assert "v" not in futures


def test_history_errors_and_no_data_are_explicit():
    feed = _feed()
    assert feed.history("UNKNOWN", "D", 0, 10)["s"] == "error"
    assert feed.history("RELIANCE", "15", 0, 10)["errmsg"] == "unsupported resolution: '15'"
    assert feed.history("RELIANCE", "D", 10, 0)["s"] == "error"
    assert feed.history("RELIANCE", "D", 0, 10, countback=0)["s"] == "error"
    empty = feed.history("RELIANCE", "D", 0, 10)
    assert empty == {"s": "no_data", "t": [], "o": [], "h": [], "l": [], "c": [], "v": []}


def test_pure_handler_dispatches_udf_paths():
    feed = _feed()
    status, payload = feed.handle("/config")
    assert status == 200
    assert payload["supported_resolutions"] == ["D", "W", "M"]
    status, payload = feed.handle("/search", {"query": ["corn"]})
    assert status == 200
    assert payload["symbols"][0]["full_name"] == "NYMEX:ZC"
    status, payload = feed.handle("/resolve", {"symbol": ["RELIANCE"]})
    assert status == 200
    assert payload["exchange"] == "NSE"
    status, payload = feed.handle(
        "/history",
        {
            "symbol": ["RELIANCE"],
            "resolution": ["D"],
            "from": ["0"],
            "to": ["2000000000"],
            "countback": ["2"],
        },
    )
    assert status == 200
    assert payload["c"] == [118.0, 121.0]
    status, payload = feed.handle("/history", {"symbol": ["RELIANCE"]})
    assert status == 400
    status, payload = feed.handle("/unknown")
    assert status == 404
    status, payload = feed.handle("/time")
    assert status == 200
    assert isinstance(payload["time"], int)


def test_http_server_serves_config_json(monkeypatch):
    """Exercise only a loopback server, restoring the real opener locally."""
    monkeypatch.setattr(urllib.request, "urlopen", REAL_URLOPEN)
    server = create_server(_feed())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        with urllib.request.urlopen(
            f"http://{host}:{port}/config", timeout=5
        ) as response:
            assert response.status == 200
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["supported_resolutions"] == ["D", "W", "M"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_feed_construction_fails_closed():
    with pytest.raises(ValueError, match="non-empty"):
        TradingViewDataFeed([])
    duplicate = [
        _bar("A", "NSE", D1, "1", "1", "1", "1", "1"),
        _bar("A", "NSE", D1, "1", "1", "1", "1", "1"),
    ]
    with pytest.raises(ValueError, match="duplicate canonical bar"):
        TradingViewDataFeed(duplicate)
    with pytest.raises(ValueError, match="undeclared symbols"):
        TradingViewDataFeed(
            [_bar("A", "NSE", D1, "1", "1", "1", "1", "1")],
            symbols=[SymbolInfo("B", "NSE")],
        )
    with pytest.raises(ValueError, match="bracket"):
        _bar("A", "NSE", D1, "10", "9", "11", "10", "1")
