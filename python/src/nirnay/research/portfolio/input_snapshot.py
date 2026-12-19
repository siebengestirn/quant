"""Immutable evidence-bound inputs for the registered portfolio optimizer.

``PortfolioInputSnapshot`` binds the admitted dataset and forecast to exact
market, account and policy state at one decision boundary. Reference prices
must be observations in the verified panel, liquidity records carry source
and evidence identities, account cash reconciles to Decimal holdings value,
and versioned policy digests cover the complete optimizer constraints.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from nirnay.research.experiments.schema import content_hash
from nirnay.research.features.admitted import VerifiedFeaturePanel

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_SHA256_CHARS = frozenset("0123456789abcdef")
_DATASET_FIELDS = frozenset(
    {
        "release_id",
        "dataset_version",
        "manifest_sha256",
        "universe_id",
        "knowledge_time_utc_ns",
        "dataset_snapshot_sha256",
        "verified_panel_sha256",
    }
)
_STRATEGY_FIELDS = frozenset(
    {"strategy_id", "strategy_version", "forecast_digest"}
)
_MARKET_FIELDS = frozenset(
    {
        "reference_prices",
        "price_observation_times_ns",
        "sector_classification_revision",
        "sector_classification_effective_utc_ns",
        "sector_classification_sha256",
        "sectors",
        "liquidity_estimates",
        "liquidity_evidence_sha256",
    }
)
_ACCOUNT_FIELDS = frozenset(
    {
        "account_id",
        "capital",
        "cash",
        "capital_snapshot_sha256",
        "holdings_snapshot_sha256",
        "previous_holdings",
    }
)
_CONSTRAINT_FIELDS = frozenset(
    {
        "portfolio_policy_version",
        "portfolio_policy_sha256",
        "risk_policy_version",
        "risk_policy_sha256",
        "name_weight_limits",
        "sector_weight_limits",
        "turnover_budget",
        "max_volatility",
        "risk_aversion",
        "max_iterations",
        "tolerance",
    }
)
_LIQUIDITY_FIELDS = frozenset(
    {
        "average_daily_value",
        "participation_limit",
        "as_of_utc_ns",
        "source_id",
        "evidence_sha256",
        "dataset_version",
    }
)
_SNAPSHOT_FIELDS = frozenset(
    {
        "schema_version",
        "decision_utc_ns",
        "dataset",
        "strategy",
        "market_state",
        "account_state",
        "constraints",
        "portfolio_input_sha256",
    }
)


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError(f"{name} must be a Decimal or integer")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def _canonical_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be canonical decimal text")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is not a decimal") from exc
    if not parsed.is_finite() or str(parsed) != value:
        raise ValueError(f"{name} must be canonical decimal text")
    return parsed


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _positive_timestamp(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer UTC timestamp")
    return value


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _sha256(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in _SHA256_CHARS for character in value)
    ):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")
    return value


def _mapping(value: object, name: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be an object")
    return value


@dataclass(frozen=True, slots=True)
class LiquidityEstimate:
    """Source-bound traded-value estimate and target participation limit."""

    average_daily_value: Decimal
    participation_limit: Decimal
    as_of_utc_ns: int
    source_id: str
    evidence_sha256: str
    dataset_version: str

    def __post_init__(self) -> None:
        value = _decimal(self.average_daily_value, "average_daily_value")
        participation = _decimal(
            self.participation_limit, "participation_limit"
        )
        if value <= 0:
            raise ValueError("average_daily_value must be positive")
        if not _ZERO < participation <= _ONE:
            raise ValueError("participation_limit must be within (0, 1]")
        _positive_timestamp(self.as_of_utc_ns, "liquidity as_of_utc_ns")
        _text(self.source_id, "liquidity source_id")
        _sha256(self.evidence_sha256, "liquidity evidence_sha256")
        _text(self.dataset_version, "liquidity dataset_version")
        object.__setattr__(self, "average_daily_value", value)
        object.__setattr__(self, "participation_limit", participation)

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical source-bound estimate."""
        return {
            "average_daily_value": str(self.average_daily_value),
            "participation_limit": str(self.participation_limit),
            "as_of_utc_ns": self.as_of_utc_ns,
            "source_id": self.source_id,
            "evidence_sha256": self.evidence_sha256,
            "dataset_version": self.dataset_version,
        }


