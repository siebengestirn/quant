"""Verified dataset, forecast and evidence-bound portfolio integration tests."""

from __future__ import annotations

import copy
import json
import math
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
from types import SimpleNamespace

import pytest
from strict_panel_fixture import (
    build_strict_panel_bundle,
)

from nirnay.research.experiments import (
    ExperimentRegistry,
    build_search_space,
    content_hash,
    holdout_key,
)
from nirnay.research.experiments.reproducibility import bind_published_dataset
from nirnay.research.features.admitted import (
    AdmittedDatasetSnapshot,
    VerifiedFeaturePanel,
)
from nirnay.research.paper import DailyBar, PaperConfig, run_daily_paper
from nirnay.research.portfolio import (
    LiquidityEstimate,
    PortfolioConstraints,
    PortfolioInputSnapshot,
    WalkForwardAlphaCalibration,
    build_calibrated_xs_forecast,
    build_registered_xs_forecast,
    build_signal_portfolio,
    calibration_source_lineage,
    calibration_training_series,
    optimize_registered_forecast,
)
from nirnay.research.strategies.cross_sectional import xs_scores
from nirnay.research.strategies.registry import (
    get_strategy_spec,
    strategy_digest_for,
)
from nirnay.research.walk_forward import (
    WalkForwardSplit,
    calibrate_walk_forward,
)

STEP_NS = 60_000_000_000
VALIDATION = {"start_index": 61, "end_index": 90}
HOLDOUT = {"start_index": 91, "end_index": 120}
PARAMS = {"lookback": 2, "budget": 1.0, "mode": "long_top"}
ASSET_A = "NSE-CASH-14cfc95d85251914eae612536c350312"
ASSET_B = "NSE-CASH-1d239af86d49fd0a4da72b0163d7df7e"
ASSET_C = "NSE-CASH-3a8d5e56d3c0ee041cbe42a3963ca8c4"


def _context(
    tmp_path,
    experiment_id: str = "SIG-0001",
    alpha: float = 1.0,
) -> SimpleNamespace:
    bundle = build_strict_panel_bundle(tmp_path / f"dataset-{experiment_id}")
    snapshot = AdmittedDatasetSnapshot.admit(
        bundle.dataset_dir,
        bundle.admission_path,
        provider_evidence_ledger=bundle.evidence_ledger,
        registry_revision=bundle.revision,
        trusted_public_keys=bundle.trusted,
        raw_capture_root=bundle.captures,
    )
    panel = VerifiedFeaturePanel.from_snapshot(snapshot)
    registry = ExperimentRegistry(tmp_path / f"{experiment_id}.sqlite3")
    registry.register(_record(bundle, experiment_id, alpha))
    return SimpleNamespace(
        bundle=bundle,
        snapshot=snapshot,
        panel=panel,
        registry=registry,
        experiment_id=experiment_id,
    )


def _record(bundle, experiment_id: str, alpha_per_score: float) -> dict:
    spec = get_strategy_spec("cross_sectional_momentum.v1")
    binding = bind_published_dataset(bundle.dataset_dir)
    feature_digest = bundle.lineage.definition_sha256
    return {
        "experiment_id": experiment_id,
        "hypothesis": "Registered score calibration supplies research forecasts.",
        "economic_rationale": "Cross-sectional persistence is hypothesized.",
        "dataset_ref": binding["dataset_version"],
        "dataset_manifest_sha256": binding["dataset_manifest_sha256"],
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
        "falsification_rule": "The research process may reject the hypothesis.",
        "dataset_id": binding["dataset_id"],
        "dataset_origin": "MARKET",
        "dataset_version": binding["dataset_version"],
        "dataset_lineage": binding["dataset_lineage"],
        "universe_id": "strict-universe",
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
            binding["dataset_version"],
            "strict-universe",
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
        "calendar_id": "strict:nse-calendar-2026-v1",
        "calendar_source": "checked_in_fixture",
        "calendar_timezone": "Asia/Kolkata",
        "calendar_sha256": "a" * 64,
        "session_definition": "Strict test observation intervals.",
        "annualization_basis": "synthetic_declared",
        "periods_per_year": 525_600.0,
        "point_in_time_basis": "chronological_only",
    }


def _forecast(context: SimpleNamespace):
    return build_registered_xs_forecast(
        context.registry,
        context.experiment_id,
        context.panel,
        decision_utc_ns=context.bundle.created_at,
    )


