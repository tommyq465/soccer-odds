"""Scoring rules for 3-way probabilities. Outcome index: 0 = home, 1 = draw, 2 = away.

All functions return per-match arrays (take the mean for a score), except calibration helpers.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def outcome_index(home_goals, away_goals) -> np.ndarray:
    gd = np.asarray(home_goals, dtype=int) - np.asarray(away_goals, dtype=int)
    return np.where(gd > 0, 0, np.where(gd == 0, 1, 2))


def _onehot(y) -> np.ndarray:
    return np.eye(3)[np.asarray(y, dtype=int)]


def rps(p, y) -> np.ndarray:
    """Ranked probability score for ordered outcomes home < draw < away (lower is better)."""
    diff = np.cumsum(np.asarray(p, dtype=float), axis=1) - np.cumsum(_onehot(y), axis=1)
    return 0.5 * (diff[:, :2] ** 2).sum(axis=1)


def log_loss(p, y) -> np.ndarray:
    p = np.asarray(p, dtype=float)
    return -np.log(np.clip(p[np.arange(len(p)), np.asarray(y, dtype=int)], 1e-12, None))


def brier(p, y) -> np.ndarray:
    """Multi-class Brier: squared error summed over the three outcomes (range 0-2)."""
    return ((np.asarray(p, dtype=float) - _onehot(y)) ** 2).sum(axis=1)


def calibration_table(p, y, n_bins: int = 10) -> pd.DataFrame:
    """Pool all three outcomes' probabilities into equal-width bins.

    Columns: bin_lo, bin_hi, n, mean_pred, observed.
    """
    probs = np.asarray(p, dtype=float).ravel()
    hits = _onehot(y).ravel()
    bins = np.minimum((probs * n_bins).astype(int), n_bins - 1)
    rows = []
    for b in range(n_bins):
        m = bins == b
        n = int(m.sum())
        rows.append({
            "bin_lo": b / n_bins, "bin_hi": (b + 1) / n_bins, "n": n,
            "mean_pred": float(probs[m].mean()) if n else np.nan,
            "observed": float(hits[m].mean()) if n else np.nan,
        })
    return pd.DataFrame(rows)


def expected_calibration_error(table: pd.DataFrame) -> float:
    t = table[table["n"] > 0]
    return float((t["n"] * (t["mean_pred"] - t["observed"]).abs()).sum() / t["n"].sum())


def paired_bootstrap_ci(
    diff: np.ndarray, n_boot: int = 2000, seed: int = 0, alpha: float = 0.05
) -> tuple[float, float]:
    """Percentile CI for the mean of per-match score differences (resampling matches)."""
    diff = np.asarray(diff, dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(diff), size=(n_boot, len(diff)))
    means = diff[idx].mean(axis=1)
    lo, hi = np.quantile(means, [alpha / 2, 1 - alpha / 2])
    return float(lo), float(hi)
