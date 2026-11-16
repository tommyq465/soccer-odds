"""A simple per-league Elo baseline with an ordered-logit map to home/draw/away.

Ratings are as-of snapshots: `fit_elo` replays only finished matches with
``kickoff_utc < cutoff`` and the outcome map is fit on those same matches' pre-match rating gaps.
clubelo.com is not used (no network needed); it remains an optional comparison.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import expit

MODEL_VERSION = "elo-v1"

K_FACTOR = 20.0
HOME_ADV = 60.0  # Elo points, used in the rating update only
INIT_RATING = 1500.0
NEW_TEAM_POOL = 3
ACTIVE_DAYS = 365
MIN_MAP_MATCHES = 200


def _mov_multiplier(goal_diff: int) -> float:
    """World-Football-Elo style margin-of-victory multiplier."""
    gd = abs(goal_diff)
    if gd <= 1:
        return 1.0
    if gd == 2:
        return 1.5
    return (11.0 + gd) / 8.0


def _newcomer_rating(ratings: dict[str, float], last_played: dict, now) -> float:
    active = [r for t, r in ratings.items() if (now - last_played[t]).days <= ACTIVE_DAYS]
    if len(active) < NEW_TEAM_POOL:
        return INIT_RATING
    return float(np.mean(sorted(active)[:NEW_TEAM_POOL]))


def replay(train: pd.DataFrame):
    """Run Elo over ``train`` in kickoff order.

    Returns (ratings, last_played, pre-match rating gap home-away per match, outcome 0/1/2).
    Teams in the first season start at 1500; later newcomers (promoted sides) start at the mean
    of the three lowest active ratings.
    """
    train = train.sort_values("kickoff_utc")
    ratings: dict[str, float] = {}
    last_played: dict = {}
    first_season = train["season"].iloc[0] if len(train) else None
    gaps = np.empty(len(train))
    outcomes = np.empty(len(train), dtype=int)
    rows = zip(train["kickoff_utc"], train["season"], train["home_id"], train["away_id"],
               train["home_goals"], train["away_goals"], strict=True)
    for i, (ko, season, home, away, hg, ag) in enumerate(rows):
        for team in (home, away):
            if team not in ratings:
                ratings[team] = (INIT_RATING if season == first_season
                                 else _newcomer_rating(ratings, last_played, ko))
                last_played[team] = ko
        gap = ratings[home] - ratings[away]
        gaps[i] = gap
        gd = int(hg) - int(ag)
        outcomes[i] = 0 if gd > 0 else (1 if gd == 0 else 2)
        expected = 1.0 / (1.0 + 10 ** (-(gap + HOME_ADV) / 400.0))
        score = 1.0 if gd > 0 else (0.5 if gd == 0 else 0.0)
        delta = K_FACTOR * _mov_multiplier(gd) * (score - expected)
        ratings[home] += delta
        ratings[away] -= delta
        last_played[home] = last_played[away] = ko
    return ratings, last_played, gaps, outcomes


def _ordered_probs(gap, slope, c1, c2) -> np.ndarray:
    """Columns: P(home), P(draw), P(away). c1 < c2 are cutpoints on the latent scale."""
    x = slope * np.asarray(gap, dtype=float) / 400.0
    p_away = expit(c1 - x)
    p_not_home = expit(c2 - x)
    return np.column_stack([1.0 - p_not_home, p_not_home - p_away, p_away])


def fit_outcome_map(gaps: np.ndarray, outcomes: np.ndarray) -> tuple[float, float, float]:
    """Maximum-likelihood ordered logit: (slope, c1, c2)."""

    def nll(theta):
        slope, c1, log_width = theta
        p = _ordered_probs(gaps, slope, c1, c1 + np.exp(log_width))
        return -np.log(np.clip(p[np.arange(len(outcomes)), outcomes], 1e-12, None)).sum()

    res = minimize(nll, x0=np.array([2.0, -1.0, 0.2]), method="BFGS")
    slope, c1, log_width = res.x
    return float(slope), float(c1), float(c1 + np.exp(log_width))


@dataclass(frozen=True)
class EloFit:
    cutoff: pd.Timestamp
    ratings: dict[str, float]
    new_team_rating: float
    slope: float
    c1: float
    c2: float
    n_matches: int

    model_version = MODEL_VERSION

    def knows(self, team: str) -> bool:
        return team in self.ratings

    def predict(self, home: str, away: str) -> tuple[float, float, float]:
        gap = (self.ratings.get(home, self.new_team_rating)
               - self.ratings.get(away, self.new_team_rating))
        p = _ordered_probs([gap], self.slope, self.c1, self.c2)[0]
        return float(p[0]), float(p[1]), float(p[2])


def fit_elo(matches: pd.DataFrame, cutoff: pd.Timestamp) -> EloFit:
    """Ratings and outcome map as of ``cutoff`` (only matches with kickoff before it)."""
    train = matches[(matches["kickoff_utc"] < cutoff) & matches["home_goals"].notna()
                    & matches["away_goals"].notna()].sort_values("kickoff_utc")
    ratings, last_played, gaps, outcomes = replay(train)
    # The first season is rating burn-in (everyone starts at 1500): keep it out of the map fit.
    settled = (train["season"] != train["season"].iloc[0]).to_numpy()
    if settled.sum() < MIN_MAP_MATCHES:
        raise ValueError(f"only {int(settled.sum())} settled matches before {cutoff}")
    slope, c1, c2 = fit_outcome_map(gaps[settled], outcomes[settled])
    return EloFit(cutoff, ratings, _newcomer_rating(ratings, last_played, cutoff),
                  slope, c1, c2, len(train))