def _calibration(context: SimpleNamespace) -> WalkForwardAlphaCalibration:
    scores, returns = calibration_training_series(context.panel, lookback=2)
    splits = [
        WalkForwardSplit(0, 0, 4, 5, 7),
        WalkForwardSplit(1, 0, 6, 7, 9),
    ]
    report = calibrate_walk_forward(
        scores,
        returns,
        splits=splits,
        source_lineage=calibration_source_lineage(context.panel, lookback=2),
    )
    return WalkForwardAlphaCalibration.create(
        panel=context.panel,
        lookback=2,
        report=report,
        expected_report_sha256=report["report_sha256"],
        window_index=1,
    )


def _sectors() -> dict[str, str]:
    return {ASSET_A: "alpha", ASSET_B: "beta", ASSET_C: "gamma"}


def _constraints(
    context: SimpleNamespace,
    *,
    name_limits: dict[str, Decimal] | None = None,
    sector_limits: dict[str, Decimal] | None = None,
    turnover: Decimal = Decimal("2"),
    volatility: float = 100.0,
    risk_aversion: float = 1.0,
) -> PortfolioConstraints:
    return PortfolioConstraints(
        name_weight_limits=(
            name_limits
            if name_limits is not None
            else {name: Decimal("1") for name in context.panel.instruments}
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
    context: SimpleNamespace,
    values: dict[str, Decimal] | None = None,
    *,
    as_of_utc_ns: int | None = None,
) -> dict[str, LiquidityEstimate]:
    decision = context.bundle.created_at
    return {
        name: LiquidityEstimate(
            average_daily_value=(values or {}).get(name, Decimal("1000000")),
            participation_limit=Decimal("1"),
            as_of_utc_ns=decision if as_of_utc_ns is None else as_of_utc_ns,
            source_id="strict-liquidity-boundary",
            evidence_sha256=content_hash({"liquidity_instrument": name}),
            dataset_version=context.snapshot.dataset_version,
        )
        for name in context.panel.instruments
    }


def _inputs(
    context: SimpleNamespace,
    forecast,
    *,
    previous: dict[str, int] | None = None,
    capital: Decimal = Decimal("10000"),
    reference: dict[str, Decimal] | None = None,
    reference_times: dict[str, int] | None = None,
    liquidity: dict[str, LiquidityEstimate] | None = None,
    sectors: dict[str, str] | None = None,
    constraints: PortfolioConstraints | None = None,
) -> PortfolioInputSnapshot:
    holdings = (
        {name: 0 for name in context.panel.instruments}
        if previous is None
        else previous
    )
    return PortfolioInputSnapshot.create(
        panel=context.panel,
        forecast_receipt=forecast.receipt,
        decision_utc_ns=context.bundle.created_at,
        account_id="strict-paper-account",
        capital=capital,
        capital_snapshot_sha256=content_hash(
            {"account": "strict-paper-account", "capital": str(capital)}
        ),
        holdings_snapshot_sha256=content_hash(holdings),
        previous_holdings=holdings,
        liquidity_estimates=liquidity or _liquidity(context),
        sectors=sectors or _sectors(),
        sector_classification_revision="strict-sector-v1",
        sector_classification_effective_utc_ns=context.bundle.timestamps[0],
        constraints=constraints or _constraints(context),
        portfolio_policy_version="strict-portfolio-policy-v1",
        risk_policy_version="strict-risk-policy-v1",
        risk_policy_sha256=content_hash({"risk_policy": "strict-v1"}),
        reference_prices=reference,
        reference_price_timestamps_ns=reference_times,
    )


def _optimize(
    context: SimpleNamespace,
    forecast,
    *,
    trusted_forecast_sha256: str | None = None,
    **input_overrides,
):
    inputs = _inputs(context, forecast, **input_overrides)
    return optimize_registered_forecast(
        forecast,
        registry=context.registry,
        expected_forecast_receipt_sha256=(
            trusted_forecast_sha256 or forecast.receipt_digest()
        ),
        inputs=inputs,
    )


def test_forecast_alpha_and_covariance_rebind_verified_dataset(tmp_path):
    context = _context(tmp_path, alpha=2.5)
    forecast = _forecast(context)
    latest = xs_scores(context.panel.as_mapping(), lookback=2)[-1]
    center = math.fsum(latest.values()) / len(latest)
    assert forecast.scores_by_instrument() == latest
    for name, value in forecast.alpha_by_instrument().items():
        assert value == pytest.approx(2.5 * (latest[name] - center))
    assert forecast.receipt["verified_panel_sha256"] == context.panel.digest()
    assert forecast.receipt["dataset_snapshot_sha256"] == (
        context.snapshot.digest()
    )
    assert context.snapshot.canonical_instrument_ids == context.panel.instruments
    assert context.snapshot.observation_bounds_utc_ns == (
        context.bundle.timestamps[0],
        context.bundle.timestamps[-1],
    )
    assert context.snapshot.knowledge_time_utc_ns == context.bundle.created_at
    assert context.snapshot.universe_id == "strict-universe"
    assert context.snapshot.release_id
    assert len(context.snapshot.universe_membership_ids) == 3
    assert context.snapshot.feature_artifact["feature_lineage_sha256"] == (
        context.bundle.lineage.digest()
    )
    assert "calendar_source_sha256" in context.snapshot.calendar_revision
    assert "corporate_action_source_hashes" in (
        context.snapshot.corporate_action_revision
    )
    assert forecast.receipt["dataset_lineage"] == (
        bind_published_dataset(context.bundle.dataset_dir)["dataset_lineage"]
    )
    assert context.registry.verify_integrity()["holdout_evaluations"] == 0


def test_alpha_change_alters_holdings_with_identical_market_evidence(tmp_path):
    low = _context(tmp_path, "SIG-LOW", alpha=0.000001)
    high = _context(tmp_path, "SIG-HIGH", alpha=100.0)
    low_forecast = _forecast(low)
    high_forecast = _forecast(high)
    assert low_forecast.scores == high_forecast.scores
    assert low_forecast.covariance == high_forecast.covariance
    low_plan = _optimize(low, low_forecast)
    high_plan = _optimize(high, high_forecast)
    low_quantities = {p.instrument_id: p.quantity for p in low_plan.positions}
    high_quantities = {p.instrument_id: p.quantity for p in high_plan.positions}
    assert low_quantities != high_quantities
    assert high_quantities[ASSET_A] > low_quantities[ASSET_A]


def test_name_liquidity_sector_and_volatility_limits_bind(tmp_path):
    context = _context(tmp_path, alpha=100.0)
    forecast = _forecast(context)
    names = {name: Decimal("1") for name in context.panel.instruments}
    names[ASSET_A] = Decimal("0.4")
    name_plan = _optimize(
        context, forecast, constraints=_constraints(context, name_limits=names)
    )
    target = {p.instrument_id: p for p in name_plan.positions}[ASSET_A]
    assert target.weight <= Decimal("0.4")
    assert "name_limit" in target.binding_constraints
    liquidity = _liquidity(context, {ASSET_A: Decimal("4000")})
    liquidity_plan = _optimize(context, forecast, liquidity=liquidity)
    liquid_target = {
        p.instrument_id: p for p in liquidity_plan.positions
    }[ASSET_A]
    assert liquid_target.liquidity_limit == Decimal("0.4")
    assert liquid_target.weight <= Decimal("0.4")
    sector_plan = _optimize(
        context,
        forecast,
        constraints=_constraints(
            context, sector_limits={"alpha": Decimal("0.4"), "beta": Decimal("1"), "gamma": Decimal("1")}
        ),
    )
    assert dict(sector_plan.target_sector_exposures)["alpha"] <= Decimal("0.4")
    volatility_plan = _optimize(
        context,
        forecast,
        constraints=_constraints(context, volatility=0.0001),
    )
    assert volatility_plan.volatility <= 0.0001


def test_exact_liquidity_boundary_ignores_ambient_decimal_context(tmp_path):
    context = _context(tmp_path, alpha=100.0)
    forecast = _forecast(context)
    reference = _inputs(context, forecast).reference_prices_map()
    value = reference[ASSET_A] * 10
    liquidity = _liquidity(context, {ASSET_A: value})
    with localcontext() as ambient:
        ambient.prec = 6
        plan = _optimize(context, forecast, liquidity=liquidity)
    target = {p.instrument_id: p for p in plan.positions}[ASSET_A]
    assert target.quantity == 10
    assert target.target_value == value
    assert plan.residual_cash >= 0


def test_turnover_budget_and_zero_turnover_are_exact(tmp_path):
    context = _context(tmp_path, alpha=100.0)
    forecast = _forecast(context)
    previous = {ASSET_A: 0, ASSET_B: 0, ASSET_C: 100}
    plan = _optimize(
        context,
        forecast,
        previous=previous,
        constraints=_constraints(context, turnover=Decimal("0.005")),
    )
    target = {p.instrument_id: p for p in plan.positions}[ASSET_C]
    assert plan.turnover <= Decimal("0.005")
    assert target.quantity == 100
    assert target.rounding_adjustment == 1
    preserved = _optimize(
        context,
        forecast,
        previous=previous,
        constraints=_constraints(context, turnover=Decimal("0")),
    )
    assert {p.instrument_id: p.quantity for p in preserved.positions} == previous
    assert preserved.turnover == 0


def test_infeasible_constraints_fail_closed(tmp_path):
    context = _context(tmp_path, alpha=100.0)
    forecast = _forecast(context)
    names = {name: Decimal("0.1") for name in context.panel.instruments}
    with pytest.raises(ValueError, match="fully-invested"):
        _optimize(
            context, forecast, constraints=_constraints(context, name_limits=names)
        )
    sectors = {sector: Decimal("0.1") for sector in _sectors().values()}
    with pytest.raises(ValueError, match="infeasible"):
        _optimize(
            context,
            forecast,
            constraints=_constraints(context, sector_limits=sectors),
        )


def test_replay_is_deterministic_and_cash_reconciles(tmp_path):
    context = _context(tmp_path, alpha=2.0)
    forecast = _forecast(context)
    inputs = _inputs(context, forecast, capital=Decimal("10000.55"))
    first = optimize_registered_forecast(
        forecast,
        registry=context.registry,
        expected_forecast_receipt_sha256=forecast.receipt_digest(),
        inputs=inputs,
    )
    second = _optimize(context, forecast, capital=Decimal("10000.55"))
    assert first.as_dict() == second.as_dict()
    assert first.digest() == second.digest()
    assert sum((p.target_value for p in first.positions), Decimal("0")) + (
        first.residual_cash
    ) == first.capital
    assert first.integration_receipt["portfolio_input_sha256"] == inputs.digest()
    assert first.integration_receipt["portfolio_input_snapshot"] == inputs.as_dict()
    json.dumps(first.as_dict(), sort_keys=True, allow_nan=False)


def test_complete_convenience_path_replays_same_plan(tmp_path):
    context = _context(tmp_path, alpha=2.0)
    forecast = _forecast(context)
    inputs = _inputs(context, forecast)
    plan = build_signal_portfolio(
        context.registry,
        context.experiment_id,
        context.panel,
        decision_utc_ns=context.bundle.created_at,
        inputs=inputs,
    )
    assert plan.digest() == _optimize(context, forecast).digest()


def test_stale_and_future_forecast_decisions_reject(tmp_path):
    context = _context(tmp_path)
    with pytest.raises(ValueError, match="stale forecast"):
        build_registered_xs_forecast(
            context.registry,
            context.experiment_id,
            context.panel,
            decision_utc_ns=context.bundle.created_at + 1,
        )
    with pytest.raises(ValueError, match="after the decision"):
        build_registered_xs_forecast(
            context.registry,
            context.experiment_id,
            context.panel,
            decision_utc_ns=context.bundle.timestamps[-1] - 1,
        )


def test_arbitrary_panel_and_detached_receipt_api_is_closed(tmp_path):
    context = _context(tmp_path)
    with pytest.raises(ValueError, match="VerifiedFeaturePanel"):
        build_registered_xs_forecast(
            context.registry,
            context.experiment_id,
            context.panel.as_mapping(),
            decision_utc_ns=context.bundle.created_at,
        )
    with pytest.raises(TypeError):
        build_registered_xs_forecast(
            context.registry,
            context.experiment_id,
            context.panel,
            panel_timestamps_ns=context.bundle.timestamps,
            decision_utc_ns=context.bundle.created_at,
            dataset_feature_receipt=context.panel.binding_fields(),
        )


def test_panel_value_substitution_is_rejected(tmp_path):
    context = _context(tmp_path)
    substituted = list(context.panel.values)
    first = list(substituted[0])
    first[-1] += 1.0
    substituted[0] = tuple(first)
    with pytest.raises(ValueError, match="digest mismatch"):
        replace(context.panel, values=tuple(substituted))


def test_panel_instrument_substitution_is_rejected(tmp_path):
    context = _context(tmp_path)
    instruments = ("asset-substitute", ASSET_B, ASSET_C)
    with pytest.raises(ValueError):
        replace(context.panel, instruments=instruments)


def test_panel_observation_reordering_is_rejected(tmp_path):
    context = _context(tmp_path)
    reordered = (
        context.panel.values[1],
        context.panel.values[0],
        context.panel.values[2],
    )
    with pytest.raises(ValueError, match="digest mismatch"):
        replace(context.panel, values=reordered)


def test_panel_timestamp_change_is_rejected(tmp_path):
    context = _context(tmp_path)
    timestamps = list(context.panel.timestamps_ns)
    timestamps[-1] += 1
    with pytest.raises(ValueError, match="digest mismatch"):
        replace(context.panel, timestamps_ns=tuple(timestamps))


def test_future_corporate_action_tampering_invalidates_panel(tmp_path):
    context = _context(tmp_path)
    path = context.bundle.dataset_dir / "events.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["action_lineage"] = ["FUTURE_ACTION"]
    rows[0]["split_price_factor_num"] = 1
    rows[0]["split_price_factor_den"] = 2
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))
    with pytest.raises(ValueError, match="checksum|digest|changed"):
        context.panel.verify()


