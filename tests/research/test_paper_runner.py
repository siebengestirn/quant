"""Daily paper runner accounting and fail-closed tests."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from nirnay.research.experiments.schema import content_hash
from nirnay.research.paper import DailyBar, PaperConfig, run_daily_paper

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = (
    ROOT
    / "python"
    / "src"
    / "nirnay"
    / "resources"
    / "schemas"
    / "research"
    / "simulation-run-record.v1.schema.json"
)
D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)
D3 = date(2026, 1, 7)


def _row(instrument: str, day: date, open_price: str, close_price: str) -> DailyBar:
    return DailyBar(
        instrument_id=instrument,
        trade_date=day,
        open=Decimal(open_price),
        high=Decimal(max(open_price, close_price, key=Decimal)),
        low=Decimal(min(open_price, close_price, key=Decimal)),
        close=Decimal(close_price),
        volume=1000,
    )


def _validate_record(record: dict) -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = sorted(Draft202012Validator(schema).iter_errors(record), key=str)
    assert errors == []
    body = {key: value for key, value in record.items() if key != "record_sha256"}
    assert record["record_sha256"] == content_hash(body)


def test_next_open_rebalance_exact_decimal_accounting():
    rows = [
        _row("A", D1, "100", "100"),
        _row("A", D2, "100", "110"),
        _row("A", D3, "110", "121"),
    ]
    config = PaperConfig(
        starting_cash=Decimal("10000"),
        fee_bps=Decimal("2"),
        spread_bps=Decimal("1"),
        impact_bps=Decimal("1"),
    )
    result = run_daily_paper(
        rows,
        {
            D1: {"A": Decimal("0.5")},
            D2: {"A": Decimal("1")},
        },
        config=config,
        run_id="paper-exact",
    )
    assert [(fill.side, fill.quantity, str(fill.price)) for fill in result.fills] == [
        ("buy", 50, "100"),
        ("buy", 45, "110"),
    ]
    assert result.daily_states[1].cash == Decimal("4998.0000")
    assert result.daily_states[1].equity == Decimal("10498.0000")
    assert result.ending_cash == Decimal("46.02000000")
    assert result.positions == (("A", 95),)
    assert result.net_pnl == Decimal("1541.02000000")
    assert result.fees == Decimal("1.99000000")
    assert result.spread_cost == Decimal("0.99500000")
    assert result.impact_cost == Decimal("0.99500000")
    assert result.gross_pnl == result.net_pnl + result.fees + result.spread_cost + result.impact_cost
    assert result.record["positions"] == [["A", 95]]
    assert result.record["unmarked_residual"] is False
    _validate_record(result.record)


def test_sells_execute_before_buys_on_rebalance():
    rows = [
        _row("A", D1, "10", "10"),
        _row("B", D1, "10", "10"),
        _row("A", D2, "10", "10"),
        _row("B", D2, "10", "10"),
        _row("A", D3, "10", "10"),
        _row("B", D3, "10", "10"),
    ]
    config = PaperConfig(
        starting_cash=Decimal("1000"),
        fee_bps=Decimal("0"),
        spread_bps=Decimal("0"),
        impact_bps=Decimal("0"),
    )
    result = run_daily_paper(
        rows,
        {D1: {"A": Decimal("0.5")}, D2: {"B": Decimal("0.5")}},
        config=config,
        run_id="paper-switch",
    )
    assert [(fill.trade_date, fill.instrument_id, fill.side) for fill in result.fills] == [
        (D2, "A", "buy"),
        (D3, "A", "sell"),
        (D3, "B", "buy"),
    ]
    assert result.positions == (("B", 50),)
    assert result.ending_cash == Decimal("500")
    _validate_record(result.record)


def test_buy_quantity_is_reduced_to_affordable_cash():
    rows = [_row("A", D1, "10", "10"), _row("A", D2, "10", "10")]
    config = PaperConfig(
        starting_cash=Decimal("100"),
        fee_bps=Decimal("1000"),
        spread_bps=Decimal("0"),
        impact_bps=Decimal("0"),
    )
    result = run_daily_paper(
        rows, {D1: {"A": Decimal("1")}}, config=config, run_id="paper-afford"
    )
    assert result.fills[0].quantity == 9
    assert result.ending_cash == Decimal("1")
    assert result.positions == (("A", 9),)


def test_flat_run_has_empty_fills_and_valid_record():
    rows = [_row("A", D1, "10", "10"), _row("A", D2, "10", "11")]
    result = run_daily_paper(
        rows,
        {},
        config=PaperConfig(starting_cash=Decimal("250")),
        run_id="paper-flat",
    )
    assert result.fills == ()
    assert result.net_pnl == Decimal("0")
    assert result.record["fill_rows"] == []
    assert result.record["cash_rows"] == []
    _validate_record(result.record)


def test_paper_inputs_fail_closed():
    rows = [_row("A", D1, "10", "10"), _row("A", D2, "10", "10")]
    config = PaperConfig(starting_cash=Decimal("1000"))
    with pytest.raises(ValueError, match="no subsequent bar date"):
        run_daily_paper(rows, {D2: {"A": Decimal("0.5")}}, config=config)
    with pytest.raises(ValueError, match="duplicate daily bar"):
        run_daily_paper(
            [_row("A", D1, "10", "10"), _row("A", D1, "10", "10")], {}, config=config
        )
    with pytest.raises(ValueError, match="sum above 1"):
        run_daily_paper(
            rows,
            {D1: {"A": Decimal("0.6"), "B": Decimal("0.6")}},
            config=config,
        )
    with pytest.raises(ValueError, match="non-negative"):
        run_daily_paper(rows, {D1: {"A": Decimal("-0.1")}}, config=config)
    with pytest.raises(ValueError, match="missing execution bar"):
        partial = [_row("A", D1, "10", "10"), _row("B", D1, "10", "10"), _row("A", D2, "10", "10")]
        run_daily_paper(partial, {D1: {"B": Decimal("0.5")}}, config=config)
    with pytest.raises(ValueError, match="bracket"):
        DailyBar(
            instrument_id="A",
            trade_date=D1,
            open=Decimal("10"),
            high=Decimal("9"),
            low=Decimal("11"),
            close=Decimal("10"),
        )
