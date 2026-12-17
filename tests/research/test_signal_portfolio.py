"""Registered signal-to-portfolio integration and rejection tests."""

from __future__ import annotations

import copy
import json
import math
from dataclasses import replace
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

import pytest

from nirnay.research.experiments import (
    ExperimentRegistry,
    build_search_space,
    content_hash,
    holdout_key,
)
from nirnay.research.features import FeatureLineage
from nirnay.research.features.registry import feature_digest_for
from nirnay.research.paper import DailyBar, PaperConfig, run_daily_paper
from nirnay.research.portfolio import (
    LiquidityEstimate,
    PortfolioConstraints,
    build_registered_xs_forecast,
    build_signal_portfolio,
    minimum_variance,
    optimize_registered_forecast,
)
from nirnay.research.strategies.cross_sectional import xs_scores
from nirnay.research.strategies.registry import (
    get_strategy_spec,
    strategy_digest_for,
)

BASE_NS = 1_700_000_000_000_000_000
STEP_NS = 60_000_000_000
DATASET_ID = "fixture:signal-panel"
DATASET_VERSION = DATASET_ID + ":" + "b" * 16
VALIDATION = {"start_index": 61, "end_index": 90}
HOLDOUT = {"start_index": 91, "end_index": 120}
PARAMS = {"lookback": 2, "budget": 1.0, "mode": "long_top"}


def _panel() -> dict[str, list[float]]:
    return {
        "asset-a": [100.0, 102.0, 104.0, 106.0, 108.0, 110.0],
        "asset-b": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
        "asset-c": [100.0, 100.0, 101.0, 100.0, 101.0, 100.0],
    }


def _timestamps() -> list[int]:
    return [BASE_NS + index * STEP_NS for index in range(6)]


def _decision() -> int:
    return _timestamps()[-1] + 10


def _lineage() -> FeatureLineage:
    return FeatureLineage(
        feature_version="technical.v1",
        definition_sha256="8" * 64,
        as_of_utc_ns=_timestamps()[-1],
        knowledge_utc_ns=BASE_NS - 1,
        declared_config={"window": PARAMS["lookback"]},
    )


def _dataset_lineage() -> dict:
    return {
        "data_sha256": "a" * 64,
        "input_sha256": "b" * 64,
        "code_digest": "c" * 64,
        "config_digest": "d" * 64,
        "source_event_hashes": ["e" * 64],
        "source_frame_hashes": ["f" * 64],
        "listing_source_hashes": ["1" * 64],
        "corporate_action_source_hashes": [],
    }


def _feature_digest() -> str:
    return feature_digest_for("technical.v1", _lineage().declared_config)