def test_snapshot_re_admission_rejects_capture_evidence_tampering(tmp_path):
    context = _context(tmp_path)
    capture = next(iter(context.bundle.captures.glob("*.bin")))
    capture.write_bytes(capture.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="re-admission|capture|digest|evidence"):
        context.snapshot.verify()


def test_unregistered_feature_artifact_is_rejected(tmp_path):
    bundle = build_strict_panel_bundle(
        tmp_path, feature_version="unregistered.v1", unregistered_feature=True
    )
    with pytest.raises(ValueError, match="registry"):
        AdmittedDatasetSnapshot.admit(
            bundle.dataset_dir,
            bundle.admission_path,
            provider_evidence_ledger=bundle.evidence_ledger,
            registry_revision=bundle.revision,
            trusted_public_keys=bundle.trusted,
            raw_capture_root=bundle.captures,
        )


def test_registered_dataset_mismatch_and_wrong_strategy_hash_reject(tmp_path):
    context = _context(tmp_path)
    record = _record(context.bundle, "SIG-WRONG", 1.0)
    record["strategy_code_hash"] = "7" * 64
    broken = ExperimentRegistry(tmp_path / "wrong.sqlite3")
    broken.register(record)
    with pytest.raises(ValueError, match="strategy_code_hash"):
        build_registered_xs_forecast(
            broken,
            "SIG-WRONG",
            context.panel,
            decision_utc_ns=context.bundle.created_at,
        )
    other = ExperimentRegistry(tmp_path / "other.sqlite3")
    other.register(_record(context.bundle, context.experiment_id, 2.0))
    forecast = _forecast(context)
    with pytest.raises(ValueError, match="stale or mismatched"):
        optimize_registered_forecast(
            forecast,
            registry=other,
            expected_forecast_receipt_sha256=forecast.receipt_digest(),
            inputs=_inputs(context, forecast),
        )


