from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum


class OptionRight(StrEnum):
    CALL = "CALL"
    PUT = "PUT"


@dataclass(frozen=True, slots=True)
class Greeks:
    price: float
    delta: float
    gamma: float
    vega_per_unit_volatility: float
    theta_per_year: float
    rho_per_unit_rate: float


def _validate(
    spot: float,
    strike: float,
    years: float,
    risk_free_rate: float,
    dividend_yield: float,
    volatility: float,
) -> None:
    values = (spot, strike, years, risk_free_rate, dividend_yield, volatility)
    if any(not math.isfinite(value) for value in values):
        raise ValueError("all model inputs must be finite")
    if spot <= 0.0 or strike <= 0.0:
        raise ValueError("spot and strike must be positive")
    if years <= 0.0:
        raise ValueError("time to expiry must be positive")
    if volatility <= 0.0:
        raise ValueError("volatility must be positive")


def _cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _pdf(value: float) -> float:
    return math.exp(-0.5 * value * value) / math.sqrt(2.0 * math.pi)


def _d1_d2(
    spot: float,
    strike: float,
    years: float,
    risk_free_rate: float,
    dividend_yield: float,
    volatility: float,
) -> tuple[float, float]:
    root_time = math.sqrt(years)
    d1 = (
        math.log(spot / strike)
        + (risk_free_rate - dividend_yield + 0.5 * volatility * volatility) * years
    ) / (volatility * root_time)
    return d1, d1 - volatility * root_time


def black_scholes_price(
    right: OptionRight | str,
    spot: float,
    strike: float,
    years: float,
    risk_free_rate: float,
    volatility: float,
    dividend_yield: float = 0.0,
) -> float:
    option_right = OptionRight(right)
    _validate(spot, strike, years, risk_free_rate, dividend_yield, volatility)
    d1, d2 = _d1_d2(
        spot, strike, years, risk_free_rate, dividend_yield, volatility
    )
    discounted_spot = spot * math.exp(-dividend_yield * years)
    discounted_strike = strike * math.exp(-risk_free_rate * years)
    if option_right is OptionRight.CALL:
        return discounted_spot * _cdf(d1) - discounted_strike * _cdf(d2)
    return discounted_strike * _cdf(-d2) - discounted_spot * _cdf(-d1)


def black_scholes_greeks(
    right: OptionRight | str,
    spot: float,
    strike: float,
    years: float,
    risk_free_rate: float,
    volatility: float,
    dividend_yield: float = 0.0,
) -> Greeks:
    option_right = OptionRight(right)
    _validate(spot, strike, years, risk_free_rate, dividend_yield, volatility)
    d1, d2 = _d1_d2(
        spot, strike, years, risk_free_rate, dividend_yield, volatility
    )
    root_time = math.sqrt(years)
    discount_r = math.exp(-risk_free_rate * years)
    discount_q = math.exp(-dividend_yield * years)
    density = _pdf(d1)
    gamma = discount_q * density / (spot * volatility * root_time)
    vega = spot * discount_q * density * root_time
    diffusion_theta = -spot * discount_q * density * volatility / (2.0 * root_time)
    if option_right is OptionRight.CALL:
        price = black_scholes_price(
            option_right, spot, strike, years, risk_free_rate, volatility, dividend_yield
        )
        delta = discount_q * _cdf(d1)
        theta = (
            diffusion_theta
            - risk_free_rate * strike * discount_r * _cdf(d2)
            + dividend_yield * spot * discount_q * _cdf(d1)
        )
        rho = strike * years * discount_r * _cdf(d2)
    else:
        price = black_scholes_price(
            option_right, spot, strike, years, risk_free_rate, volatility, dividend_yield
        )
        delta = discount_q * (_cdf(d1) - 1.0)
        theta = (
            diffusion_theta
            + risk_free_rate * strike * discount_r * _cdf(-d2)
            - dividend_yield * spot * discount_q * _cdf(-d1)
        )
        rho = -strike * years * discount_r * _cdf(-d2)
    result = Greeks(price, delta, gamma, vega, theta, rho)
    if any(not math.isfinite(value) for value in (
        result.price, result.delta, result.gamma, result.vega_per_unit_volatility,
        result.theta_per_year, result.rho_per_unit_rate
    )):
        raise ArithmeticError("option model produced a non-finite result")
    return result


def implied_volatility(
    right: OptionRight | str,
    market_price: float,
    spot: float,
    strike: float,
    years: float,
    risk_free_rate: float,
    dividend_yield: float = 0.0,
    lower_volatility: float = 1e-8,
    upper_volatility: float = 5.0,
    tolerance: float = 1e-10,
    max_iterations: int = 256,
) -> float:
    option_right = OptionRight(right)
    if not math.isfinite(market_price) or market_price <= 0.0:
        raise ValueError("market price must be finite and positive")
    _validate(
        spot, strike, years, risk_free_rate, dividend_yield, lower_volatility
    )
    if not math.isfinite(upper_volatility) or upper_volatility <= lower_volatility:
        raise ValueError("volatility bounds are invalid")
    if not math.isfinite(tolerance) or tolerance <= 0.0:
        raise ValueError("tolerance must be positive and finite")
    if type(max_iterations) is not int or max_iterations <= 0:
        raise ValueError("max_iterations must be a positive integer")
    discount_spot = spot * math.exp(-dividend_yield * years)
    discount_strike = strike * math.exp(-risk_free_rate * years)
    if option_right is OptionRight.CALL:
        lower_bound = max(0.0, discount_spot - discount_strike)
        upper_bound = discount_spot
    else:
        lower_bound = max(0.0, discount_strike - discount_spot)
        upper_bound = discount_strike
    if not lower_bound < market_price < upper_bound:
        raise ValueError("market price is outside the finite-volatility no-arbitrage interval")

    lo = lower_volatility
    hi = upper_volatility
    price_hi = black_scholes_price(
        option_right, spot, strike, years, risk_free_rate, hi, dividend_yield
    )
    if price_hi < market_price:
        raise ValueError("market price exceeds the configured volatility search range")
    for _ in range(max_iterations):
        mid = 0.5 * (lo + hi)
        model_price = black_scholes_price(
            option_right, spot, strike, years, risk_free_rate, mid, dividend_yield
        )
        if abs(model_price - market_price) <= tolerance:
            return mid
        if model_price < market_price:
            lo = mid
        else:
            hi = mid
        if hi - lo <= tolerance:
            return 0.5 * (lo + hi)
    raise ArithmeticError("implied volatility did not converge")
