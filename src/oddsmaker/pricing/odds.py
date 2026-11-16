"""Odds conversions and fair odds. Decimal odds are the stored format; American is display only.

Deterministic numpy math; every function works on scalars or arrays.
"""

from __future__ import annotations

import numpy as np


def american_to_decimal(american):
    """+115 -> 2.15, -150 -> 1.6667. American odds are never between -100 and +100."""
    a = np.asarray(american, dtype=float)
    if np.any(~(np.abs(a) >= 100.0)):
        raise ValueError("American odds must be <= -100 or >= +100")
    out = np.where(a > 0, 1.0 + a / 100.0, 1.0 + 100.0 / np.abs(a))
    return out if out.ndim else float(out)


def decimal_to_american(decimal):
    """2.15 -> +115, 1.6667 -> -150. Even money (2.0) is +100."""
    d = np.asarray(decimal, dtype=float)
    if np.any(~(d > 1.0)):
        raise ValueError("decimal odds must be > 1")
    out = np.where(d >= 2.0, (d - 1.0) * 100.0, -100.0 / (d - 1.0))
    return out if out.ndim else float(out)


def _check_prob(p) -> np.ndarray:
    p = np.asarray(p, dtype=float)
    if np.any(~((p > 0.0) & (p < 1.0))):
        raise ValueError("probability must be strictly between 0 and 1")
    return p


def fair_decimal(p):
    """Fair (zero-margin) decimal odds for probability p."""
    out = 1.0 / _check_prob(p)
    return out if out.ndim else float(out)


def fair_american(p):
    """Fair American odds: -100*p/(1-p) if p >= 0.5, otherwise +100*(1-p)/p."""
    p = _check_prob(p)
    out = np.where(p >= 0.5, -100.0 * p / (1.0 - p), 100.0 * (1.0 - p) / p)
    return out if out.ndim else float(out)


def format_american(american: float) -> str:
    """Rounded display string with an explicit sign: 108.3 -> '+108', -150.2 -> '-150'."""
    n = int(round(float(american)))
    if -100 < n < 100:  # rounding can land inside the gap only at the +/-100 boundary
        n = 100 if n >= 0 else -100
    return f"+{n}" if n > 0 else str(n)