def test_optimizer_rejects_tampered_alpha_covariance_and_receipt(tmp_path):
    context = _context(tmp_path)
    forecast = _forecast(context)
    alpha = list(forecast.expected_alpha)
    alpha[0] += 1.0
    with pytest.raises(ValueError, match="alpha does not match"):
        _optimize(context, replace(forecast, expected_alpha=tuple(alpha)))
    covariance = [list(row) for row in forecast.covariance]
    covariance[0][0] += 1.0
    with pytest.raises(ValueError, match="covariance does not match"):
        _optimize(
            context,
            replace(
                forecast,
                covariance=tuple(tuple(row) for row in covariance),
            ),
        )
    forecast.receipt["panel_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="receipt digest mismatch"):
        _optimize(context, forecast)


def test_snapshot_rejects_unobserved_reference_price(tmp_path):
    context = _context(tmp_path)
    forecast = _forecast(context)
    reference = _inputs(context, forecast).reference_prices_map()
    reference[ASSET_A] += Decimal("1")
    with pytest.raises(ValueError, match="differs from the verified panel"):
        _inputs(context, forecast, reference=reference)
    times = {name: context.bundle.timestamps[-1] for name in reference}
    times[ASSET_A] += 1
    with pytest.raises(ValueError, match="not a panel observation"):
        _inputs(context, forecast, reference_times=times)


def test_snapshot_round_trip_and_tamper_rejection(tmp_path):
    context = _context(tmp_path)
    forecast = _forecast(context)
    inputs = _inputs(context, forecast)
    restored = PortfolioInputSnapshot.from_dict(
        inputs.as_dict(), panel=context.panel, forecast_receipt=forecast.receipt
    )
    assert restored.digest() == inputs.digest()
    tampered = copy.deepcopy(inputs.as_dict())
    tampered["market_state"]["reference_prices"][ASSET_A] = "1"
    with pytest.raises(ValueError, match="digest mismatch"):
        PortfolioInputSnapshot.from_dict(
            tampered, panel=context.panel, forecast_receipt=forecast.receipt
        )
    other_receipt = dict(forecast.receipt)
    other_receipt["scores_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="round-trip|strategy binding"):
        PortfolioInputSnapshot.from_dict(
            inputs.as_dict(), panel=context.panel, forecast_receipt=other_receipt
        )


def test_snapshot_policy_and_account_reconciliation_fail_closed(tmp_path):
    context = _context(tmp_path)
    forecast = _forecast(context)
    inputs = _inputs(context, forecast)
    tampered = copy.deepcopy(inputs.as_dict())
    tampered["constraints"]["name_weight_limits"][ASSET_A] = "0.5"
    tampered["portfolio_input_sha256"] = content_hash(
        {key: value for key, value in tampered.items() if key != "portfolio_input_sha256"}
    )
    with pytest.raises(ValueError, match="policy digest|encoding mismatch|round-trip"):
        PortfolioInputSnapshot.from_dict(
            tampered, panel=context.panel, forecast_receipt=forecast.receipt
        )
    with pytest.raises(ValueError, match="exceed declared capital"):
        _inputs(
            context,
            forecast,
            previous={ASSET_A: 1000, ASSET_B: 0, ASSET_C: 0},
        )


def test_mismatched_snapshot_inputs_and_stale_liquidity_reject(tmp_path):
    context = _context(tmp_path)
    forecast = _forecast(context)
    with pytest.raises(ValueError, match="previous_holdings"):
        _optimize(context, forecast, previous={ASSET_A: 0})
    with pytest.raises(ValueError, match="sectors"):
        _optimize(context, forecast, sectors={ASSET_A: "only"})
    stale = _liquidity(
        context, as_of_utc_ns=context.bundle.created_at - 1_001
    )
    with pytest.raises(ValueError, match="stale liquidity"):
        _optimize(context, forecast, liquidity=stale)


def test_integration_receipt_and_position_decisions_are_complete(tmp_path):
    context = _context(tmp_path, alpha=100.0)
    forecast = _forecast(context)
    limits = {name: Decimal("1") for name in context.panel.instruments}
    limits[ASSET_A] = Decimal("0")
    plan = _optimize(
        context, forecast, constraints=_constraints(context, name_limits=limits)
    )
    receipt = plan.integration_receipt
    assert receipt["strategy_id"] == "cross_sectional_momentum.v1"
    assert receipt["forecast_receipt"] == forecast.receipt
    assert receipt["dataset_snapshot_sha256"] == context.snapshot.digest()
    assert receipt["verified_panel_sha256"] == context.panel.digest()
    assert receipt["portfolio_input_snapshot"]["dataset"]["release_id"]
    target = {p.instrument_id: p for p in plan.positions}[ASSET_A]
    explanation = target.explanation()
    assert explanation["target_selection"] == "rejected"
    assert "name_limit" in explanation["binding_constraints"]
    for position in plan.positions:
        assert position.explanation()["decision_reason"]


def test_decimal_targets_execute_through_paper_runner(tmp_path):
    context = _context(tmp_path, alpha=2.0)
    plan = _optimize(context, _forecast(context))
    reference = _inputs(context, _forecast(context)).reference_prices_map()
    first_day = date(2026, 1, 5)
    second_day = date(2026, 1, 6)
    observations = [
        DailyBar(
            instrument_id=name,
            trade_date=day,
            open=reference[name],
            high=reference[name] + Decimal("1"),
            low=reference[name] - Decimal("1"),
            close=reference[name],
            volume=1_000_000,
        )
        for day in (first_day, second_day)
        for name in context.panel.instruments
    ]
    result = run_daily_paper(
        observations,
        {first_day: plan.paper_targets()},
        config=PaperConfig(
            starting_cash=plan.capital,
            fee_bps=Decimal("0"),
            spread_bps=Decimal("0"),
            impact_bps=Decimal("0"),
        ),
        run_id="registered-signal-paper-targets",
    )
    assert result.positions == tuple(
        sorted(
            (item.instrument_id, item.quantity)
            for item in plan.positions
            if item.quantity > 0
        )
    )
    assert result.ending_cash == plan.residual_cash


def test_nonfinite_forecast_values_reject(tmp_path):
    context = _context(tmp_path)
    forecast = _forecast(context)
    with pytest.raises(ValueError, match="finite"):
        replace(forecast, expected_alpha=(float("nan"), 0.0, 0.0))


def test_reconstructed_forecast_cannot_reroot_receipt(tmp_path):
    context = _context(tmp_path)
    forecast = _forecast(context)
    trusted = forecast.receipt_digest()
    receipt = {**forecast.receipt, "panel_sha256": "0" * 64}
    with pytest.raises(ValueError, match="trusted forecast receipt digest"):
        _optimize(
            context,
            replace(forecast, receipt=receipt),
            trusted_forecast_sha256=trusted,
        )


def test_walk_forward_calibration_drives_uncertain_alpha_and_portfolio(tmp_path):
    context = _context(tmp_path)
    calibration = _calibration(context)
    record = _record(context.bundle, "SIG-CALIBRATED", 1.0)
    declaration = record["config"]["signal_forecast"]
    declaration["score_calibration"] = "walk_forward_affine_ols_v1"
    declaration["calibration_id"] = "walk-forward-alpha-calibration:v1"
    registry = ExperimentRegistry(tmp_path / "calibrated.sqlite3")
    registry.register(record)
    forecast = build_calibrated_xs_forecast(
        registry,
        "SIG-CALIBRATED",
        context.panel,
        decision_utc_ns=context.bundle.created_at,
        calibration=calibration,
    )
    receipt = forecast.receipt["alpha_calibration"]
    assert receipt["status"] == "frozen_training_only_calibration"
    assert receipt["uses_final_holdout"] is False
    assert receipt["model_sha256"] == calibration.window["model_sha256"]
    assert forecast.receipt["alpha_uncertainty"] is not None
    assert set(forecast.receipt["alpha_uncertainty"]) == set(
        context.panel.instruments
    )
    plan = optimize_registered_forecast(
        forecast,
        registry=registry,
        expected_forecast_receipt_sha256=forecast.receipt_digest(),
        inputs=_inputs(context, forecast),
    )
    assert plan.integration_receipt["forecast_receipt"] == forecast.receipt
    assert plan.digest() == optimize_registered_forecast(
        forecast,
        registry=registry,
        expected_forecast_receipt_sha256=forecast.receipt_digest(),
        inputs=_inputs(context, forecast),
    ).digest()


def test_calibrated_forecast_rejects_tampered_report_or_missing_artifact(
    tmp_path,
):
    context = _context(tmp_path)
    scores, returns = calibration_training_series(context.panel, lookback=2)
    splits = [WalkForwardSplit(0, 0, 4, 5, 7)]
    report = calibrate_walk_forward(
        scores,
        returns,
        splits=splits,
        source_lineage=calibration_source_lineage(context.panel, lookback=2),
    )
    tampered = copy.deepcopy(report)
    tampered["windows"][0]["model"]["slope"] += 1.0
    with pytest.raises(ValueError, match="digest|recomputation|receipt"):
        WalkForwardAlphaCalibration.create(
            panel=context.panel,
            lookback=2,
            report=tampered,
            expected_report_sha256=report["report_sha256"],
            window_index=0,
        )
    record = _record(context.bundle, "SIG-CALIBRATED", 1.0)
    declaration = record["config"]["signal_forecast"]
    declaration["score_calibration"] = "walk_forward_affine_ols_v1"
    declaration["calibration_id"] = "walk-forward-alpha-calibration:v1"
    registry = ExperimentRegistry(tmp_path / "calibrated.sqlite3")
    registry.register(record)
    with pytest.raises(ValueError, match="artifact is required"):
        build_registered_xs_forecast(
            registry,
            "SIG-CALIBRATED",
            context.panel,
            decision_utc_ns=context.bundle.created_at,
        )
