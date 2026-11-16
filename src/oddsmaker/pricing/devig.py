"""Implied probabilities and devigging for decimal odds.

Deterministic numpy math. Shin is the project default; multiplicative is the option.
"""

from __future__ import annotations

import numpy as np

DEVIG_METHODS = ("multiplicative", "shin")
DEFAULT_DEVIG = "shin"


def implied_probs(odds) -> np.ndarray:
    """1/decimal, elementwise. Odds must be > 1."""
    odds = np.asarray(odds, dtype=float)
    if np.any(~(odds > 1.0)):
        raise ValueError("decimal odds must be > 1")
    return 1.0 / odds


def overround(odds) -> np.ndarray:
    """Sum of implied probabilities over the last axis (1.0 = no margin)."""
    return implied_probs(odds).sum(axis=-1)


def devig_multiplicative(odds) -> np.ndarray:
    """Scale implied probabilities so each row sums to 1. Shape (..., n) in, same out."""
    p = implied_probs(odds)
    return p / p.sum(axis=-1, keepdims=True)


def _shin_probs(pi: np.ndarray, booksum: np.ndarray, z: np.ndarray) -> np.ndarray:
    return (np.sqrt(z**2 + 4.0 * (1.0 - z) * pi**2 / booksum) - z) / (2.0 * (1.0 - z))


def shin_z(odds, n_iter: int = 60) -> np.ndarray:
    """Shin's z (the implied share of insider money) per row; 0 where there is no margin."""
    pi = implied_probs(odds)
    booksum = pi.sum(axis=-1, keepdims=True)
    # The sum of Shin probabilities falls from sqrt(booksum) at z = 0 to below 1 as z -> 1,
    # so a row with a margin has exactly one root. Bisect all rows at once.
    lo = np.zeros_like(booksum)
    hi = np.full_like(booksum, 1.0 - 1e-9)
    for _ in range(n_iter):
        mid = 0.5 * (lo + hi)
        too_big = _shin_probs(pi, booksum, mid).sum(axis=-1, keepdims=True) > 1.0
        lo = np.where(too_big, mid, lo)
        hi = np.where(too_big, hi, mid)
    z = 0.5 * (lo + hi)
    return np.where(booksum > 1.0, z, 0.0)[..., 0]


def devig_shin(odds) -> np.ndarray:
    """Shin (1993) devig: removes more margin from longshots than from favourites.

    p_i = (sqrt(z^2 + 4(1-z) * pi_i^2 / B) - z) / (2(1-z)), with pi = 1/odds, B = sum(pi) and
    z chosen so the p_i sum to 1. Rows without a margin (B <= 1, e.g. best-price composites)
    have no Shin solution and fall back to multiplicative.
    """
    pi = implied_probs(odds)
    booksum = pi.sum(axis=-1, keepdims=True)
    z = shin_z(odds)[..., None]
    p = _shin_probs(pi, booksum, z)
    p = p / p.sum(axis=-1, keepdims=True)  # removes the bisection residual (~1e-15)
    return np.where(booksum > 1.0, p, pi / booksum)


def devig(odds, method: str = DEFAULT_DEVIG) -> np.ndarray:
    if method == "multiplicative":
        return devig_multiplicative(odds)
    if method == "shin":
        return devig_shin(odds)
    raise ValueError(f"unknown devig method {method!r}; use one of {DEVIG_METHODS}")
