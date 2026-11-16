"""Implied probabilities and devigging for 3-way decimal odds.

Deterministic numpy math. Phase 3 adds Shin; multiplicative is the project default.
"""

from __future__ import annotations

import numpy as np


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
    """Scale implied probabilities so each row sums to 1. Shape (..., 3) in, same out."""
    p = implied_probs(odds)
    return p / p.sum(axis=-1, keepdims=True)
