"""Refit the live models after a round, and record what they were trained on.

Run: python -m oddsmaker.jobs.refit [--dry-run]

What "refit" means under the pricing freeze (docs/TODO.md, 2026-11-16):
- The component models in config/pricing.yaml `p_model` (Elo and Dixon-Coles goals) are fit per
  league on finished matches that kicked off before now: the walk-forward rule, no look-ahead.
  This job fits them once the round's results are in and records, per league, the model
  versions, the number of training matches and the latest match included (job_state key
  `model_fit:<league>`), so the logs show last weekend's games were picked up.
  price_upcoming fits the same models again on every run (about 0.3 s per league), so prices
  never depend on this job having run.
- The blend weight w and MIN_EV are NOT refit here. They are fit only on the training seasons in
  config/pricing.yaml (`train_seasons`, 2020/21-2023/24) with the frozen procedure
  (backtest/pricing_backtest.py). Those seasons do not change, so the result cannot change
  unless p_model changes (e.g. the xG model); that rerun is manual (it needs the walk-forward
  backtest file) and is never driven by live results.
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime

import pandas as pd

from oddsmaker.backtest.walk_forward import load_matches
from oddsmaker.config import LEAGUES
from oddsmaker.features.live import MODEL_COMPONENTS
from oddsmaker.models import dixon_coles as dc
from oddsmaker.models import elo
from oddsmaker.pricing.params import load_pricing_params

log = logging.getLogger(__name__)


def fit_league(engine, league: str, cutoff: pd.Timestamp, p_model: str) -> dict:
    history = load_matches(engine, league)
    finished = history[(history["kickoff_utc"] < cutoff) & history["home_goals"].notna()]
    components = MODEL_COMPONENTS[p_model]
    versions, n_train = {}, 0
    if "elo" in components:
        f = elo.fit_elo(history, cutoff)
        versions["elo"], n_train = f.model_version, max(n_train, f.n_matches)
    if "dc_goals" in components:
        f = dc.fit_goals(history, cutoff)
        versions["dc_goals"], n_train = f.model_version, max(n_train, f.n_matches)
    latest = finished["kickoff_utc"].max()
    return {"versions": versions, "n_train": int(n_train),
            "latest_match": None if pd.isna(latest) else latest.isoformat(),
            "fitted_at": cutoff.isoformat(), "p_model": p_model}


def run(dry_run: bool = False, engine=None, now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine
    from oddsmaker.db.state import DbState

    now = now or datetime.now(UTC)
    engine = engine or get_engine()
    create_all(engine)
    params = load_pricing_params()
    state = DbState(engine)
    out = {}
    for lg in LEAGUES:
        fit = fit_league(engine, lg, pd.Timestamp(now), params.p_model)
        out[lg] = fit
        log.info("%s: %s on %d matches through %s", lg, fit["versions"], fit["n_train"],
                 fit["latest_match"])
        if not dry_run:
            state.set(f"model_fit:{lg}", fit, now)
    print(f"{'[dry-run] ' if dry_run else ''}refit: "
          + ", ".join(f"{lg} n={f['n_train']} through {(f['latest_match'] or '-')[:10]}"
                      for lg, f in out.items())
          + f" (w={params.w}, min_ev={params.min_ev}: frozen, fit on {params.train_seasons})")
    return out


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Refit live models; record their training data.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(args.dry_run)


if __name__ == "__main__":
    main()