@dataclass(frozen=True, slots=True)
class PortfolioConstraints:
    """Hard name, sector, turnover and volatility limits for one decision."""

    name_weight_limits: Mapping[str, Decimal]
    sector_weight_limits: Mapping[str, Decimal]
    turnover_budget: Decimal
    max_volatility: float
    risk_aversion: float = 1.0
    max_iterations: int = 2000
    tolerance: float = 1e-10

    def __post_init__(self) -> None:
        if not isinstance(self.name_weight_limits, Mapping):
            raise ValueError("name_weight_limits must be a mapping")
        if not isinstance(self.sector_weight_limits, Mapping):
            raise ValueError("sector_weight_limits must be a mapping")
        turnover = _decimal(self.turnover_budget, "turnover_budget")
        if not _ZERO <= turnover <= _TWO:
            raise ValueError("turnover_budget must be within [0, 2]")
        if _number(self.max_volatility, "max_volatility") <= 0.0:
            raise ValueError("max_volatility must be positive")
        if _number(self.risk_aversion, "risk_aversion") <= 0.0:
            raise ValueError("risk_aversion must be positive")
        if type(self.max_iterations) is not int or self.max_iterations <= 0:
            raise ValueError("max_iterations must be a positive integer")
        if _number(self.tolerance, "tolerance") <= 0.0:
            raise ValueError("tolerance must be positive")
        object.__setattr__(self, "turnover_budget", turnover)


def _constraint_values(constraints: PortfolioConstraints) -> dict[str, Any]:
    return {
        "name_weight_limits": {
            name: str(_decimal(value, "name weight limit"))
            for name, value in sorted(constraints.name_weight_limits.items())
        },
        "sector_weight_limits": {
            sector: str(_decimal(value, "sector weight limit"))
            for sector, value in sorted(
                constraints.sector_weight_limits.items()
            )
        },
        "turnover_budget": str(constraints.turnover_budget),
        "max_volatility": _number(constraints.max_volatility, "max_volatility"),
        "risk_aversion": _number(constraints.risk_aversion, "risk_aversion"),
        "max_iterations": constraints.max_iterations,
        "tolerance": _number(constraints.tolerance, "tolerance"),
    }


def _policy_body(
    values: Mapping[str, Any],
    portfolio_version: str,
    risk_version: str,
    risk_digest: str,
) -> dict[str, Any]:
    numeric = _constraint_values(
        PortfolioConstraints(
            name_weight_limits={
                name: _canonical_decimal(value, "name weight limit")
                for name, value in values["name_weight_limits"].items()
            },
            sector_weight_limits={
                sector: _canonical_decimal(value, "sector weight limit")
                for sector, value in values["sector_weight_limits"].items()
            },
            turnover_budget=_canonical_decimal(
                values["turnover_budget"], "turnover_budget"
            ),
            max_volatility=values["max_volatility"],
            risk_aversion=values["risk_aversion"],
            max_iterations=values["max_iterations"],
            tolerance=values["tolerance"],
        )
    )
    portfolio_digest = content_hash(
        {"portfolio_policy_version": portfolio_version, **numeric}
    )
    return {
        "portfolio_policy_version": portfolio_version,
        "portfolio_policy_sha256": portfolio_digest,
        "risk_policy_version": risk_version,
        "risk_policy_sha256": risk_digest,
        **numeric,
    }


def _body_from_json(
    decision_utc_ns: int,
    dataset_json: str,
    strategy_json: str,
    market_json: str,
    account_json: str,
    constraints_json: str,
) -> dict[str, Any]:
    import json

    return {
        "schema_version": 1,
        "decision_utc_ns": decision_utc_ns,
        "dataset": json.loads(dataset_json),
        "strategy": json.loads(strategy_json),
        "market_state": json.loads(market_json),
        "account_state": json.loads(account_json),
        "constraints": json.loads(constraints_json),
    }


def _account_precision(values: list[Decimal]) -> int:
    return 80 + sum(
        len(value.as_tuple().digits) + abs(value.as_tuple().exponent)
        for value in values
    )


