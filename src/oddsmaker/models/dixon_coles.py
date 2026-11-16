"""Dixon-Coles models, fit per league with time-decay weights (via penaltyblog).

Two targets today:
  * ``goals`` - the classic model on full-time goals.
  * ``shots`` - a stand-in for xG while Understat is down. Each team's shots are turned into an
    expected-goals proxy (coefficients fit on the training window only), and the proxy is fed to
    penaltyblog as weighted pseudo-scorelines.
An xG version can reuse the pseudo-scoreline path (`fit_from_expected_goals`) once match_xg is
populated; it is deliberately not wired in yet (see docs/TODO.md).

No look-ahead: every fit takes a ``cutoff`` and uses only finished matches with
``kickoff_utc < cutoff``. Time-decay weights are measured back from the cutoff, never from the
latest match in the table.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from penaltyblog.models import DixonColesGoalModel, dixon_coles_weights
from scipy.optimize import nnls
from scipy.stats import poisson

MODEL_VERSIONS = {"goals": "dc-goals-v1", "shots": "dc-shots-v1"}

DEFAULT_XI = 0.0018  # per day; penaltyblog's default. Half-life about 385 days.
MAX_TRAIN_DAYS = 1461  # 4 years; older matches would carry weight < 0.08
MIN_TRAIN_MATCHES = 200
MAX_GOALS = 15  # scoreline grid 0..14, as in penaltyblog's predict()
PSEUDO_MAX_GOALS = 8
PSEUDO_MIN_PROB = 2e-3
NEW_TEAM_POOL = 3  # unseen teams get the mean of the N weakest active teams
ACTIVE_DAYS = 365


def training_window(
    matches: pd.DataFrame, cutoff: pd.Timestamp, max_days: int = MAX_TRAIN_DAYS
) -> pd.DataFrame:
    """Finished matches with kickoff strictly before ``cutoff`` (and within ``max_days``)."""
    k = matches["kickoff_utc"]
    mask = (
        (k < cutoff)
        & (k >= cutoff - pd.Timedelta(days=max_days))
        & matches["home_goals"].notna()
        & matches["away_goals"].notna()
    )
    return matches.loc[mask].sort_values("kickoff_utc")


def time_decay_weights(kickoffs: pd.Series, cutoff: pd.Timestamp, xi: float) -> np.ndarray:
    """exp(-xi * days before cutoff). The base date is the cutoff, not the newest match."""
    if len(kickoffs) and kickoffs.max() >= cutoff:
        raise ValueError("training match at or after the cutoff (look-ahead)")
    dates = [k.date() for k in kickoffs]
    return dixon_coles_weights(dates, xi=xi, base_date=cutoff.date())


def outcome_probs(lam_home: float, lam_away: float, rho: float) -> tuple[float, float, float]:
    """P(home), P(draw), P(away) from Dixon-Coles rates on a 0..MAX_GOALS-1 grid."""
    k = np.arange(MAX_GOALS)
    grid = np.outer(poisson.pmf(k, lam_home), poisson.pmf(k, lam_away))
    grid[0, 0] *= 1 - lam_home * lam_away * rho
    grid[0, 1] *= 1 + lam_home * rho
    grid[1, 0] *= 1 + lam_away * rho
    grid[1, 1] *= 1 - rho
    grid = np.clip(grid, 0.0, None)
    grid /= grid.sum()
    home = float(np.tril(grid, -1).sum())
    draw = float(np.trace(grid))
    return home, draw, 1.0 - home - draw


@dataclass(frozen=True)
class DixonColesFit:
    target: str
    cutoff: pd.Timestamp
    attack: dict[str, float]
    defence: dict[str, float]  # higher = concedes more
    home_adv: float
    rho: float
    new_team_attack: float
    new_team_defence: float
    n_matches: int
    converged: bool
    meta: dict = field(default_factory=dict)

    @property
    def model_version(self) -> str:
        return MODEL_VERSIONS[self.target]

    def knows(self, team: str) -> bool:
        return team in self.attack

    def rates(self, home: str, away: str) -> tuple[float, float]:
        ah = self.attack.get(home, self.new_team_attack)
        dh = self.defence.get(home, self.new_team_defence)
        aa = self.attack.get(away, self.new_team_attack)
        da = self.defence.get(away, self.new_team_defence)
        return float(np.exp(ah + da + self.home_adv)), float(np.exp(aa + dh))

    def predict(self, home: str, away: str) -> tuple[float, float, float]:
        lam_h, lam_a = self.rates(home, away)
        return outcome_probs(lam_h, lam_a, self.rho)


def _fit_penaltyblog(goals_h, goals_a, teams_h, teams_a, weights):
    model = DixonColesGoalModel(goals_h, goals_a, teams_h, teams_a, weights)
    model.fit()
    params = model.get_params()
    attack = {k[len("attack_"):]: float(v) for k, v in params.items() if k.startswith("attack_")}
    defence = {
        k[len("defence_"):]: float(v) for k, v in params.items() if k.startswith("defence_")
    }
    converged = bool(getattr(model._res, "success", True))
    return attack, defence, float(params["home_advantage"]), float(params["rho"]), converged


def _new_team_prior(train: pd.DataFrame, cutoff, attack, defence) -> tuple[float, float]:
    """Mean attack/defence of the weakest recently-active teams (a promoted-team prior)."""
    recent = train[train["kickoff_utc"] >= cutoff - pd.Timedelta(days=ACTIVE_DAYS)]
    active = sorted(set(recent["home_id"]) | set(recent["away_id"])) or sorted(attack)
    weakest = sorted(active, key=lambda t: attack[t] - defence[t])[:NEW_TEAM_POOL]
    return (
        float(np.mean([attack[t] for t in weakest])),
        float(np.mean([defence[t] for t in weakest])),
    )


def _build(target, train, cutoff, fitted, rho_override, meta) -> DixonColesFit:
    attack, defence, home_adv, rho, converged = fitted
    na, nd = _new_team_prior(train, cutoff, attack, defence)
    return DixonColesFit(
        target=target, cutoff=cutoff, attack=attack, defence=defence, home_adv=home_adv,
        rho=rho if rho_override is None else float(rho_override),
        new_team_attack=na, new_team_defence=nd, n_matches=len(train), converged=converged,
        meta=meta,
    )


def fit_goals(
    matches: pd.DataFrame, cutoff: pd.Timestamp, xi: float = DEFAULT_XI,
    max_days: int = MAX_TRAIN_DAYS,
) -> DixonColesFit:
    """Dixon-Coles on goals, using only matches that kicked off before ``cutoff``."""
    train = training_window(matches, cutoff, max_days)
    if len(train) < MIN_TRAIN_MATCHES:
        raise ValueError(f"only {len(train)} training matches before {cutoff}")
    w = time_decay_weights(train["kickoff_utc"], cutoff, xi)
    fitted = _fit_penaltyblog(
        train["home_goals"].astype(int).to_numpy(), train["away_goals"].astype(int).to_numpy(),
        train["home_id"].to_numpy(), train["away_id"].to_numpy(), w,
    )
    return _build("goals", train, cutoff, fitted, None, {"xi": xi})


def pseudo_scorelines(exp_home, exp_away):
    """Spread each match over integer scorelines with independent-Poisson weights.

    Returns (match_index, goals_home, goals_away, prob); probs sum to 1 per match. This lets
    penaltyblog's integer-goals likelihood consume non-integer expected goals.
    """
    k = np.arange(PSEUDO_MAX_GOALS + 1)
    ph = poisson.pmf(k[None, :], np.asarray(exp_home, dtype=float)[:, None])
    pa = poisson.pmf(k[None, :], np.asarray(exp_away, dtype=float)[:, None])
    joint = ph[:, :, None] * pa[:, None, :]
    joint[joint < PSEUDO_MIN_PROB] = 0.0
    joint /= joint.sum(axis=(1, 2), keepdims=True)
    idx, gh, ga = np.nonzero(joint)
    return idx, gh, ga, joint[idx, gh, ga]


def fit_from_expected_goals(
    target: str, train: pd.DataFrame, exp_home, exp_away,
    cutoff: pd.Timestamp, xi: float, rho: float | None, meta: dict,
) -> DixonColesFit:
    """Fit on per-match expected goals (shot proxy now, xG later). ``train`` is pre-filtered."""
    w = time_decay_weights(train["kickoff_utc"], cutoff, xi)
    idx, gh, ga, prob = pseudo_scorelines(exp_home, exp_away)
    fitted = _fit_penaltyblog(
        gh, ga, train["home_id"].to_numpy()[idx], train["away_id"].to_numpy()[idx], w[idx] * prob
    )
    return _build(target, train, cutoff, fitted, rho, meta)


def shot_proxy_coefs(train: pd.DataFrame) -> tuple[float, float]:
    """Goals per shot on target / per other shot, by non-negative least squares on ``train``."""
    sot = np.r_[train["home_sot"], train["away_sot"]].astype(float)
    shots = np.r_[train["home_shots"], train["away_shots"]].astype(float)
    goals = np.r_[train["home_goals"], train["away_goals"]].astype(float)
    off = np.clip(shots - sot, 0.0, None)  # two source rows have SOT > shots
    coef, _ = nnls(np.c_[sot, off], goals)
    return float(coef[0]), float(coef[1])


def shot_proxy(sot, shots, coefs: tuple[float, float]) -> np.ndarray:
    sot = np.asarray(sot, dtype=float)
    off = np.clip(np.asarray(shots, dtype=float) - sot, 0.0, None)
    return coefs[0] * sot + coefs[1] * off


def fit_shots(
    matches: pd.DataFrame, cutoff: pd.Timestamp, xi: float = DEFAULT_XI,
    max_days: int = MAX_TRAIN_DAYS, rho: float | None = None,
) -> DixonColesFit:
    """Dixon-Coles on a shots-based expected-goals proxy.

    Shots are post-match stats, so only matches before ``cutoff`` are used, and the shot-to-goal
    coefficients are fit on that same window. Pseudo-scorelines are independent by construction,
    so they carry no information about rho; pass the goals model's rho from the same window.
    """
    train = training_window(matches, cutoff, max_days)
    train = train.dropna(subset=["home_shots", "away_shots", "home_sot", "away_sot"])
    if len(train) < MIN_TRAIN_MATCHES:
        raise ValueError(f"only {len(train)} training matches with shots before {cutoff}")
    coefs = shot_proxy_coefs(train)
    exp_h = shot_proxy(train["home_sot"], train["home_shots"], coefs)
    exp_a = shot_proxy(train["away_sot"], train["away_shots"], coefs)
    meta = {"xi": xi, "goals_per_sot": coefs[0], "goals_per_other_shot": coefs[1]}
    return fit_from_expected_goals("shots", train, exp_h, exp_a, cutoff, xi, rho, meta)
