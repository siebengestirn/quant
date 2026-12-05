from __future__ import annotations

import math

import pytest

from nirnay.research.quantlab.options import (
    OptionRight,
    black_scholes_greeks,
    black_scholes_price,
    implied_volatility,
)


def test_put_call_parity_with_dividend_yield() -> None:
    spot = 22500.0
    strike = 22400.0
    years = 0.25
    rate = 0.065
    dividend = 0.012
    volatility = 0.22
    call = black_scholes_price(
        OptionRight.CALL, spot, strike, years, rate, volatility, dividend
    )
    put = black_scholes_price(
        OptionRight.PUT, spot, strike, years, rate, volatility, dividend
    )
    expected = (
        spot * math.exp(-dividend * years)
        - strike * math.exp(-rate * years)
    )
    assert call - put == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("right", [OptionRight.CALL, OptionRight.PUT])
def test_implied_volatility_recovers_model_volatility(right: OptionRight) -> None:
    expected_volatility = 0.31
    market_price = black_scholes_price(
        right, 22000.0, 22100.0, 0.18, 0.06, expected_volatility, 0.01
    )
    actual = implied_volatility(
        right, market_price, 22000.0, 22100.0, 0.18, 0.06, 0.01
    )
    assert actual == pytest.approx(expected_volatility, abs=1e-8)


def test_greeks_have_expected_signs_and_finite_values() -> None:
    call = black_scholes_greeks("CALL", 100.0, 100.0, 1.0, 0.04, 0.2)
    put = black_scholes_greeks("PUT", 100.0, 100.0, 1.0, 0.04, 0.2)
    assert 0.0 < call.delta < 1.0
    assert -1.0 < put.delta < 0.0
    assert call.gamma > 0.0
    assert call.vega_per_unit_volatility > 0.0
    assert call.rho_per_unit_rate > 0.0
    assert put.rho_per_unit_rate < 0.0
    assert all(
        math.isfinite(value)
        for value in (
            call.price,
            call.delta,
            call.gamma,
            call.vega_per_unit_volatility,
            call.theta_per_year,
            call.rho_per_unit_rate,
        )
    )


def test_invalid_inputs_and_out_of_bounds_market_price_fail_closed() -> None:
    with pytest.raises(ValueError):
        black_scholes_price("CALL", 0.0, 100.0, 1.0, 0.04, 0.2)
    with pytest.raises(ValueError):
        black_scholes_greeks("CALL", 100.0, 100.0, 0.0, 0.04, 0.2)
    with pytest.raises(ValueError):
        implied_volatility("CALL", 100.0, 100.0, 100.0, 1.0, 0.04)
