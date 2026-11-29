"""Pre-kickoff model inputs for live pricing.

No look-ahead: everything here is computed from rows that exist before ``cutoff`` (the moment the
pricing job runs, which is before every fixture it prices):
- model fits use only finished matches with kickoff_utc < cutoff (enforced again inside
  dixon_coles.training_window and elo.fit_elo);
- odds use only snapshots with taken_at < cutoff and taken_at < kickoff, and never kind='closing'.
Closing lines are for CLV only and are not read here.

Injuries and lineups are not model inputs yet (the Phase 5 team-news agent adds a capped
expected-goals adjustment).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from sqlalchemy import Engine, text

from oddsmaker.backtest.walk_forward import load_matches
from oddsmaker.ingest.common import PRICEABLE_STATUS
from oddsmaker.jobs.validate import DEFAULT_OVERROUND, OVERROUND_BOUNDS
from oddsmaker.models import dixon_coles as dc
from oddsmaker.models import elo
from oddsmaker.pricing.devig import devig, overround

SIDES = ("home", "draw", "away")
# Component models per p_model choice in config/pricing.yaml (same as the pricing backtest).
MODEL_COMPONENTS = {"elo": ("elo",), "elo_dc_avg": ("elo", "dc_goals")}


@dataclass(frozen=True)
class ModelOutput:
    probs: dict[int, tuple[float, float, float]]  # match_id -> (p_h, p_d, p_a)
    versions: dict[str, str]  # component -> model_version
    n_train: int
    # match_id -> component ("elo", "dc_goals") -> (p_h, p_d, p_a): the parts averaged into
    # probs, stored for display only
    parts: dict[int, dict[str, tuple[float, float, float]]] = field(default_factory=dict)


def upcoming_fixtures(matches: pd.DataFrame, cutoff: pd.Timestamp,
                      horizon: pd.Timedelta) -> pd.DataFrame:
    """Scheduled matches kicking off in (cutoff, cutoff + horizon]."""
    k = matches["kickoff_utc"]
    mask = (k > cutoff) & (k <= cutoff + horizon) & matches["home_goals"].isna()
    if "status" in matches:  # postponed / cancelled / live rows are never priced
        mask &= matches["status"] == PRICEABLE_STATUS
    return matches[mask].copy()


def model_probabilities(history: pd.DataFrame, fixtures: pd.DataFrame, cutoff: pd.Timestamp,
                        p_model: str, xi: float = dc.DEFAULT_XI) -> ModelOutput:
    """Fit the component models on matches before ``cutoff`` and average their 1X2 probabilities.

    Only team ids are read from ``fixtures``.
    """
    if len(fixtures) and fixtures["kickoff_utc"].min() <= cutoff:
        raise ValueError("fixture kicks off at or before the cutoff")
    components = MODEL_COMPONENTS[p_model]
    fits = {}
    if "elo" in components:
        fits["elo"] = elo.fit_elo(history, cutoff)
    if "dc_goals" in components:
        fits["dc_goals"] = dc.fit_goals(history, cutoff, xi=xi)
    probs, by_part = {}, {}
    for mid, home, away in zip(fixtures["match_id"], fixtures["home_id"], fixtures["away_id"],
                               strict=True):
        parts = np.array([fits[c].predict(home, away) for c in components])
        p = parts.mean(axis=0)
        probs[int(mid)] = (float(p[0]), float(p[1]), float(p[2]))
        by_part[int(mid)] = {c: (float(q[0]), float(q[1]), float(q[2]))
                             for c, q in zip(components, parts, strict=True)}
    return ModelOutput(probs, {c: fits[c].model_version for c in components},
                       max(f.n_matches for f in fits.values()), by_part)


def league_model_probabilities(engine: Engine, league: str, cutoff: pd.Timestamp,
                               horizon: pd.Timedelta, p_model: str) -> ModelOutput:
    matches = load_matches(engine, league)
    with engine.connect() as conn:
        status = pd.read_sql(text("SELECT id AS match_id, status FROM matches WHERE league = :lg"),
                             conn, params={"lg": league})
    matches = matches.merge(status, on="match_id", how="left")
    fixtures = upcoming_fixtures(matches, cutoff, horizon)
    if fixtures.empty:
        return ModelOutput({}, {}, 0)
    return model_probabilities(matches, fixtures, cutoff, p_model)


def load_live_snapshots(engine: Engine, match_ids: list[int], cutoff: pd.Timestamp,
                        sources: tuple[str, ...] = ("odds_api", "kalshi")) -> pd.DataFrame:
    """Live pre-kickoff snapshots (opening / pre_close) taken before ``cutoff`` and kickoff,
    inside the validator's per-book overround bounds."""
    if not match_ids:
        return pd.DataFrame(columns=["match_id", "source", "bookmaker", "taken_at", *SIDES])
    ids = ",".join(str(int(i)) for i in match_ids)
    src = ",".join(f"'{s}'" for s in sources)
    sql = text(
        "SELECT o.match_id, o.source, o.bookmaker, o.kind, o.taken_at, o.home, o.draw, o.away, "
        "o.spread_home, o.spread_draw, o.spread_away, m.kickoff_utc "
        "FROM odds_snapshots o JOIN matches m ON m.id = o.match_id "
        f"WHERE o.match_id IN ({ids}) AND o.source IN ({src}) "
        "AND o.kind IN ('opening', 'pre_close') AND o.home > 1 AND o.draw > 1 AND o.away > 1")
    with engine.connect() as conn:
        df = pd.read_sql(sql, conn)
    if df.empty:
        return df
    df["taken_at"] = pd.to_datetime(df["taken_at"], utc=True)
    df["kickoff_utc"] = pd.to_datetime(df["kickoff_utc"], utc=True)
    df = df[(df["taken_at"] < cutoff) & (df["taken_at"] < df["kickoff_utc"])]
    ovr = overround(df[list(SIDES)].to_numpy())
    lo = df["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[0])
    hi = df["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[1])
    return df[(ovr >= lo) & (ovr <= hi)].drop(columns="kickoff_utc").reset_index(drop=True)


def latest_per_book(snaps: pd.DataFrame) -> pd.DataFrame:
    return (snaps.sort_values("taken_at")
            .drop_duplicates(["match_id", "source", "bookmaker"], keep="last")
            .reset_index(drop=True))


def sharp_probabilities(snaps: pd.DataFrame, method: str,
                        order: tuple[tuple[str, str], ...]) -> pd.DataFrame:
    """Devigged sharp price per match from the first available (source, bookmaker) in ``order``.

    Columns: match_id, sharp_source, sharp_taken_at, ps_h, ps_d, ps_a.
    """
    latest = latest_per_book(snaps)
    rows = []
    for mid, g in latest.groupby("match_id"):
        for source, book in order:
            hit = g[(g["source"] == source) & (g["bookmaker"] == book)]
            if len(hit):
                r = hit.iloc[0]
                p = devig(np.array([[r["home"], r["draw"], r["away"]]], dtype=float), method)[0]
                rows.append({"match_id": int(mid), "sharp_source": f"{source}:{book}",
                             "sharp_taken_at": r["taken_at"],
                             "ps_h": p[0], "ps_d": p[1], "ps_a": p[2]})
                break
    return pd.DataFrame(rows, columns=["match_id", "sharp_source", "sharp_taken_at",
                                       "ps_h", "ps_d", "ps_a"])


def best_prices(snaps: pd.DataFrame, books: tuple[str, ...], source: str = "odds_api"
                ) -> pd.DataFrame:
    """Best available price per match and outcome among ``books``, from each match's most recent
    pull only (an older price may no longer be on offer).

    Columns: match_id, price_h/d/a, book_h/d/a, taken_h/d/a (when that book price was taken),
    prices_taken_at.
    """
    s = snaps[(snaps["source"] == source) & snaps["bookmaker"].isin(books)]
    if s.empty:
        return pd.DataFrame(columns=["match_id", "price_h", "price_d", "price_a",
                                     "book_h", "book_d", "book_a", "taken_h", "taken_d",
                                     "taken_a", "prices_taken_at"])
    last_pull = s.groupby("match_id")["taken_at"].transform("max")
    s = s[s["taken_at"] == last_pull]
    rows = []
    for mid, g in s.groupby("match_id"):
        row = {"match_id": int(mid), "prices_taken_at": g["taken_at"].iloc[0]}
        for side, o in zip(SIDES, "hda", strict=True):
            i = g[side].idxmax()
            row[f"price_{o}"], row[f"book_{o}"] = float(g.at[i, side]), g.at[i, "bookmaker"]
            row[f"taken_{o}"] = g.at[i, "taken_at"]
        rows.append(row)
    return pd.DataFrame(rows)


# --- value-bet decisions: a sharp price must be as fresh as the book price it judges ----------
# User decision 2026-11-19 (reports/pricing_notes.md, exception to the freeze): a sharp price may
# judge a book price only if it was taken within 2 h of that book price; otherwise a Kalshi
# midpoint within 2 h with every spread <= 6 cents; otherwise no pick for that outcome.
# Display (fair odds) keeps the latest sharp price and stores its age instead.
DECISION_MAX_AGE = pd.Timedelta(hours=2)
DECISION_MAX_SPREAD = 0.06
SPREADS = ("spread_home", "spread_draw", "spread_away")


@dataclass(frozen=True)
class DecisionSharp:
    source: str
    taken_at: pd.Timestamp
    probs: tuple[float, float, float]


def decision_sharp(snaps: pd.DataFrame, match_id: int, book_taken_at: pd.Timestamp,
                   method: str, order: tuple[tuple[str, str], ...],
                   max_age: pd.Timedelta = DECISION_MAX_AGE,
                   max_spread: float = DECISION_MAX_SPREAD) -> DecisionSharp | None:
    """The sharp price allowed to judge a book price taken at ``book_taken_at``.

    Tries ``order`` (Pinnacle, then Kalshi); within a source, the snapshot closest in time to
    the book price, if within ``max_age``. Kalshi rows also need every spread <= ``max_spread``
    (a missing spread counts as too wide). Returns None when nothing qualifies.
    """
    if snaps.empty or pd.isna(book_taken_at):
        return None
    g = snaps[snaps["match_id"] == match_id]
    for source, book in order:
        c = g[(g["source"] == source) & (g["bookmaker"] == book)].copy()
        if source == "kalshi" and len(c):
            sp = c.reindex(columns=list(SPREADS)).astype(float)
            c = c[(sp <= max_spread + 1e-9).all(axis=1)]
        if c.empty:
            continue
        c["gap"] = (c["taken_at"] - book_taken_at).abs()
        c = c[c["gap"] <= max_age]
        if c.empty:
            continue
        r = c.sort_values(["gap", "taken_at"], ascending=[True, False]).iloc[0]
        p = devig(np.array([[r["home"], r["draw"], r["away"]]], dtype=float), method)[0]
        return DecisionSharp(f"{source}:{book}", r["taken_at"], (float(p[0]), float(p[1]),
                                                                  float(p[2])))
    return None
