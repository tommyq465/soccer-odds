"""EV, Kelly staking, the model/sharp blend and the value-bet rule (CLAUDE.md conventions).

Deterministic numpy math; every function works on scalars or arrays.
"""

from __future__ import annotations

import numpy as np
from scipy.optimize import minimize_scalar

from oddsmaker.backtest.metrics import rps

DEFAULT_MIN_EV = 0.01  # rules v2 (2026-12-04); v1 was 0.03. config/pricing.yaml is authoritative
MAX_SHARP_GAP = 0.08  # |p_final - p_sharp| above this is "check news", not a bet
KELLY_MULTIPLIER = 0.25
MAX_STAKE = 0.02  # of bankroll

BET, CHECK_NEWS, NO_BET = "bet", "check_news", "no_bet"
_EPS = 1e-9


def expected_value(p, decimal):
    """EV per unit staked: p * decimal - 1."""
    out = np.asarray(p, dtype=float) * np.asarray(decimal, dtype=float) - 1.0
    return out if out.ndim else float(out)


def kelly_fraction(p, decimal):
    """Full Kelly = (b*p - (1-p)) / b with b = decimal - 1. Negative when the bet has no edge."""
    p = np.asarray(p, dtype=float)
    b = np.asarray(decimal, dtype=float) - 1.0
    if np.any(~(b > 0.0)):
        raise ValueError("decimal odds must be > 1")
    out = (b * p - (1.0 - p)) / b
    return out if out.ndim else float(out)


def stake_fraction(p, decimal, multiplier: float = KELLY_MULTIPLIER, cap: float = MAX_STAKE):
    """Stake as a fraction of bankroll: quarter Kelly, floored at 0 and capped at 2%."""
    out = np.clip(multiplier * np.asarray(kelly_fraction(p, decimal)), 0.0, cap)
    return out if out.ndim else float(out)


def blend(p_model, p_sharp, w: float) -> np.ndarray:
    """p_final = w * p_model + (1 - w) * p_sharp."""
    if not 0.0 <= w <= 1.0:
        raise ValueError("w must be in [0, 1]")
    return w * np.asarray(p_model, dtype=float) + (1.0 - w) * np.asarray(p_sharp, dtype=float)


def fit_blend_weight(p_model, p_sharp, y) -> float:
    """The w in [0, 1] that minimises mean RPS of the blend. Pass past seasons only."""
    p_model = np.asarray(p_model, dtype=float)
    p_sharp = np.asarray(p_sharp, dtype=float)
    res = minimize_scalar(lambda w: rps(blend(p_model, p_sharp, w), y).mean(),
                          bounds=(0.0, 1.0), method="bounded", options={"xatol": 1e-6})
    return float(res.x)


def classify_value(ev, p_final, p_sharp, min_ev: float = DEFAULT_MIN_EV,
                   max_gap: float = MAX_SHARP_GAP):
    """'bet' when EV >= min_ev and |p_final - p_sharp| <= max_gap; 'check_news' when the EV is
    there but the gap is larger; otherwise 'no_bet'. A missing sharp price is never a bet."""
    ev = np.asarray(ev, dtype=float)
    gap = np.abs(np.asarray(p_final, dtype=float) - np.asarray(p_sharp, dtype=float))
    has_ev = ev >= min_ev - _EPS  # tolerance so 0.50 vs 0.42 counts as a gap of exactly 0.08
    out = np.where(has_ev & (gap <= max_gap + _EPS), BET,
                   np.where(has_ev & (gap > max_gap + _EPS), CHECK_NEWS, NO_BET))
    return out if out.ndim else str(out)
