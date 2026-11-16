"""Closing-line benchmark for evaluation ONLY.

Closing odds must never reach a model or a blend. Nothing under oddsmaker.models or
oddsmaker.features may import this module; only the backtest report does.

Per match: devigged Pinnacle closing, falling back to devigged market-average closing
(Pinnacle closing ends in January 2026). Snapshots outside the validator's overround bounds are
excluded before devigging.
"""

from __future__ import annotations

import pandas as pd
from sqlalchemy import Engine, text

from oddsmaker.jobs.validate import DEFAULT_OVERROUND, OVERROUND_BOUNDS
from oddsmaker.pricing.devig import devig_multiplicative, overround

BENCHMARK_BOOKS = ("pinnacle", "market_avg")  # priority order


def load_closing_benchmark(engine: Engine) -> pd.DataFrame:
    """One row per match: match_id, bench_source, bench_h, bench_d, bench_a."""
    sql = text(
        "SELECT match_id, bookmaker, home, draw, away FROM odds_snapshots "
        "WHERE source = 'fdcouk' AND kind = 'closing' "
        "AND bookmaker IN ('pinnacle', 'market_avg') "
        "AND home > 1 AND draw > 1 AND away > 1"
    )
    with engine.connect() as conn:
        odds = pd.read_sql(sql, conn)
    if odds.empty:
        return pd.DataFrame(columns=["match_id", "bench_source", "bench_h", "bench_d", "bench_a"])
    prices = odds[["home", "draw", "away"]].to_numpy()
    odds["overround"] = overround(prices)
    lo = odds["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[0])
    hi = odds["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[1])
    ok = odds[(odds["overround"] >= lo) & (odds["overround"] <= hi)].copy()
    probs = devig_multiplicative(ok[["home", "draw", "away"]].to_numpy())
    ok["bench_h"], ok["bench_d"], ok["bench_a"] = probs[:, 0], probs[:, 1], probs[:, 2]
    ok["priority"] = ok["bookmaker"].map(BENCHMARK_BOOKS.index)
    best = ok.sort_values(["match_id", "priority"]).drop_duplicates("match_id")
    best = best.rename(columns={"bookmaker": "bench_source"})
    return best[["match_id", "bench_source", "bench_h", "bench_d", "bench_a"]].reset_index(
        drop=True
    )
