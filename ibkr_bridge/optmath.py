"""Black-Scholes for one option: price, delta, and the volatility behind a quoted price. No rates, no dividends."""
from __future__ import annotations

import math


def _n(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _d1(S, K, T, iv) -> float:
    return (math.log(S / K) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))


def bs(S, K, T, iv, right) -> float:
    if T <= 0 or iv <= 0:
        return max(0.0, (S - K) if right == "C" else (K - S))
    d1 = _d1(S, K, T, iv)
    d2 = d1 - iv * math.sqrt(T)
    return S * _n(d1) - K * _n(d2) if right == "C" else K * _n(-d2) - S * _n(-d1)


def delta(S, K, T, iv, right) -> float:
    if T <= 0 or iv <= 0:
        return 0.0
    return _n(_d1(S, K, T, iv)) - (0 if right == "C" else 1)


def solve_iv(price, S, K, T, right) -> float | None:
    """None when the price holds no time value."""
    if price <= max(0.0, (S - K) if right == "C" else (K - S)) + 1e-6:
        return None
    lo, hi = 0.01, 4.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if bs(S, K, T, mid, right) > price else (mid, hi)
    return (lo + hi) / 2