def _record(experiment_id: str, alpha_per_score: float) -> dict:
    spec = get_strategy_spec("cross_sectional_momentum.v1")
    feature_digest = _feature_digest()
    return {
        "experiment_id": experiment_id,
        "hypothesis": (
            "Registered score calibration supplies research forecasts only."
        ),
        "economic_rationale": (
            "Cross-sectional score persistence is hypothesized."
        ),
        "dataset_ref": DATASET_VERSION,
        "dataset_manifest_sha256": "9" * 64,
        "dataset_point_in_time": True,
        "code_revision": "test-revision",
        "config": {
            "strategy_params": dict(PARAMS),
            "signal_forecast": {
                "schema_version": 1,
                "score_calibration": "cross_sectional_demeaned_v1",
                "alpha_per_score": alpha_per_score,
                "covariance_window": 3,
                "covariance_shrinkage": 0.1,
                "max_age_ns": 1_000,
            },
        },
        "status": "registered",
        "registered_at_utc": "2026-11-12T00:00:00Z",
        "falsification_rule": (
            "The declared research process may reject the hypothesis."
        ),
        "dataset_id": DATASET_ID,
        "dataset_origin": "SYNTHETIC",
        "dataset_version": DATASET_VERSION,
        "dataset_lineage": _dataset_lineage(),
        "universe_id": "fixture-universe",
        "feature_version": "technical.v1",
        "feature_digest": feature_digest,
        "strategy_code_hash": strategy_digest_for(spec),
        "search_space": build_search_space(
            "cross_sectional_momentum",
            [dict(PARAMS)],
            train_period={"start_index": 1, "end_index": 60},
        ),
        "attempted_configs": [],
        "validation_period": VALIDATION,
        "holdout_period": HOLDOUT,
        "holdout_key": holdout_key(
            DATASET_VERSION,
            "fixture-universe",
            "technical.v1",
            VALIDATION,
            HOLDOUT,
            feature_digest=feature_digest,
        ),
        "cost_model": {
            "assumptions": {"one_way_bps": 0.0},
            "cost_model_sha256": content_hash({"one_way_bps": 0.0}),
        },
        "execution_assumptions": {"execution_latency_model": "not_modelled"},
        "bar_kind": "minute",
        "bar_interval_ns": STEP_NS,
        "bar_timezone": "UTC",
        "bar_anchor": "bar_close",
        "timestamp_semantics": "bar_close",
        "calendar_id": "synthetic:fixed-1m-v1",
        "calendar_source": "checked_in_fixture",
        "calendar_timezone": "UTC",
        "calendar_sha256": "a" * 64,
        "session_definition": "Abstract fixed-interval score observations.",
        "annualization_basis": "synthetic_declared",
        "periods_per_year": 525_600.0,
        "point_in_time_basis": "chronological_only",
    }


def _registry(tmp_path, experiment_id: str = "SIG-0001", alpha: float = 1.0):
    registry = ExperimentRegistry(tmp_path / f"{experiment_id}.sqlite3")
    registry.register(_record(experiment_id, alpha))
    return registry


def _receipt() -> dict:
    lineage = _lineage()
    dataset_lineage = _dataset_lineage()
    return {
        "dataset_id": DATASET_ID,
        "dataset_version": DATASET_VERSION,
        "dataset_manifest_sha256": "9" * 64,
        "dataset_lineage": dataset_lineage,
        "dataset_lineage_sha256": content_hash(dataset_lineage),
        "feature_version": "technical.v1",
        "feature_digest": _feature_digest(),
        "feature_lineage": lineage.as_dict(),
        "feature_lineage_sha256": lineage.digest(),
    }


def _forecast(registry: ExperimentRegistry, experiment_id: str = "SIG-0001"):
    return build_registered_xs_forecast(
        registry,
        experiment_id,
        _panel(),
        panel_timestamps_ns=_timestamps(),
        decision_utc_ns=_decision(),
        dataset_feature_receipt=_receipt(),
    )


def _sectors() -> dict[str, str]:
    return {"asset-a": "alpha", "asset-b": "beta", "asset-c": "gamma"}


def _constraints(
    *,
    name_limits: dict[str, Decimal] | None = None,
    sector_limits: dict[str, Decimal] | None = None,
    turnover: Decimal = Decimal("2"),
    volatility: float = 100.0,
    risk_aversion: float = 1.0,
) -> PortfolioConstraints:
    names = tuple(_panel())
    return PortfolioConstraints(
        name_weight_limits=(
            name_limits
            if name_limits is not None
            else {name: Decimal("1") for name in names}
        ),
        sector_weight_limits=(
            sector_limits
            if sector_limits is not None
            else {sector: Decimal("1") for sector in _sectors().values()}
        ),
        turnover_budget=turnover,
        max_volatility=volatility,
        risk_aversion=risk_aversion,
    )


def _liquidity(
    values: dict[str, Decimal] | None = None,
) -> dict[str, LiquidityEstimate]:
    estimates = {}
    for name in _panel():
        estimates[name] = LiquidityEstimate(
            average_daily_value=(values or {}).get(name, Decimal("1000000")),
            participation_limit=Decimal("1"),
            as_of_utc_ns=_decision(),
        )
    return estimates