def _previous_total(
    reference: Mapping[str, Any], holdings: Mapping[str, Any]
) -> Decimal:
    values = [
        _canonical_decimal(reference[name], "reference price")
        for name in sorted(holdings)
    ]
    with localcontext() as context:
        context.prec = _account_precision(values)
        return sum(
            (
                _canonical_decimal(reference[name], "reference price")
                * holdings[name]
                for name in sorted(holdings)
            ),
            _ZERO,
        )


def _validate_body(body: Mapping[str, Any]) -> None:
    if set(body) != _SNAPSHOT_FIELDS - {"portfolio_input_sha256"}:
        raise ValueError("portfolio input snapshot has invalid fields")
    if body["schema_version"] != 1 or type(body["schema_version"]) is not int:
        raise ValueError("portfolio input snapshot schema_version must be 1")
    decision = _positive_timestamp(body["decision_utc_ns"], "decision_utc_ns")
    dataset = _mapping(body["dataset"], "dataset")
    strategy = _mapping(body["strategy"], "strategy")
    market = _mapping(body["market_state"], "market_state")
    account = _mapping(body["account_state"], "account_state")
    constraints = _mapping(body["constraints"], "constraints")
    if set(dataset) != _DATASET_FIELDS:
        raise ValueError("portfolio dataset evidence has invalid fields")
    if set(strategy) != _STRATEGY_FIELDS:
        raise ValueError("portfolio strategy evidence has invalid fields")
    if set(market) != _MARKET_FIELDS:
        raise ValueError("portfolio market state has invalid fields")
    if set(account) != _ACCOUNT_FIELDS:
        raise ValueError("portfolio account state has invalid fields")
    if set(constraints) != _CONSTRAINT_FIELDS:
        raise ValueError("portfolio constraints have invalid fields")
    for name in ("release_id", "dataset_version", "universe_id"):
        _text(dataset[name], f"dataset.{name}")
    for name in (
        "manifest_sha256",
        "dataset_snapshot_sha256",
        "verified_panel_sha256",
    ):
        _sha256(dataset[name], f"dataset.{name}")
    _positive_timestamp(
        dataset["knowledge_time_utc_ns"], "dataset knowledge time"
    )
    if dataset["knowledge_time_utc_ns"] > decision:
        raise ValueError("dataset knowledge time occurs after the decision")
    _text(strategy["strategy_id"], "strategy_id")
    _text(strategy["strategy_version"], "strategy_version")
    _sha256(strategy["forecast_digest"], "forecast_digest")
    _text(market["sector_classification_revision"], "sector revision")
    _positive_timestamp(
        market["sector_classification_effective_utc_ns"],
        "sector classification effective time",
    )
    if market["sector_classification_effective_utc_ns"] > decision:
        raise ValueError("sector classification becomes effective in future")
    _sha256(
        market["sector_classification_sha256"], "sector classification digest"
    )
    _sha256(market["liquidity_evidence_sha256"], "liquidity evidence digest")
    holdings = _mapping(account["previous_holdings"], "previous_holdings")
    reference = _mapping(market["reference_prices"], "reference_prices")
    times = _mapping(
        market["price_observation_times_ns"], "price_observation_times_ns"
    )
    sectors = _mapping(market["sectors"], "sectors")
    liquidity = _mapping(market["liquidity_estimates"], "liquidity_estimates")
    names = _mapping(constraints["name_weight_limits"], "name_weight_limits")
    instruments = tuple(sorted(holdings))
    if not instruments:
        raise ValueError("portfolio input snapshot requires instruments")
    expected = set(instruments)
    for values, name in (
        (reference, "reference_prices"),
        (times, "price_observation_times_ns"),
        (sectors, "sectors"),
        (liquidity, "liquidity_estimates"),
        (names, "name_weight_limits"),
    ):
        if set(values) != expected:
            raise ValueError(f"{name} must cover exactly the instruments")
    for name in instruments:
        _text(name, "instrument_id")
        quantity = holdings[name]
        if isinstance(quantity, bool) or not isinstance(quantity, int):
            raise ValueError("previous holdings must be integers")
        if quantity < 0:
            raise ValueError("previous holdings must be non-negative")
        if _canonical_decimal(reference[name], "reference price") <= 0:
            raise ValueError("reference prices must be positive")
        observed = _positive_timestamp(times[name], "price observation time")
        if observed > decision:
            raise ValueError("reference price occurs after the decision")
        _text(sectors[name], "sector")
        estimate = _mapping(liquidity[name], "liquidity estimate")
        if set(estimate) != _LIQUIDITY_FIELDS:
            raise ValueError("liquidity estimate has invalid fields")
        decoded = LiquidityEstimate(
            average_daily_value=_canonical_decimal(
                estimate["average_daily_value"], "average_daily_value"
            ),
            participation_limit=_canonical_decimal(
                estimate["participation_limit"], "participation_limit"
            ),
            as_of_utc_ns=estimate["as_of_utc_ns"],
            source_id=estimate["source_id"],
            evidence_sha256=estimate["evidence_sha256"],
            dataset_version=estimate["dataset_version"],
        )
        if decoded.as_of_utc_ns > decision:
            raise ValueError("liquidity estimate occurs after the decision")
        if decoded.dataset_version != dataset["dataset_version"]:
            raise ValueError("liquidity estimate dataset binding mismatch")
        if estimate != decoded.as_dict():
            raise ValueError("liquidity estimate is not canonical")
        limit = _canonical_decimal(names[name], "name weight limit")
        if not _ZERO <= limit <= _ONE:
            raise ValueError("name weight limits must be within [0, 1]")
    sector_limits = _mapping(
        constraints["sector_weight_limits"], "sector_weight_limits"
    )
    if set(sector_limits) != set(sectors.values()):
        raise ValueError("sector limits must cover exactly declared sectors")
    for sector, value in sector_limits.items():
        _text(sector, "sector")
        limit = _canonical_decimal(value, "sector weight limit")
        if not _ZERO <= limit <= _ONE:
            raise ValueError("sector weight limits must be within [0, 1]")
    capital = _canonical_decimal(account["capital"], "capital")
    cash = _canonical_decimal(account["cash"], "cash")
    if capital <= 0 or cash < 0:
        raise ValueError("capital must be positive and cash non-negative")
    if cash > capital:
        raise ValueError("cash exceeds capital")
    previous_total = _previous_total(reference, holdings)
    with localcontext() as context:
        context.prec = _account_precision([capital, cash, previous_total])
        if cash + previous_total != capital:
            raise ValueError(
                "account cash and holdings do not reconcile to capital"
            )
    _text(account["account_id"], "account_id")
    _sha256(account["capital_snapshot_sha256"], "capital snapshot digest")
    _sha256(account["holdings_snapshot_sha256"], "holdings snapshot digest")
    _text(constraints["portfolio_policy_version"], "portfolio policy version")
    _text(constraints["risk_policy_version"], "risk policy version")
    _sha256(constraints["portfolio_policy_sha256"], "portfolio policy digest")
    _sha256(constraints["risk_policy_sha256"], "risk policy digest")
    numeric = {
        key: constraints[key]
        for key in (
            "name_weight_limits",
            "sector_weight_limits",
            "turnover_budget",
            "max_volatility",
            "risk_aversion",
            "max_iterations",
            "tolerance",
        )
    }
    expected_policy = _policy_body(
        numeric,
        constraints["portfolio_policy_version"],
        constraints["risk_policy_version"],
        constraints["risk_policy_sha256"],
    )
    if dict(constraints) != expected_policy:
        raise ValueError("portfolio policy digest or encoding mismatch")


