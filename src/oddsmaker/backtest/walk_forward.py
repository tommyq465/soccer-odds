"""Walk-forward backtest: before every round, refit on earlier matches only, then predict it.

Run: python -m oddsmaker.backtest.walk_forward [--leagues EPL ...] [--start-season 2021]
     [--workers 5] [--out data/backtest/predictions.csv] [--dry-run]

A "round" is a league's matches in one Fri-Mon or Tue-Thu window (the data has no matchday
number). The training cutoff for a round is 00:00 UTC on the date of its first kickoff, so no
match in a round, and nothing played on the round's first day, can inform its predictions.

This module reads only `matches`. Odds are never loaded here; the closing-line comparison happens
afterwards in backtest/report.py. It writes a CSV, not the database.
"""

from __future__ import annotations

import argparse
import logging
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text

from oddsmaker.config import DATA_DIR, LEAGUES, season_start_year
from oddsmaker.db.session import get_engine
from oddsmaker.models import dixon_coles as dc
from oddsmaker.models import elo

log = logging.getLogger(__name__)

DEFAULT_OUT = DATA_DIR / "backtest" / "predictions.csv"
DEFAULT_START_SEASON = "2021"
MODELS = ("dc_goals", "dc_shots", "elo")
MATCH_COLUMNS = (
    "id, league, season, kickoff_utc, home_id, away_id, home_goals, away_goals, "
    "home_shots, away_shots, home_sot, away_sot"
)


def load_matches(engine, league: str) -> pd.DataFrame:
    sql = text(f"SELECT {MATCH_COLUMNS} FROM matches WHERE league = :league ORDER BY kickoff_utc")
    with engine.connect() as conn:
        df = pd.read_sql(sql, conn, params={"league": league})
    df["kickoff_utc"] = pd.to_datetime(df["kickoff_utc"], utc=True)
    return df.rename(columns={"id": "match_id"})


def assign_rounds(matches: pd.DataFrame) -> pd.Series:
    """Round key per match: league + the Friday (Fri-Mon window) or Tuesday (Tue-Thu) anchor."""
    day = matches["kickoff_utc"].dt.normalize()
    wd = day.dt.day_of_week  # Mon = 0
    back = np.where(wd.isin([4, 5, 6, 0]), (wd - 4) % 7, wd - 1)
    anchor = day - pd.to_timedelta(back, unit="D")
    return matches["league"] + ":" + anchor.dt.strftime("%Y-%m-%d")


def predict_round(history: pd.DataFrame, fixtures: pd.DataFrame, cutoff: pd.Timestamp,
                  xi: float) -> list[dict]:
    """Fit all models on ``history`` rows before ``cutoff`` and predict ``fixtures``.

    Only team ids are read from ``fixtures``; results in it are never touched.
    """
    if fixtures["kickoff_utc"].min() < cutoff:
        raise ValueError("fixture kicks off before the training cutoff")
    goals_fit = dc.fit_goals(history, cutoff, xi=xi)
    shots_fit = dc.fit_shots(history, cutoff, xi=xi, rho=goals_fit.rho)
    elo_fit = elo.fit_elo(history, cutoff)
    fits = {"dc_goals": goals_fit, "dc_shots": shots_fit, "elo": elo_fit}
    rows = []
    for match_id, home, away in zip(fixtures["match_id"], fixtures["home_id"],
                                    fixtures["away_id"], strict=True):
        for name, fit in fits.items():
            p_h, p_d, p_a = fit.predict(home, away)
            rows.append({
                "match_id": int(match_id), "model": name, "model_version": fit.model_version,
                "train_cutoff": cutoff.isoformat(), "n_train": fit.n_matches,
                "new_team": not (fit.knows(home) and fit.knows(away)),
                "converged": getattr(fit, "converged", True),
                "goals_per_sot": shots_fit.meta["goals_per_sot"],
                "goals_per_other_shot": shots_fit.meta["goals_per_other_shot"],
                "p_home": p_h, "p_draw": p_d, "p_away": p_a,
            })
    return rows


def run_league(league: str, start_season: str = DEFAULT_START_SEASON,
               xi: float = dc.DEFAULT_XI, database_url: str | None = None,
               max_rounds: int | None = None) -> pd.DataFrame:
    matches = load_matches(get_engine(database_url), league)
    matches["round_id"] = assign_rounds(matches)
    start_year = season_start_year(start_season)
    target = matches[matches["season"].map(season_start_year) >= start_year]
    rows: list[dict] = []
    t0 = time.time()
    groups = list(target.groupby("round_id", sort=True))
    if max_rounds:
        groups = groups[:max_rounds]
    for round_id, fixtures in groups:
        cutoff = fixtures["kickoff_utc"].min().normalize()
        for row in predict_round(matches, fixtures, cutoff, xi):
            row["round_id"] = round_id
            rows.append(row)
    out = pd.DataFrame(rows).merge(
        matches[["match_id", "league", "season", "kickoff_utc", "home_id", "away_id"]],
        on="match_id",
    )
    log.info("%s: %d rounds, %d matches, %d prediction rows in %.0fs", league, len(groups),
             out["match_id"].nunique(), len(out), time.time() - t0)
    return out


def _run_league_args(args) -> pd.DataFrame:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    return run_league(*args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--leagues", nargs="+", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--start-season", default=DEFAULT_START_SEASON)
    parser.add_argument("--xi", type=float, default=dc.DEFAULT_XI)
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--max-rounds", type=int, default=None, help="per league (smoke runs)")
    parser.add_argument("--dry-run", action="store_true", help="run but write nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    jobs = [(lg, args.start_season, args.xi, args.database_url, args.max_rounds)
            for lg in args.leagues]
    if args.workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(args.workers, len(jobs))) as pool:
            frames = list(pool.map(_run_league_args, jobs))
    else:
        frames = [run_league(*job) for job in jobs]
    preds = pd.concat(frames, ignore_index=True).sort_values(["kickoff_utc", "match_id", "model"])
    log.info("total: %d prediction rows for %d matches", len(preds), preds["match_id"].nunique())
    if args.dry_run:
        log.info("dry run: nothing written")
        return 0
    # Append-only history: every run keeps its own stamped file; --out is a copy of the latest.
    created_at = datetime.now(UTC)
    preds["created_at"] = created_at.isoformat(timespec="seconds")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    stamped = args.out.with_name(f"{args.out.stem}_{created_at:%Y%m%dT%H%M%SZ}{args.out.suffix}")
    preds.to_csv(stamped, index=False)
    preds.to_csv(args.out, index=False)
    log.info("wrote %s and %s", stamped, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
