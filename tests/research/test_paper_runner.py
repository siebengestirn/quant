"""Daily paper runner accounting and fail-closed tests."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from nirnay.finance.charges import load_charge_schedule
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
    / "simulation-run-record.v3.schema.json"
)
CHARGE_SCHEDULE_PATH = (
    ROOT
    / "contracts"
    / "fixtures"
    / "charge-schedule-upstox-nse-delivery-synthetic-v1.json"
)
D1 = date(2026, 1, 5)
D2 = date(2026, 1, 6)
D3 = date(2026, 1, 7)
D4 = date(2026, 1, 8)


def _row(
    instrument: str, day: date, open_price: str, close_price: str
) -> DailyBar:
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
    body = {
        key: value for key, value in record.items() if key != "record_sha256"
    }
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
        cash_buffer_bps=Decimal("0"),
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
    assert [
        (fill.side, fill.quantity, str(fill.price)) for fill in result.fills
    ] == [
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
    assert (
        result.gross_pnl
        == result.net_pnl
        + result.fees
        + result.spread_cost
        + result.impact_cost
    )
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
        cash_buffer_bps=Decimal("0"),
    )
    result = run_daily_paper(
        rows,
        {D1: {"A": Decimal("0.5")}, D2: {"B": Decimal("0.5")}},
        config=config,
        run_id="paper-switch",
    )
    assert [
        (fill.trade_date, fill.instrument_id, fill.side)
        for fill in result.fills
    ] == [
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
            [_row("A", D1, "10", "10"), _row("A", D1, "10", "10")],
            {},
            config=config,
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
        partial = [
            _row("A", D1, "10", "10"),
            _row("B", D1, "10", "10"),
            _row("A", D2, "10", "10"),
        ]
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


def _scheduled_config(cash: str = "10000") -> PaperConfig:
    schedule = load_charge_schedule(CHARGE_SCHEDULE_PATH)
    return PaperConfig(
        starting_cash=Decimal(cash),
        fee_bps=Decimal("0"),
        spread_bps=Decimal("0"),
        impact_bps=Decimal("0"),
        cash_buffer_bps=Decimal("0"),
        charge_schedule=schedule,
        expected_schedule_version=schedule.schedule_version,
        expected_schedule_digest=schedule.digest,
    )


def test_versioned_exact_charges_bind_paper_cash_and_replay() -> None:
    rows = [_row("A", D1, "100", "100"), _row("A", D2, "100", "110")]
    config = _scheduled_config()
    result = run_daily_paper(
        rows,
        {D1: {"A": Decimal("0.5")}},
        config=config,
        run_id="paper-exact-charges",
    )
    assert len(result.fills) == 1
    fill = result.fills[0]
    assert fill.quantity == 50
    assert fill.charges is not None
    assert fill.charges.status == "ESTIMATED"
    assert fill.charges.total_paise == 1093
    assert fill.fees == Decimal("5.93")
    assert fill.impact_cost == Decimal("5.00")
    assert fill.spread_cost == Decimal("0")
    assert result.ending_cash == Decimal("4989.07")
    assert result.record["model_config"]["cost_status"] == "ESTIMATED"
    assert result.record["model_config"]["cost_model"] == (
        "BROKER_CHARGE_SCHEDULE_V1"
    )
    assert result.record["engine_config"]["charge_schedule_digest"] == (
        fill.charges.schedule_digest
    )
    assert result.record["fill_rows"][0]["broker_charges"] == (
        fill.charges.as_dict()
    )
    replay = run_daily_paper(
        rows,
        {D1: {"A": Decimal("0.5")}},
        config=config,
        run_id="paper-exact-charges",
    )
    assert replay.record == result.record
    assert replay.daily_states == result.daily_states
    _validate_record(result.record)


def test_scheduled_paper_rejects_fractional_paise_and_mixed_models() -> None:
    schedule = load_charge_schedule(CHARGE_SCHEDULE_PATH)
    with pytest.raises(ValueError, match="cannot mix"):
        PaperConfig(
            starting_cash=Decimal("100"),
            charge_schedule=schedule,
            expected_schedule_version=1,
            expected_schedule_digest=schedule.digest,
        )
    rows = [
        _row("A", D1, "100", "100"),
        _row(
            "A",
            D2,
            "100.0000000000000000000000000001",
            "100.0000000000000000000000000001",
        ),
    ]
    with pytest.raises(ValueError, match="exact integer number of paise"):
        run_daily_paper(
            rows,
            {D1: {"A": Decimal("0.5")}},
            config=_scheduled_config("1000"),
        )


def test_legacy_paper_model_is_explicitly_estimated() -> None:
    rows = [_row("A", D1, "10", "10"), _row("A", D2, "10", "10")]
    result = run_daily_paper(
        rows,
        {D1: {"A": Decimal("0.5")}},
        config=PaperConfig(starting_cash=Decimal("1000")),
    )
    assert result.record["model_config"]["cost_status"] == "ESTIMATED"
    assert result.record["model_config"]["cost_model"] == (
        "LEGACY_ESTIMATED_DECIMAL_BPS"
    )
    assert result.record["fill_rows"][0]["broker_charges"] is None
    _validate_record(result.record)


def _execution_config(**kwargs) -> PaperConfig:
    kwargs.setdefault("cash_buffer_bps", Decimal("0"))
    return PaperConfig(
        starting_cash=Decimal("1000"),
        fee_bps=Decimal("0"),
        spread_bps=Decimal("0"),
        impact_bps=Decimal("0"),
        **kwargs,
    )


def test_participation_cap_partial_fill_and_replay_metrics() -> None:
    rows = [replace(_row("A", day, "10", "10"), volume=100) for day in (D1, D2)]
    config = _execution_config(
        participation_numerator=1,
        participation_denominator=10,
    )
    result = run_daily_paper(
        rows, {D1: {"A": Decimal("1")}}, config=config, run_id="cap"
    )
    assert [(fill.side, fill.quantity) for fill in result.fills] == [
        ("buy", 10)
    ]
    assert result.completion_status == "PARTIAL_UNFILLED"
    assert len(result.residual_orders) == 1
    residual = result.residual_orders[0]
    assert residual.requested_quantity == 100
    assert residual.filled_quantity == 10
    assert residual.unfilled_quantity == 90
    assert residual.participation_capacity == 10
    assert residual.reason == "PARTICIPATION_CAP"
    assert result.record["requested_quantity"] == 100
    assert result.record["filled_quantity"] == 10
    assert result.record["unfilled_quantity"] == 90
    replay = run_daily_paper(
        rows, {D1: {"A": Decimal("1")}}, config=config, run_id="cap"
    )
    assert replay.record == result.record
    _validate_record(result.record)


def test_missing_and_zero_volume_never_create_a_one_share_fill() -> None:
    for volume, reason in (
        (None, "MISSING_VOLUME"),
        (0, "ZERO_PARTICIPATION_CAPACITY"),
    ):
        rows = [
            replace(_row("A", day, "10", "10"), volume=volume)
            for day in (D1, D2)
        ]
        result = run_daily_paper(
            rows,
            {D1: {"A": Decimal("0.5")}},
            config=_execution_config(),
        )
        assert result.fills == ()
        assert result.positions == ()
        assert result.ending_cash == Decimal("1000")
        assert result.residual_orders[0].requested_quantity == 50
        assert result.residual_orders[0].unfilled_quantity == 50
        assert result.residual_orders[0].reason == reason
        assert result.completion_status == "PARTIAL_UNFILLED"
        _validate_record(result.record)


def test_open_gap_band_is_exact_and_rejects_without_a_fill() -> None:
    accepted = run_daily_paper(
        [_row("A", D1, "100", "100"), _row("A", D2, "110", "100")],
        {D1: {"A": Decimal("1")}},
        config=_execution_config(max_open_gap_bps=1000),
    )
    assert accepted.orders[0].submitted_quantity == 10
    assert accepted.fills[0].quantity == 9
    assert accepted.completion_status == "PARTIAL_UNFILLED"
    assert accepted.residual_orders[0].reason == "INSUFFICIENT_CASH"

    rejected = run_daily_paper(
        [_row("A", D1, "100", "100"), _row("A", D2, "111", "100")],
        {D1: {"A": Decimal("1")}},
        config=_execution_config(max_open_gap_bps=1000),
    )
    assert rejected.fills == ()
    assert rejected.ending_cash == Decimal("1000")
    assert rejected.residual_orders[0].reason == "OPEN_PRICE_BAND"
    assert rejected.residual_orders[0].unfilled_quantity == 10
    _validate_record(rejected.record)


def test_order_sizing_requires_an_instrument_specific_decision_close() -> None:
    rows = [
        _row("A", D1, "100", "100"),
        _row("A", D2, "100", "100"),
        _row("B", D2, "100", "100"),
    ]
    with pytest.raises(ValueError, match="missing decision bar for B"):
        run_daily_paper(
            rows,
            {D1: {"B": Decimal("1")}},
            config=_execution_config(max_open_gap_bps=1000),
        )


def test_sell_partial_fill_retains_position_and_residual() -> None:
    rows = [
        _row("A", D1, "10", "10"),
        replace(_row("A", D2, "10", "10"), volume=10),
        _row("A", D3, "10", "10"),
    ]
    result = run_daily_paper(
        rows,
        {D1: {"A": Decimal("1")}, D2: {"A": Decimal("0")}},
        config=_execution_config(),
    )
    assert [(fill.side, fill.quantity) for fill in result.fills] == [
        ("buy", 100),
        ("sell", 10),
    ]
    assert result.positions == (("A", 90),)
    residual = result.residual_orders[0]
    assert residual.side == "sell"
    assert residual.requested_quantity == 100
    assert residual.filled_quantity == 10
    assert residual.unfilled_quantity == 90
    assert residual.reason == "PARTICIPATION_CAP"
    assert result.record["requested_quantity"] == 200
    assert result.record["filled_quantity"] == 110
    assert result.record["unfilled_quantity"] == 90
    _validate_record(result.record)


def test_negative_equity_fails_before_an_oversell() -> None:
    rows = [_row("A", day, "0.01", "0.01") for day in (D1, D2, D3, D4)]
    with pytest.raises(ValueError, match="negative equity"):
        run_daily_paper(
            rows,
            {
                D1: {"A": Decimal("1")},
                D2: {"A": Decimal("0.99")},
                D3: {"A": Decimal("0")},
            },
            config=_scheduled_config("1"),
        )


def test_open_gap_comparison_avoids_decimal_subtraction_rounding() -> None:
    rows = [
        _row("A", D1, "1", "1"),
        _row("A", D2, "1.110000000000000000000000000001", "1"),
    ]
    result = run_daily_paper(
        rows,
        {D1: {"A": Decimal("1")}},
        config=_execution_config(max_open_gap_bps=1100),
    )
    assert result.fills == ()
    assert result.residual_orders[0].reason == "OPEN_PRICE_BAND"


def test_v1_and_v2_schemas_remain_compatible_with_legacy_projections() -> None:
    result = run_daily_paper(
        [_row("A", D1, "10", "10"), _row("A", D2, "10", "10")],
        {D1: {"A": Decimal("0.5")}},
        config=_execution_config(),
    )
    assert result.record["schema_version"] == 3
    v2 = {
        key: value
        for key, value in result.record.items()
        if key not in {"order_rows", "orders_digest"}
    }
    v2["schema_version"] = 2
    v2["residual_orders"] = [
        {
            key: value
            for key, value in row.items()
            if key != "liquidity_reference_date"
        }
        for row in v2["residual_orders"]
    ]
    v2["emitted_digest"] = content_hash(
        {
            "fills": v2["fill_rows"],
            "cash_rows": v2["cash_rows"],
            "residual_orders": v2["residual_orders"],
        }
    )
    v2["record_sha256"] = content_hash(
        {key: value for key, value in v2.items() if key != "record_sha256"}
    )
    v2_schema = json.loads(
        SCHEMA_PATH.with_name(
            "simulation-run-record.v2.schema.json"
        ).read_text()
    )
    Draft202012Validator(v2_schema).validate(v2)

    legacy = {
        key: value
        for key, value in v2.items()
        if key
        not in {
            "completion_status",
            "residual_orders",
            "filled_quantity",
            "unfilled_quantity",
            "requested_quantity",
        }
    }
    legacy["schema_version"] = 1
    legacy["fill_rows"] = [
        {key: value for key, value in row.items() if key != "broker_charges"}
        for row in legacy["fill_rows"]
    ]
    legacy["emitted_digest"] = content_hash(
        {"fills": legacy["fill_rows"], "cash_rows": legacy["cash_rows"]}
    )
    legacy["record_sha256"] = content_hash(
        {key: value for key, value in legacy.items() if key != "record_sha256"}
    )
    schema = json.loads(
        SCHEMA_PATH.with_name(
            "simulation-run-record.v1.schema.json"
        ).read_text()
    )
    Draft202012Validator(schema).validate(legacy)


def test_execution_session_volume_cannot_change_preopen_orders_or_fills() -> (
    None
):
    def run(execution_volume: int | None):
        rows = [
            replace(_row("A", D1, "10", "10"), volume=100),
            replace(_row("A", D2, "10", "10"), volume=execution_volume),
        ]
        return run_daily_paper(
            rows,
            {D1: {"A": Decimal("1")}},
            config=_execution_config(
                participation_numerator=1,
                participation_denominator=10,
            ),
            run_id="prior-liquidity-only",
        )

    zero_future_volume = run(0)
    huge_future_volume = run(10**12)
    missing_future_volume = run(None)
    assert zero_future_volume.orders == huge_future_volume.orders
    assert zero_future_volume.orders == missing_future_volume.orders
    assert zero_future_volume.fills == huge_future_volume.fills
    assert zero_future_volume.fills == missing_future_volume.fills
    assert (
        zero_future_volume.residual_orders == huge_future_volume.residual_orders
    )
    assert zero_future_volume.daily_states == huge_future_volume.daily_states
    order = zero_future_volume.orders[0]
    assert order.submitted_quantity == 100
    assert order.participation_capacity == 10
    assert order.liquidity_reference_date == D1
    assert order.liquidity_reference_volume == 100
    assert zero_future_volume.fills[0].quantity == 10
    assert (
        zero_future_volume.record["order_rows"]
        == (huge_future_volume.record["order_rows"])
    )


def test_execution_open_cannot_retroactively_resize_submitted_order() -> None:
    def run(open_price: str):
        return run_daily_paper(
            [
                _row("A", D1, "100", "100"),
                _row("A", D2, open_price, "100"),
            ],
            {D1: {"A": Decimal("0.5")}},
            config=_execution_config(),
            run_id="fixed-preopen-quantity",
        )

    unchanged = run("100")
    gapped = run("105")
    assert unchanged.orders == gapped.orders
    assert unchanged.orders[0].submitted_quantity == 5
    assert unchanged.orders[0].reference_price == Decimal("100")
    assert unchanged.fills[0].quantity == gapped.fills[0].quantity == 5
    assert gapped.fills[0].price == Decimal("105")
    assert unchanged.fills[0].client_order_id == unchanged.orders[0].order_id
    assert gapped.fills[0].client_order_id == gapped.orders[0].order_id


def test_default_cash_buffer_sizes_orders_from_prior_reference_only() -> None:
    result = run_daily_paper(
        [_row("A", D1, "10", "10"), _row("A", D2, "10", "10")],
        {D1: {"A": Decimal("1")}},
        config=PaperConfig(
            starting_cash=Decimal("1000"),
            fee_bps=Decimal("0"),
            spread_bps=Decimal("0"),
            impact_bps=Decimal("0"),
        ),
    )
    assert result.record["engine_config"]["cash_buffer_bps"] == "100"
    assert result.orders[0].reference_price == Decimal("10")
    assert result.orders[0].sizing_price == Decimal("10.10")
    assert result.orders[0].submitted_quantity == 99
    assert result.fills[0].quantity == 99
    _validate_record(result.record)


def test_execution_config_rejects_invalid_participation_and_gap_domains() -> (
    None
):
    for kwargs in (
        {"participation_numerator": 0},
        {"participation_denominator": 0},
        {"participation_numerator": 2, "participation_denominator": 1},
        {"participation_numerator": True},
        {"max_open_gap_bps": -1},
        {"max_open_gap_bps": True},
        {"cash_buffer_bps": Decimal("-1")},
        {"cash_buffer_bps": Decimal("10001")},
        {"cash_buffer_bps": True},
        {"execution_model": "OPENING_AUCTION"},
    ):
        with pytest.raises(ValueError):
            _execution_config(**kwargs)