def _reference_values() -> dict[str, Decimal]:
    return {name: Decimal("100") for name in _panel()}


def _optimize(
    registry: ExperimentRegistry,
    forecast,
    *,
    previous: dict[str, int] | None = None,
    capital: Decimal = Decimal("10000"),
    prices: dict[str, Decimal] | None = None,
    liquidity: dict[str, LiquidityEstimate] | None = None,
    sectors: dict[str, str] | None = None,
    constraints: PortfolioConstraints | None = None,
    trusted_forecast_sha256: str | None = None,
):
    return optimize_registered_forecast(
        forecast,
        registry=registry,
        expected_forecast_receipt_sha256=(
            trusted_forecast_sha256 or forecast.receipt_digest()
        ),
        previous_holdings=previous or {name: 0 for name in _panel()},
        capital=capital,
        reference_prices=prices or _reference_values(),
        liquidity_estimates=liquidity or _liquidity(),
        sectors=sectors or _sectors(),
        constraints=constraints or _constraints(),
    )


def test_forecast_alpha_uses_scores_and_history_only_for_covariance(tmp_path):
    registry = _registry(tmp_path, alpha=2.5)
    forecast = _forecast(registry)
    latest = xs_scores(_panel(), lookback=PARAMS["lookback"])[-1]
    center = math.fsum(latest.values()) / len(latest)
    assert forecast.scores_by_instrument() == latest
    for name, value in forecast.alpha_by_instrument().items():
        assert value == pytest.approx(2.5 * (latest[name] - center))
    assert forecast.receipt["strategy_id"] == "cross_sectional_momentum.v1"
    assert forecast.receipt["dataset_lineage_sha256"] == content_hash(
        _dataset_lineage()
    )
    assert forecast.receipt["feature_lineage_sha256"] == _lineage().digest()
    assert registry.verify_integrity()["holdout_evaluations"] == 0


def test_alpha_change_alters_holdings_with_identical_scores_and_covariance(
    tmp_path,
):
    low_registry = _registry(tmp_path, "SIG-LOW", alpha=0.000001)
    high_registry = _registry(tmp_path, "SIG-HIGH", alpha=100.0)
    low_forecast = _forecast(low_registry, "SIG-LOW")
    high_forecast = _forecast(high_registry, "SIG-HIGH")
    assert low_forecast.scores == high_forecast.scores
    assert low_forecast.covariance == high_forecast.covariance
    low = _optimize(low_registry, low_forecast)
    high = _optimize(high_registry, high_forecast)
    low_quantities = {
        item.instrument_id: item.quantity for item in low.positions
    }
    high_quantities = {
        item.instrument_id: item.quantity for item in high.positions
    }
    assert low_quantities != high_quantities
    assert high_quantities["asset-a"] > low_quantities["asset-a"]