@dataclass(frozen=True, slots=True)
class PortfolioInputSnapshot:
    """Complete digest-pinned decision inputs with verified lineage."""

    decision_utc_ns: int
    _dataset_json: str = field(repr=False)
    _strategy_json: str = field(repr=False)
    _market_json: str = field(repr=False)
    _account_json: str = field(repr=False)
    _constraints_json: str = field(repr=False)
    _digest: str = field(repr=False)

    def __post_init__(self) -> None:
        body = self._body()
        _validate_body(body)
        _sha256(self._digest, "portfolio_input_sha256")
        if content_hash(body) != self._digest:
            raise ValueError("portfolio input snapshot digest mismatch")

    def _body(self) -> dict[str, Any]:
        return _body_from_json(
            self.decision_utc_ns,
            self._dataset_json,
            self._strategy_json,
            self._market_json,
            self._account_json,
            self._constraints_json,
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the canonical nested snapshot and its digest."""
        return {**self._body(), "portfolio_input_sha256": self.digest()}

    def digest(self) -> str:
        """Return the content-addressed decision-input digest."""
        if content_hash(self._body()) != self._digest:
            raise ValueError("portfolio input snapshot digest mismatch")
        return self._digest

    @property
    def capital(self) -> Decimal:
        """Return exact reconciled account capital."""
        return Decimal(self._body()["account_state"]["capital"])

    @property
    def cash(self) -> Decimal:
        """Return exact uninvested account cash."""
        return Decimal(self._body()["account_state"]["cash"])

    def previous_holdings_map(self) -> dict[str, int]:
        """Return a fresh previous-holdings mapping."""
        return dict(self._body()["account_state"]["previous_holdings"])

    def reference_prices_map(self) -> dict[str, Decimal]:
        """Return dataset-observed Decimal reference prices."""
        return {
            name: Decimal(value)
            for name, value in self._body()["market_state"][
                "reference_prices"
            ].items()
        }

    def price_observation_times_map(self) -> dict[str, int]:
        """Return each reference price's observation timestamp."""
        return dict(self._body()["market_state"]["price_observation_times_ns"])

    def liquidity_map(self) -> dict[str, LiquidityEstimate]:
        """Return fresh source-bound liquidity estimates."""
        result = {}
        for name, value in self._body()["market_state"][
            "liquidity_estimates"
        ].items():
            result[name] = LiquidityEstimate(
                average_daily_value=Decimal(value["average_daily_value"]),
                participation_limit=Decimal(value["participation_limit"]),
                as_of_utc_ns=value["as_of_utc_ns"],
                source_id=value["source_id"],
                evidence_sha256=value["evidence_sha256"],
                dataset_version=value["dataset_version"],
            )
        return result

    def sectors_map(self) -> dict[str, str]:
        """Return the effective-dated sector classification."""
        return dict(self._body()["market_state"]["sectors"])

    def constraints(self) -> PortfolioConstraints:
        """Return fresh typed optimizer constraints."""
        values = self._body()["constraints"]
        return PortfolioConstraints(
            name_weight_limits={
                name: Decimal(value)
                for name, value in values["name_weight_limits"].items()
            },
            sector_weight_limits={
                sector: Decimal(value)
                for sector, value in values["sector_weight_limits"].items()
            },
            turnover_budget=Decimal(values["turnover_budget"]),
            max_volatility=values["max_volatility"],
            risk_aversion=values["risk_aversion"],
            max_iterations=values["max_iterations"],
            tolerance=values["tolerance"],
        )

    def verify(
        self,
        *,
        panel: VerifiedFeaturePanel,
        forecast_receipt: Mapping[str, Any],
    ) -> None:
        """Rebind this snapshot to its dataset and forecast authorities."""
        restored = PortfolioInputSnapshot.from_dict(
            self.as_dict(),
            panel=panel,
            forecast_receipt=forecast_receipt,
        )
        if restored.as_dict() != self.as_dict():
            raise ValueError("portfolio input snapshot verification mismatch")

    @classmethod
    def create(
        cls,
        *,
        panel: VerifiedFeaturePanel,
        forecast_receipt: Mapping[str, Any],
        decision_utc_ns: int,
        account_id: str,
        capital: Decimal,
        capital_snapshot_sha256: str,
        holdings_snapshot_sha256: str,
        previous_holdings: Mapping[str, int],
        liquidity_estimates: Mapping[str, LiquidityEstimate],
        sectors: Mapping[str, str],
        sector_classification_revision: str,
        sector_classification_effective_utc_ns: int,
        constraints: PortfolioConstraints,
        portfolio_policy_version: str,
        risk_policy_version: str,
        risk_policy_sha256: str,
        reference_prices: Mapping[str, Decimal] | None = None,
        reference_price_timestamps_ns: Mapping[str, int] | None = None,
    ) -> PortfolioInputSnapshot:
        """Create one snapshot after validating every evidence boundary."""
        import json

        if not isinstance(panel, VerifiedFeaturePanel):
            raise ValueError("panel must be a VerifiedFeaturePanel")
        panel.verify()
        if not isinstance(forecast_receipt, Mapping):
            raise ValueError("forecast_receipt must be a mapping")
        forecast_digest = content_hash(forecast_receipt)
        if forecast_receipt.get("verified_panel_sha256") != panel.digest():
            raise ValueError("forecast receipt panel binding mismatch")
        binding = panel.binding_fields()
        for name, value in binding.items():
            if name in forecast_receipt and forecast_receipt[name] != value:
                raise ValueError(f"forecast receipt {name} binding mismatch")
        decision = _positive_timestamp(decision_utc_ns, "decision_utc_ns")
        if forecast_receipt.get("decision_utc_ns") != decision:
            raise ValueError(
                "portfolio decision differs from forecast decision"
            )
        if panel.as_of_utc_ns > decision:
            raise ValueError("forecast observations occur after the decision")
        if not isinstance(previous_holdings, Mapping) or not previous_holdings:
            raise ValueError("previous_holdings must be a non-empty mapping")
        instruments = panel.instruments
        if tuple(sorted(previous_holdings)) != instruments:
            raise ValueError(
                "previous_holdings must cover forecast instruments"
            )
        if reference_prices is not None and not isinstance(
            reference_prices, Mapping
        ):
            raise ValueError("reference_prices must be a mapping")
        if reference_price_timestamps_ns is not None and not isinstance(
            reference_price_timestamps_ns, Mapping
        ):
            raise ValueError("reference price timestamps must be a mapping")
        selected_times = (
            {name: panel.as_of_utc_ns for name in instruments}
            if reference_price_timestamps_ns is None
            else dict(reference_price_timestamps_ns)
        )
        if set(selected_times) != set(instruments):
            raise ValueError(
                "reference price timestamps must cover instruments"
            )
        clean_prices: dict[str, Decimal] = {}
        clean_times: dict[str, int] = {}
        for index, name in enumerate(instruments):
            observed = _positive_timestamp(
                selected_times[name], "price observation time"
            )
            if observed not in panel.timestamps_ns:
                raise ValueError("reference price is not a panel observation")
            value_index = panel.timestamps_ns.index(observed)
            observed_price = Decimal(str(panel.values[index][value_index]))
            if reference_prices is not None:
                supplied = _decimal(
                    reference_prices[name], f"reference_prices[{name}]"
                )
                if supplied != observed_price:
                    raise ValueError(
                        "reference price differs from the verified panel"
                    )
            clean_prices[name] = observed_price
            clean_times[name] = observed
        if not isinstance(liquidity_estimates, Mapping):
            raise ValueError("liquidity_estimates must be a mapping")
        if set(liquidity_estimates) != set(instruments):
            raise ValueError("liquidity_estimates must cover instruments")
        clean_liquidity: dict[str, dict[str, Any]] = {}
        for name in instruments:
            estimate = liquidity_estimates[name]
            if not isinstance(estimate, LiquidityEstimate):
                raise ValueError("invalid LiquidityEstimate")
            if estimate.as_of_utc_ns > decision:
                raise ValueError("liquidity estimate occurs after the decision")
            if (
                estimate.dataset_version
                != panel.source_snapshot.dataset_version
            ):
                raise ValueError("liquidity estimate dataset binding mismatch")
            clean_liquidity[name] = estimate.as_dict()
        if not isinstance(sectors, Mapping) or set(sectors) != set(instruments):
            raise ValueError("sectors must cover exactly the instruments")
        clean_sectors = {
            name: _text(sectors[name], f"sectors[{name}]")
            for name in instruments
        }
        if not isinstance(constraints, PortfolioConstraints):
            raise ValueError("constraints must be PortfolioConstraints")
        if set(constraints.name_weight_limits) != set(instruments):
            raise ValueError("name_weight_limits must cover instruments")
        if set(constraints.sector_weight_limits) != set(clean_sectors.values()):
            raise ValueError("sector_weight_limits must cover declared sectors")
        capital_value = _decimal(capital, "capital")
        clean_previous: dict[str, int] = {}
        for name in instruments:
            quantity = previous_holdings[name]
            if (
                isinstance(quantity, bool)
                or not isinstance(quantity, int)
                or quantity < 0
            ):
                raise ValueError(
                    "previous holdings must be non-negative integers"
                )
            clean_previous[name] = quantity
        with localcontext() as context:
            context.prec = _account_precision(
                [capital_value, *clean_prices.values()]
            )
            previous_total = sum(
                (
                    clean_prices[name] * clean_previous[name]
                    for name in instruments
                ),
                _ZERO,
            )
            if previous_total > capital_value:
                raise ValueError("previous holdings exceed declared capital")
            cash = capital_value - previous_total
        dataset = {
            "release_id": panel.source_snapshot.admission_receipt["release_id"],
            "dataset_version": panel.source_snapshot.dataset_version,
            "manifest_sha256": panel.source_snapshot.dataset_manifest_sha256,
            "universe_id": panel.source_snapshot.admission_receipt[
                "universe_id"
            ],
            "knowledge_time_utc_ns": panel.source_snapshot.dataset_as_of_ns,
            "dataset_snapshot_sha256": panel.snapshot_digest(),
            "verified_panel_sha256": panel.digest(),
        }
        strategy_spec = _mapping(
            forecast_receipt.get("strategy_spec"), "strategy_spec"
        )
        strategy = {
            "strategy_id": _text(
                forecast_receipt.get("strategy_id"), "strategy_id"
            ),
            "strategy_version": _text(
                strategy_spec.get("version"), "strategy_version"
            ),
            "forecast_digest": forecast_digest,
        }
        sector_revision = _text(
            sector_classification_revision, "sector_classification_revision"
        )
        sector_effective = _positive_timestamp(
            sector_classification_effective_utc_ns,
            "sector_classification_effective_utc_ns",
        )
        sector_digest = content_hash(
            {
                "revision": sector_revision,
                "effective_utc_ns": sector_effective,
                "sectors": clean_sectors,
            }
        )
        liquidity_digest = content_hash(
            {
                name: {
                    "source_id": value["source_id"],
                    "evidence_sha256": value["evidence_sha256"],
                    "dataset_version": value["dataset_version"],
                }
                for name, value in clean_liquidity.items()
            }
        )
        market = {
            "reference_prices": {
                name: str(clean_prices[name]) for name in instruments
            },
            "price_observation_times_ns": clean_times,
            "sector_classification_revision": sector_revision,
            "sector_classification_effective_utc_ns": sector_effective,
            "sector_classification_sha256": sector_digest,
            "sectors": clean_sectors,
            "liquidity_estimates": clean_liquidity,
            "liquidity_evidence_sha256": liquidity_digest,
        }
        account = {
            "account_id": _text(account_id, "account_id"),
            "capital": str(capital_value),
            "cash": str(cash),
            "capital_snapshot_sha256": _sha256(
                capital_snapshot_sha256, "capital_snapshot_sha256"
            ),
            "holdings_snapshot_sha256": _sha256(
                holdings_snapshot_sha256, "holdings_snapshot_sha256"
            ),
            "previous_holdings": clean_previous,
        }
        numeric = _constraint_values(constraints)
        policy = _policy_body(
            numeric,
            _text(portfolio_policy_version, "portfolio_policy_version"),
            _text(risk_policy_version, "risk_policy_version"),
            _sha256(risk_policy_sha256, "risk_policy_sha256"),
        )
        body = {
            "schema_version": 1,
            "decision_utc_ns": decision,
            "dataset": dataset,
            "strategy": strategy,
            "market_state": market,
            "account_state": account,
            "constraints": policy,
        }
        _validate_body(body)
        encoded = {
            name: json.dumps(body[name], sort_keys=True, separators=(",", ":"))
            for name in (
                "dataset",
                "strategy",
                "market_state",
                "account_state",
                "constraints",
            )
        }
        return cls(
            decision_utc_ns=decision,
            _dataset_json=encoded["dataset"],
            _strategy_json=encoded["strategy"],
            _market_json=encoded["market_state"],
            _account_json=encoded["account_state"],
            _constraints_json=encoded["constraints"],
            _digest=content_hash(body),
        )

    @classmethod
    def from_dict(
        cls,
        payload: object,
        *,
        panel: VerifiedFeaturePanel,
        forecast_receipt: Mapping[str, Any],
    ) -> PortfolioInputSnapshot:
        """Decode and rebind a serialized snapshot to typed authorities."""
        if not isinstance(payload, Mapping) or set(payload) != _SNAPSHOT_FIELDS:
            raise ValueError("portfolio input snapshot has invalid fields")
        _sha256(payload["portfolio_input_sha256"], "portfolio_input_sha256")
        unsigned = {
            key: value
            for key, value in payload.items()
            if key != "portfolio_input_sha256"
        }
        if content_hash(unsigned) != payload["portfolio_input_sha256"]:
            raise ValueError("portfolio input snapshot digest mismatch")
        dataset = _mapping(payload["dataset"], "dataset")
        strategy = _mapping(payload["strategy"], "strategy")
        market = _mapping(payload["market_state"], "market_state")
        account = _mapping(payload["account_state"], "account_state")
        policy = _mapping(payload["constraints"], "constraints")
        liquidity_values = {}
        liquidity = _mapping(market["liquidity_estimates"], "liquidity")
        for name, value in liquidity.items():
            item = _mapping(value, "liquidity estimate")
            liquidity_values[name] = LiquidityEstimate(
                average_daily_value=_canonical_decimal(
                    item["average_daily_value"], "average_daily_value"
                ),
                participation_limit=_canonical_decimal(
                    item["participation_limit"], "participation_limit"
                ),
                as_of_utc_ns=item["as_of_utc_ns"],
                source_id=item["source_id"],
                evidence_sha256=item["evidence_sha256"],
                dataset_version=item["dataset_version"],
            )
        reference = _mapping(market["reference_prices"], "reference_prices")
        constraints = PortfolioConstraints(
            name_weight_limits={
                name: _canonical_decimal(value, "name weight limit")
                for name, value in _mapping(
                    policy["name_weight_limits"], "name_weight_limits"
                ).items()
            },
            sector_weight_limits={
                sector: _canonical_decimal(value, "sector weight limit")
                for sector, value in _mapping(
                    policy["sector_weight_limits"], "sector_weight_limits"
                ).items()
            },
            turnover_budget=_canonical_decimal(
                policy["turnover_budget"], "turnover_budget"
            ),
            max_volatility=policy["max_volatility"],
            risk_aversion=policy["risk_aversion"],
            max_iterations=policy["max_iterations"],
            tolerance=policy["tolerance"],
        )
        restored = cls.create(
            panel=panel,
            forecast_receipt=forecast_receipt,
            decision_utc_ns=payload["decision_utc_ns"],
            account_id=account["account_id"],
            capital=_canonical_decimal(account["capital"], "capital"),
            capital_snapshot_sha256=account["capital_snapshot_sha256"],
            holdings_snapshot_sha256=account["holdings_snapshot_sha256"],
            previous_holdings=account["previous_holdings"],
            liquidity_estimates=liquidity_values,
            sectors=market["sectors"],
            sector_classification_revision=market[
                "sector_classification_revision"
            ],
            sector_classification_effective_utc_ns=market[
                "sector_classification_effective_utc_ns"
            ],
            constraints=constraints,
            portfolio_policy_version=policy["portfolio_policy_version"],
            risk_policy_version=policy["risk_policy_version"],
            risk_policy_sha256=policy["risk_policy_sha256"],
            reference_prices={
                name: _canonical_decimal(value, "reference price")
                for name, value in reference.items()
            },
            reference_price_timestamps_ns=market["price_observation_times_ns"],
        )
        if restored.as_dict() != dict(payload):
            raise ValueError("portfolio input snapshot round-trip mismatch")
        expected_dataset = restored.as_dict()["dataset"]
        if dict(dataset) != expected_dataset:
            raise ValueError("portfolio dataset binding mismatch")
        expected_strategy = restored.as_dict()["strategy"]
        if dict(strategy) != expected_strategy:
            raise ValueError("portfolio strategy binding mismatch")
        return restored