def test_name_concentration_limit_binds_and_is_explained(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    limits = {name: Decimal("1") for name in _panel()}
    limits["asset-a"] = Decimal("0.4")
    plan = _optimize(
        registry, forecast, constraints=_constraints(name_limits=limits)
    )
    target = {item.instrument_id: item for item in plan.positions}["asset-a"]
    assert target.weight <= Decimal("0.4")
    assert target.continuous_weight == pytest.approx(
        Decimal("0.4"), abs=Decimal("1e-8")
    )
    assert "name_limit" in target.binding_constraints


def test_liquidity_cap_binds_without_over_allocating_illiquid_name(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    liquidity = _liquidity({"asset-a": Decimal("2500")})
    plan = _optimize(registry, forecast, liquidity=liquidity)
    target = {item.instrument_id: item for item in plan.positions}["asset-a"]
    assert target.liquidity_limit == Decimal("0.25")
    assert target.weight <= Decimal("0.25")
    assert target.continuous_weight == pytest.approx(
        Decimal("0.25"), abs=Decimal("1e-8")
    )
    assert "liquidity_limit" in target.binding_constraints


def test_exact_liquidity_boundary_is_independent_of_ambient_decimal_context(
    tmp_path,
):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    limit = Decimal("299." + "9" * 30)
    liquidity = _liquidity({"asset-a": limit})

    def build(precision: int, rounding: str):
        with localcontext() as context:
            context.prec = precision
            context.rounding = rounding
            return _optimize(
                registry,
                forecast,
                capital=Decimal("1000"),
                liquidity=liquidity,
            )

    ceiling = build(8, ROUND_CEILING)
    floor = build(60, ROUND_FLOOR)
    for plan in (ceiling, floor):
        target = {item.instrument_id: item for item in plan.positions}[
            "asset-a"
        ]
        assert target.quantity == 2
        assert target.target_value == Decimal("200")
        assert target.target_value <= limit
    assert ceiling.digest() == floor.digest()


def test_sector_limit_binds_and_exposure_is_reported(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    sectors = {"asset-a": "shared", "asset-b": "shared", "asset-c": "other"}
    constraints = _constraints(
        sector_limits={"shared": Decimal("0.4"), "other": Decimal("1")}
    )
    plan = _optimize(
        registry, forecast, sectors=sectors, constraints=constraints
    )
    exposures = dict(plan.target_sector_exposures)
    continuous = dict(plan.continuous_sector_exposures)
    assert exposures["shared"] <= Decimal("0.4")
    assert continuous["shared"] == pytest.approx(
        Decimal("0.4"), abs=Decimal("1e-8")
    )
    assert "sector_limit:shared" in plan.portfolio_binding_constraints
    target = {item.instrument_id: item for item in plan.positions}["asset-a"]
    assert "sector_limit:shared" in target.binding_constraints


def test_turnover_budget_binds_against_previous_holdings(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    previous = {"asset-a": 0, "asset-b": 0, "asset-c": 100}
    plan = _optimize(
        registry,
        forecast,
        previous=previous,
        constraints=_constraints(turnover=Decimal("0.2")),
    )
    assert plan.turnover <= Decimal("0.2")
    assert plan.continuous_turnover == pytest.approx(
        Decimal("0.2"), abs=Decimal("1e-8")
    )
    assert Decimal("0") < plan.turnover <= Decimal("0.2")
    assert "turnover_budget" in plan.portfolio_binding_constraints


def test_volatility_limit_binds_without_relaxation(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    unrestricted = _optimize(registry, forecast)
    minimum = minimum_variance(forecast.expected_alpha, forecast.covariance)
    cap = (unrestricted.volatility + minimum.volatility) / 2.0
    assert minimum.volatility < cap < unrestricted.volatility
    constrained = _optimize(
        registry,
        forecast,
        constraints=_constraints(volatility=cap, risk_aversion=1.0),
    )
    assert constrained.volatility <= cap
    assert constrained.continuous_volatility == pytest.approx(cap, abs=1e-8)
    assert "volatility_limit" in constrained.portfolio_binding_constraints


def test_infeasible_liquidity_and_name_constraints_fail_closed(tmp_path):
    registry = _registry(tmp_path)
    forecast = _forecast(registry)
    tiny_liquidity = _liquidity({name: Decimal("100") for name in _panel()})
    with pytest.raises(ValueError, match="fully-invested"):
        _optimize(registry, forecast, liquidity=tiny_liquidity)
    limits = {name: Decimal("0.1") for name in _panel()}
    with pytest.raises(ValueError, match="fully-invested"):
        _optimize(
            registry, forecast, constraints=_constraints(name_limits=limits)
        )


def test_replay_is_deterministic_and_decimal_cash_reconciles_exactly(tmp_path):
    registry = _registry(tmp_path, alpha=2.0)
    prices = {
        "asset-a": Decimal("100.10"),
        "asset-b": Decimal("99.95"),
        "asset-c": Decimal("100.20"),
    }
    capital = Decimal("10000.55")
    first = build_signal_portfolio(
        registry,
        "SIG-0001",
        _panel(),
        panel_timestamps_ns=_timestamps(),
        decision_utc_ns=_decision(),
        dataset_feature_receipt=_receipt(),
        previous_holdings={name: 0 for name in _panel()},
        capital=capital,
        reference_prices=prices,
        liquidity_estimates=_liquidity(),
        sectors=_sectors(),
        constraints=_constraints(),
    )
    second = _optimize(
        registry,
        _forecast(registry),
        capital=capital,
        prices=prices,
    )
    assert first.as_dict() == second.as_dict()
    assert first.digest() == second.digest()
    assert first.residual_cash >= 0
    assert (
        sum((item.target_value for item in first.positions), Decimal("0"))
        + (first.residual_cash)
        == capital
    )
    for position in first.positions:
        assert isinstance(position.weight, Decimal)
        assert (
            position.target_value
            == prices[position.instrument_id] * position.quantity
        )
        assert position.rounding_value_delta >= 0
        assert position.explanation()["alpha_source"] == (
            "registered_cross_sectional_demeaned_v1"
        )
    assert sum(first.paper_targets().values(), Decimal("0")) <= Decimal("1")
    json.dumps(first.as_dict(), sort_keys=True, allow_nan=False)
    assert registry.verify_integrity()["holdout_evaluations"] == 0


def test_stale_mismatched_and_tampered_lineage_inputs_reject(tmp_path):
    registry = _registry(tmp_path)
    with pytest.raises(ValueError, match="stale forecast"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            _panel(),
            panel_timestamps_ns=_timestamps(),
            decision_utc_ns=_decision() + 1_000,
            dataset_feature_receipt=_receipt(),
        )
    with pytest.raises(ValueError, match="align"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            _panel(),
            panel_timestamps_ns=_timestamps()[:-1],
            decision_utc_ns=_decision(),
            dataset_feature_receipt=_receipt(),
        )
    mismatched = _receipt()
    mismatched["dataset_version"] = DATASET_ID + ":" + "c" * 16
    with pytest.raises(ValueError, match="dataset_version"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            _panel(),
            panel_timestamps_ns=_timestamps(),
            decision_utc_ns=_decision(),
            dataset_feature_receipt=mismatched,
        )
    unknown = _receipt()
    unknown["unregistered_field"] = True
    with pytest.raises(ValueError, match="unknown fields"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            _panel(),
            panel_timestamps_ns=_timestamps(),
            decision_utc_ns=_decision(),
            dataset_feature_receipt=unknown,
        )
    tampered = copy.deepcopy(_receipt())
    tampered["feature_lineage"]["declared_config"]["window"] = 99
    with pytest.raises(ValueError, match="feature lineage"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            _panel(),
            panel_timestamps_ns=_timestamps(),
            decision_utc_ns=_decision(),
            dataset_feature_receipt=tampered,
        )


def test_nonfinite_forecast_and_wrong_strategy_hash_reject(tmp_path):
    registry = _registry(tmp_path)
    panel = _panel()
    panel["asset-a"][-1] = float("nan")
    with pytest.raises(ValueError, match="finite"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            panel,
            panel_timestamps_ns=_timestamps(),
            decision_utc_ns=_decision(),
            dataset_feature_receipt=_receipt(),
        )
    broken = ExperimentRegistry(tmp_path / "wrong-strategy.sqlite3")
    record = _record("SIG-WRONG", 1.0)
    record["strategy_code_hash"] = "7" * 64
    broken.register(record)
    with pytest.raises(ValueError, match="strategy_code_hash"):
        _forecast(broken, "SIG-WRONG")
    invalid_calibration = _registry(tmp_path, "SIG-ZERO", alpha=0.0)
    with pytest.raises(ValueError, match="alpha_per_score"):
        _forecast(invalid_calibration, "SIG-ZERO")


def test_optimizer_rejects_tampered_alpha_and_mismatched_inputs(tmp_path):
    registry = _registry(tmp_path)
    forecast = _forecast(registry)
    changed = list(forecast.expected_alpha)
    changed[0] += 1.0
    tampered = replace(forecast, expected_alpha=tuple(changed))
    with pytest.raises(ValueError, match="alpha does not match"):
        _optimize(registry, tampered)
    with pytest.raises(ValueError, match="previous_holdings"):
        _optimize(registry, forecast, previous={"asset-a": 0})
    with pytest.raises(ValueError, match="sectors"):
        _optimize(registry, forecast, sectors={"asset-a": "only"})
    with pytest.raises(ValueError, match="sector_weight_limits"):
        _optimize(
            registry, forecast, constraints=_constraints(sector_limits={})
        )


def test_stale_liquidity_and_future_timestamps_reject(tmp_path):
    registry = _registry(tmp_path)
    forecast = _forecast(registry)
    stale = _liquidity()
    stale["asset-a"] = LiquidityEstimate(
        average_daily_value=Decimal("1000000"),
        participation_limit=Decimal("1"),
        as_of_utc_ns=_decision() - 1_001,
    )
    with pytest.raises(ValueError, match="stale liquidity"):
        _optimize(registry, forecast, liquidity=stale)
    with pytest.raises(ValueError, match="after the decision"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            _panel(),
            panel_timestamps_ns=_timestamps(),
            decision_utc_ns=_timestamps()[-1] - 1,
            dataset_feature_receipt=_receipt(),
        )


def test_rounded_turnover_repair_is_deterministic_and_explained(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    previous = {"asset-a": 0, "asset-b": 0, "asset-c": 100}
    plan = _optimize(
        registry,
        forecast,
        previous=previous,
        capital=Decimal("10000"),
        constraints=_constraints(turnover=Decimal("0.005")),
    )
    target = {item.instrument_id: item for item in plan.positions}["asset-c"]
    assert plan.turnover <= Decimal("0.005")
    assert target.quantity == 100
    assert target.rounding_adjustment == 1
    assert target.explanation()["rounding_policy"] == (
        "floor_then_one_quantity_turnover_repair"
    )


def test_infeasible_turnover_and_rounding_are_not_silently_relaxed(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    previous = {"asset-a": 0, "asset-b": 0, "asset-c": 100}
    limits = {name: Decimal("1") for name in _panel()}
    limits["asset-c"] = Decimal("0.995")
    with pytest.raises(
        (ValueError, ArithmeticError), match="infeasible|turnover budget"
    ):
        _optimize(
            registry,
            forecast,
            previous=previous,
            capital=Decimal("10000"),
            constraints=_constraints(
                name_limits=limits, turnover=Decimal("0.005")
            ),
        )


def test_decimal_targets_execute_through_unchanged_paper_runner(tmp_path):
    registry = _registry(tmp_path, alpha=2.0)
    plan = _optimize(registry, _forecast(registry))
    first_day = date(2026, 1, 5)
    second_day = date(2026, 1, 6)
    rows = [
        DailyBar(
            instrument_id=name,
            trade_date=day,
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=1_000_000,
        )
        for day in (first_day, second_day)
        for name in _panel()
    ]
    result = run_daily_paper(
        rows,
        {first_day: plan.paper_targets()},
        config=PaperConfig(
            starting_cash=plan.capital,
            fee_bps=Decimal("0"),
            spread_bps=Decimal("0"),
            impact_bps=Decimal("0"),
            cash_buffer_bps=Decimal("0"),
        ),
        run_id="registered-signal-paper-targets",
    )
    expected_positions = tuple(
        sorted(
            (item.instrument_id, item.quantity)
            for item in plan.positions
            if item.quantity > 0
        )
    )
    assert result.positions == expected_positions
    assert result.ending_cash == plan.residual_cash


def test_fractional_prices_preserve_decimal_quantities_in_paper(tmp_path):
    registry = _registry(tmp_path, alpha=2.0)
    prices = {
        "asset-a": Decimal("100.10"),
        "asset-b": Decimal("99.95"),
        "asset-c": Decimal("100.20"),
    }
    plan = _optimize(
        registry,
        _forecast(registry),
        capital=Decimal("10000.55"),
        prices=prices,
    )
    first_day = date(2026, 1, 5)
    second_day = date(2026, 1, 6)
    rows = [
        DailyBar(
            instrument_id=name,
            trade_date=day,
            open=prices[name],
            high=prices[name] + Decimal("1"),
            low=prices[name] - Decimal("1"),
            close=prices[name],
            volume=1_000_000,
        )
        for day in (first_day, second_day)
        for name in _panel()
    ]
    result = run_daily_paper(
        rows,
        {first_day: plan.paper_targets()},
        config=PaperConfig(
            starting_cash=plan.capital,
            fee_bps=Decimal("0"),
            spread_bps=Decimal("0"),
            impact_bps=Decimal("0"),
            cash_buffer_bps=Decimal("0"),
        ),
    )
    assert result.positions == tuple(
        sorted(
            (item.instrument_id, item.quantity)
            for item in plan.positions
            if item.quantity > 0
        )
    )
    assert result.ending_cash == plan.residual_cash


def test_integration_receipt_and_position_decisions_are_complete(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    limits = {name: Decimal("1") for name in _panel()}
    limits["asset-a"] = Decimal("0")
    plan = _optimize(
        registry,
        forecast,
        constraints=_constraints(name_limits=limits),
    )
    receipt = plan.integration_receipt
    assert receipt["strategy_id"] == "cross_sectional_momentum.v1"
    assert (
        receipt["strategy_spec"]
        == get_strategy_spec("cross_sectional_momentum.v1").as_dict()
    )
    assert receipt["dataset_lineage"] == _dataset_lineage()
    assert receipt["feature_lineage"] == _lineage().as_dict()
    assert receipt["forecast_receipt"] == forecast.receipt
    assert receipt["reference_prices"] == {name: "100" for name in _panel()}
    assert receipt["constraints"]["name_weight_limits"]["asset-a"] == "0"
    assert content_hash(receipt) == content_hash(
        plan.as_dict()["integration_receipt"]
    )
    target = {item.instrument_id: item for item in plan.positions}["asset-a"]
    explanation = target.explanation()
    assert explanation["target_selection"] == "rejected"
    assert explanation["decision_reason"] == (
        "positive_alpha_received_zero_weight_under_constraints"
    )
    assert "name_limit" in explanation["binding_constraints"]
    assert explanation["effective_weight_limit"] == "0"
    for position in plan.positions:
        assert position.explanation()["target_selection"] in {
            "selected",
            "rejected",
        }
        assert position.explanation()["decision_reason"]


def test_stale_feature_lineage_and_mismatched_registry_reject(tmp_path):
    registry = _registry(tmp_path)
    stale_lineage = FeatureLineage(
        feature_version="technical.v1",
        definition_sha256="8" * 64,
        as_of_utc_ns=BASE_NS,
        knowledge_utc_ns=BASE_NS - 1,
        declared_config={"window": PARAMS["lookback"]},
    )
    stale_receipt = _receipt()
    stale_receipt["feature_lineage"] = stale_lineage.as_dict()
    stale_receipt["feature_lineage_sha256"] = stale_lineage.digest()
    with pytest.raises(ValueError, match="latest panel"):
        build_registered_xs_forecast(
            registry,
            "SIG-0001",
            _panel(),
            panel_timestamps_ns=_timestamps(),
            decision_utc_ns=_decision(),
            dataset_feature_receipt=stale_receipt,
        )
    other = ExperimentRegistry(tmp_path / "mismatched.sqlite3")
    other.register(_record("SIG-0001", 2.0))
    with pytest.raises(ValueError, match="stale or mismatched"):
        _optimize(other, _forecast(registry))


def test_zero_turnover_preserves_previous_holdings_or_fails_closed(tmp_path):
    registry = _registry(tmp_path, alpha=100.0)
    forecast = _forecast(registry)
    previous = {"asset-a": 0, "asset-b": 0, "asset-c": 100}
    plan = _optimize(
        registry,
        forecast,
        previous=previous,
        constraints=_constraints(turnover=Decimal("0")),
    )
    assert {item.instrument_id: item.quantity for item in plan.positions} == (
        previous
    )
    assert plan.turnover == Decimal("0")
    assert "turnover_budget" in plan.portfolio_binding_constraints
    with pytest.raises(ValueError, match="fully-invested"):
        _optimize(
            registry,
            forecast,
            constraints=_constraints(turnover=Decimal("0")),
        )


def test_nonfinite_forecast_values_and_infeasible_sectors_reject(tmp_path):
    registry = _registry(tmp_path)
    forecast = _forecast(registry)
    with pytest.raises(ValueError, match="finite"):
        replace(forecast, expected_alpha=(float("nan"), 0.0, 0.0))
    sector_limits = {sector: Decimal("0.1") for sector in _sectors().values()}
    with pytest.raises(ValueError, match="infeasible"):
        _optimize(
            registry,
            forecast,
            constraints=_constraints(sector_limits=sector_limits),
        )


def test_mutable_receipt_tampering_is_detected_before_optimization(tmp_path):
    registry = _registry(tmp_path)
    forecast = _forecast(registry)
    forecast.receipt["panel_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="receipt digest mismatch"):
        _optimize(registry, forecast)


def test_reconstructed_forecast_cannot_reroot_panel_or_covariance(tmp_path):
    registry = _registry(tmp_path)
    forecast = _forecast(registry)
    trusted = forecast.receipt_digest()
    receipt = {**forecast.receipt, "panel_sha256": "0" * 64}
    with pytest.raises(ValueError, match="trusted forecast receipt digest"):
        _optimize(
            registry,
            replace(forecast, receipt=receipt),
            trusted_forecast_sha256=trusted,
        )

    covariance = [list(row) for row in forecast.covariance]
    covariance[0][0] += 0.01
    receipt = {
        **forecast.receipt,
        "covariance_sha256": content_hash(covariance),
    }
    tampered = replace(
        forecast,
        covariance=tuple(tuple(row) for row in covariance),
        receipt=receipt,
    )
    with pytest.raises(ValueError, match="trusted forecast receipt digest"):
        _optimize(registry, tampered, trusted_forecast_sha256=trusted)

    timestamps = list(forecast.panel_timestamps_ns)
    timestamps[0] -= 1
    receipt = {
        **forecast.receipt,
        "panel_timestamps_sha256": content_hash(timestamps),
    }
    tampered = replace(
        forecast,
        panel_timestamps_ns=tuple(timestamps),
        receipt=receipt,
    )
    with pytest.raises(ValueError, match="trusted forecast receipt digest"):
        _optimize(registry, tampered, trusted_forecast_sha256=trusted)

    changed_panel = _panel()
    changed_panel["asset-a"] = [
        value + 1.0 for value in changed_panel["asset-a"]
    ]
    regenerated = build_registered_xs_forecast(
        registry,
        "SIG-0001",
        changed_panel,
        panel_timestamps_ns=_timestamps(),
        decision_utc_ns=_decision(),
        dataset_feature_receipt=_receipt(),
    )
    with pytest.raises(ValueError, match="trusted forecast receipt digest"):
        _optimize(registry, regenerated, trusted_forecast_sha256=trusted)
