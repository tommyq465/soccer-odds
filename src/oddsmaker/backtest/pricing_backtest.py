"""Phase 3 pricing backtest: fit the blend weight and MIN_EV on past seasons, then bet later ones.

Run: python -m oddsmaker.backtest.pricing_backtest [--devig multiplicative|shin] [--dry-run]

Timeline of what each number is allowed to see:
- p_model comes from the walk-forward predictions CSV (each fit only on earlier matches).
- p_sharp and every bet price are kind='pre_close' odds. Closing odds are loaded by
  ``load_closing_for_evaluation`` only, after the bets are fixed, to compute CLV.
- The choice of p_model, the blend weight w and MIN_EV are fit on TRAIN_SEASONS and frozen
  before any TEST season is touched.

p_sharp is devigged Pinnacle, then the Betfair Exchange, then the market average (history has no
Kalshi prices; the exchange is its closest stand-in). Writes reports/pricing.md, a bet log under
data/backtest/ and the fitted parameters to config/pricing.yaml.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from sqlalchemy import Engine, text

from oddsmaker.backtest.metrics import outcome_index, rps
from oddsmaker.config import DATA_DIR, REPO_ROOT, season_start_year
from oddsmaker.db.session import get_engine
from oddsmaker.jobs.validate import DEFAULT_OVERROUND, OVERROUND_BOUNDS
from oddsmaker.pricing.devig import DEFAULT_DEVIG, devig, overround
from oddsmaker.pricing.odds import fair_american, format_american
from oddsmaker.pricing.value import (
    BET,
    CHECK_NEWS,
    MAX_SHARP_GAP,
    blend,
    classify_value,
    expected_value,
    fit_blend_weight,
    kelly_fraction,
    stake_fraction,
)

log = logging.getLogger(__name__)

PREDICTIONS_CSV = DATA_DIR / "backtest" / "predictions.csv"
BETS_CSV = DATA_DIR / "backtest" / "pricing_bets.csv"
REPORT_MD = REPO_ROOT / "reports" / "pricing.md"
NOTES_MD = REPO_ROOT / "reports" / "pricing_notes.md"  # hand-written reading + audit outcome
PARAMS_YAML = REPO_ROOT / "config" / "pricing.yaml"

TRAIN_SEASONS = ("2021", "2122", "2223", "2324")
FIRST_TEST_YEAR = 2024
SHARP_BOOKS = ("pinnacle", "betfair_exchange", "market_avg")  # priority order
# Where a bet is placed. market_max is the best price across football-data.co.uk's books.
PRICE_BOOKS = ("market_max", "bet365")
PRIMARY_PRICE_BOOK = "market_max"
MIN_EV_GRID = tuple(round(0.005 * i, 3) for i in range(0, 21))  # 0% .. 10%
MIN_TRAIN_BETS = 200
PRICE_BANDS = (1.0, 2.0, 3.0, 5.0, 10.0, 1000.0)
PRICE_BAND_LABELS = ("Up to 2.00", "2.00–3.00", "3.00–5.00", "5.00–10.00", "Above 10.00")
SENSITIVITY_GRID = (0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.08, 0.10)
OUTCOMES = ("H", "D", "A")
SIDES = ("home", "draw", "away")
MODEL_CANDIDATES = {"elo": ("elo",), "elo_dc_avg": ("elo", "dc_goals")}
BLEND_VERSION = "blend-v1"
N_BOOT = 5000
W_CURVE = (0.0, 0.05, 0.1, 0.2, 0.5, 1.0)


@dataclass(frozen=True)
class FittedParams:
    p_model: str
    w: float
    min_ev: float
    max_gap: float
    devig: str
    train_seasons: tuple[str, ...]
    price_book: str


# --- loading ----------------------------------------------------------------------------------


def _load_snapshots(engine: Engine, kind: str) -> pd.DataFrame:
    """fdcouk snapshots of one kind, inside the validator's overround bounds, one per book."""
    sql = text(
        "SELECT match_id, bookmaker, taken_at, home, draw, away FROM odds_snapshots "
        "WHERE source = 'fdcouk' AND kind = :kind AND home > 1 AND draw > 1 AND away > 1"
    )
    with engine.connect() as conn:
        odds = pd.read_sql(sql, conn, params={"kind": kind})
    if odds.empty:
        return odds.drop(columns="taken_at")
    odds["overround"] = overround(odds[list(SIDES)].to_numpy())
    lo = odds["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[0])
    hi = odds["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[1])
    odds = odds[(odds["overround"] >= lo) & (odds["overround"] <= hi)]
    odds = odds.sort_values("taken_at").drop_duplicates(["match_id", "bookmaker"], keep="last")
    return odds.drop(columns=["taken_at", "overround"]).reset_index(drop=True)


def load_pre_close(engine: Engine) -> pd.DataFrame:
    """The only odds a blend or a bet may use."""
    return _load_snapshots(engine, "pre_close")


def load_closing_for_evaluation(engine: Engine) -> pd.DataFrame:
    """Closing prices, for CLV only. Never pass the result to build_frame or select_bets."""
    return _load_snapshots(engine, "closing")


def load_predictions(path: Path) -> pd.DataFrame:
    """One row per match with p_{model}_{h,d,a} columns for every walk-forward model."""
    long = pd.read_csv(path)
    wide = long.pivot(index="match_id", columns="model", values=["p_home", "p_draw", "p_away"])
    wide.columns = [f"p_{model}_{col[2]}" for col, model in wide.columns]
    meta = long.drop_duplicates("match_id").set_index("match_id")[
        ["league", "season", "kickoff_utc", "round_id"]
    ]
    out = meta.join(wide).reset_index()
    out["season"] = out["season"].astype(str).str.zfill(4)
    return out


def load_results(engine: Engine) -> pd.DataFrame:
    sql = text("SELECT id AS match_id, home_goals, away_goals FROM matches "
               "WHERE home_goals IS NOT NULL AND away_goals IS NOT NULL")
    with engine.connect() as conn:
        res = pd.read_sql(sql, conn)
    res["y"] = outcome_index(res["home_goals"], res["away_goals"])
    return res[["match_id", "y"]]


# --- frame: one row per match, pre-kickoff information plus the result -------------------------


def sharp_probs(pre_close: pd.DataFrame, method: str) -> pd.DataFrame:
    """Devigged sharp price per match from the first available book in SHARP_BOOKS."""
    s = pre_close[pre_close["bookmaker"].isin(SHARP_BOOKS)].copy()
    probs = devig(s[list(SIDES)].to_numpy(), method)
    s["ps_h"], s["ps_d"], s["ps_a"] = probs[:, 0], probs[:, 1], probs[:, 2]
    s["priority"] = s["bookmaker"].map(SHARP_BOOKS.index)
    s = s.sort_values(["match_id", "priority"]).drop_duplicates("match_id")
    return s.rename(columns={"bookmaker": "sharp_source"})[
        ["match_id", "sharp_source", "ps_h", "ps_d", "ps_a"]
    ]


def build_frame(preds: pd.DataFrame, pre_close: pd.DataFrame, results: pd.DataFrame,
                method: str = DEFAULT_DEVIG) -> pd.DataFrame:
    frame = preds.merge(sharp_probs(pre_close, method), on="match_id", how="left")
    for book in PRICE_BOOKS:
        prices = pre_close[pre_close["bookmaker"] == book].rename(
            columns={side: f"price_{book}_{o.lower()}" for side, o in zip(SIDES, OUTCOMES,
                                                                         strict=True)}
        )
        frame = frame.merge(prices.drop(columns="bookmaker"), on="match_id", how="left")
    frame = frame.merge(results, on="match_id", how="inner")
    frame["is_train"] = frame["season"].isin(TRAIN_SEASONS)
    frame["is_test"] = frame["season"].map(season_start_year) >= FIRST_TEST_YEAR
    return frame


def model_probs(frame: pd.DataFrame, candidate: str) -> np.ndarray:
    parts = [frame[[f"p_{m}_{o}" for o in "hda"]].to_numpy() for m in MODEL_CANDIDATES[candidate]]
    return np.mean(parts, axis=0)


def _sharp(frame: pd.DataFrame) -> np.ndarray:
    return frame[["ps_h", "ps_d", "ps_a"]].to_numpy()


# --- fitting (training seasons only) -----------------------------------------------------------


def choose_model(train: pd.DataFrame) -> tuple[str, dict[str, float]]:
    """Lowest mean RPS on the training seasons; Elo wins ties."""
    scores = {c: float(rps(model_probs(train, c), train["y"]).mean()) for c in MODEL_CANDIDATES}
    return min(scores, key=scores.get), scores


def select_bets(frame: pd.DataFrame, candidate: str, w: float, min_ev: float, price_book: str,
                max_gap: float = MAX_SHARP_GAP) -> pd.DataFrame:
    """Every (match, outcome) with EV >= min_ev, flagged 'bet' or 'check_news'.

    Reads only pre-kickoff columns: model and sharp probabilities and pre_close prices.
    """
    f = frame.dropna(subset=["ps_h", f"price_{price_book}_h"])
    p_sharp = _sharp(f)
    p_model = model_probs(f, candidate)
    p_final = blend(p_model, p_sharp, w)
    prices = f[[f"price_{price_book}_{o.lower()}" for o in OUTCOMES]].to_numpy()
    ev = expected_value(p_final, prices)
    flag = classify_value(ev, p_final, p_sharp, min_ev, max_gap)
    rows, cols = np.nonzero(flag != "no_bet")
    return pd.DataFrame({
        "match_id": f["match_id"].to_numpy()[rows],
        "league": f["league"].to_numpy()[rows],
        "season": f["season"].to_numpy()[rows],
        "kickoff_utc": f["kickoff_utc"].to_numpy()[rows],
        "sharp_source": f["sharp_source"].to_numpy()[rows],
        "outcome": np.array(OUTCOMES)[cols],
        "bookmaker": price_book,
        "price": prices[rows, cols],
        "p_model": p_model[rows, cols],
        "p_sharp": p_sharp[rows, cols],
        "p_final": p_final[rows, cols],
        "ev": ev[rows, cols],
        "kelly": kelly_fraction(p_final, prices)[rows, cols],
        "stake_frac": stake_fraction(p_final, prices)[rows, cols],
        "flag": flag[rows, cols],
    })


def settle(bets: pd.DataFrame, frame: pd.DataFrame) -> pd.DataFrame:
    """Add won, flat-stake profit (1 unit) and Kelly-stake profit (bankroll fraction)."""
    out = bets.merge(frame[["match_id", "y"]], on="match_id", how="left")
    out["won"] = out["outcome"].map(OUTCOMES.index) == out["y"]
    out["profit_flat"] = np.where(out["won"], out["price"] - 1.0, -1.0)
    out["profit_staked"] = out["stake_frac"] * out["profit_flat"]
    return out.drop(columns="y")


def fit_min_ev(train: pd.DataFrame, candidate: str, w: float, price_book: str,
               default: float, n_boot: int = 2000,
               seed: int = 0) -> tuple[pd.DataFrame, float, str]:
    """Pick MIN_EV from the training seasons' realised quarter-Kelly profit (no closing odds).

    Realised profit is noisy, so the grid's best threshold replaces ``default`` only when it
    beats the default in a match-level bootstrap (95% CI of the profit difference above zero).
    Returns the per-threshold table, the chosen MIN_EV and the reason.
    """
    grid = sorted(set(MIN_EV_GRID) | {default})
    pool = settle(select_bets(train, candidate, w, min(grid), price_book), train)
    pool = pool[pool["flag"] == BET]
    match_ids = train["match_id"].to_numpy()
    profit = np.zeros((len(match_ids), len(grid)))  # quarter-Kelly profit per match, threshold
    row_of = pd.Series(np.arange(len(match_ids)), index=match_ids)
    rows = []
    for j, min_ev in enumerate(grid):
        bets = pool[pool["ev"] >= min_ev]
        np.add.at(profit[:, j], row_of.loc[bets["match_id"]].to_numpy(),
                  bets["profit_staked"].to_numpy())
        rows.append({"min_ev": min_ev, "bets": len(bets),
                     "roi_flat": bets["profit_flat"].mean() if len(bets) else np.nan,
                     "profit_staked": bets["profit_staked"].sum()})
    table = pd.DataFrame(rows)
    eligible = (table["bets"] >= MIN_TRAIN_BETS).to_numpy()
    d = grid.index(default)

    rng = np.random.default_rng(seed)
    n = len(match_ids)
    totals = np.vstack([
        rng.multinomial(n, np.full(n, 1.0 / n), size=min(250, n_boot - i)) @ profit
        for i in range(0, n_boot, 250)
    ])
    diff = totals - totals[:, [d]]
    table["vs_default_lo"], table["vs_default_hi"] = np.quantile(diff, [0.025, 0.975], axis=0)
    masked = np.where(eligible, totals, -np.inf)
    table["best_share"] = np.bincount(masked.argmax(axis=1), minlength=len(grid)) / n_boot
    table["eligible"] = eligible

    if not eligible.any():
        return table, default, "default kept: too few training bets at every threshold"
    best = int(np.where(eligible, table["profit_staked"], -np.inf).argmax())
    if best != d and table.loc[best, "vs_default_lo"] > 0:
        return table, float(grid[best]), "clearly more training profit than the default"
    return table, default, ("default kept: no threshold made clearly more training profit "
                            "(bootstrap 95% CI of the difference includes zero)")


# --- evaluation (the only place closing odds appear) -------------------------------------------


CLOSING_FAIR_BOOKS = ("pinnacle", "market_avg")  # priority order, as in backtest/benchmark.py


def closing_fair_probs(closing: pd.DataFrame, method: str) -> pd.DataFrame:
    """Devigged closing line per match (Pinnacle, then market average). For CLV only."""
    c = closing[closing["bookmaker"].isin(CLOSING_FAIR_BOOKS)].copy()
    probs = devig(c[list(SIDES)].to_numpy(), method)
    c["bench_h"], c["bench_d"], c["bench_a"] = probs[:, 0], probs[:, 1], probs[:, 2]
    c["priority"] = c["bookmaker"].map(CLOSING_FAIR_BOOKS.index)
    c = c.sort_values(["match_id", "priority"]).drop_duplicates("match_id")
    return c.rename(columns={"bookmaker": "bench_source"})[
        ["match_id", "bench_source", "bench_h", "bench_d", "bench_a"]
    ].reset_index(drop=True)


def add_clv(bets: pd.DataFrame, closing: pd.DataFrame, closing_fair: pd.DataFrame) -> pd.DataFrame:
    """clv = price * (devigged closing probability) - 1; clv_price = price / own closing - 1."""
    fair = closing_fair.melt(id_vars="match_id", value_vars=["bench_h", "bench_d", "bench_a"],
                             var_name="outcome", value_name="p_close")
    fair["outcome"] = fair["outcome"].str[-1].str.upper()
    own = closing.melt(id_vars=["match_id", "bookmaker"], value_vars=list(SIDES),
                       var_name="outcome", value_name="closing_price")
    own["outcome"] = own["outcome"].map(dict(zip(SIDES, OUTCOMES, strict=True)))
    out = bets.merge(fair, on=["match_id", "outcome"], how="left")
    out = out.merge(own, on=["match_id", "bookmaker", "outcome"], how="left")
    out["clv"] = out["price"] * out["p_close"] - 1.0
    out["clv_price"] = out["price"] / out["closing_price"] - 1.0
    return out


def cluster_bootstrap_ci(num, den, groups, n_boot: int = N_BOOT, seed: int = 0,
                         alpha: float = 0.05) -> tuple[float, float]:
    """Percentile CI for sum(num)/sum(den), resampling whole groups (matches)."""
    agg = pd.DataFrame({"num": np.asarray(num, dtype=float), "den": np.asarray(den, dtype=float),
                        "g": np.asarray(groups)}).dropna().groupby("g")[["num", "den"]].sum()
    n = len(agg)
    if n < 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    nums, dens = agg["num"].to_numpy(), agg["den"].to_numpy()
    stats = np.empty(n_boot)
    for start in range(0, n_boot, 500):
        idx = rng.integers(0, n, size=(min(500, n_boot - start), n))
        stats[start:start + len(idx)] = nums[idx].sum(axis=1) / dens[idx].sum(axis=1)
    lo, hi = np.nanquantile(stats, [alpha / 2, 1 - alpha / 2])
    return float(lo), float(hi)


def summarize(bets: pd.DataFrame) -> dict:
    """ROI and CLV with match-clustered bootstrap CIs for one set of settled bets."""
    n = len(bets)
    if n == 0:
        return {"bets": 0}
    ones = np.ones(n)
    has_clv = bets["clv"].notna()
    has_clvp = bets["clv_price"].notna()
    g = bets["match_id"]
    return {
        "bets": n, "matches": int(g.nunique()), "hit_rate": float(bets["won"].mean()),
        "wins": int(bets["won"].sum()), "expected_wins": float(bets["p_final"].sum()),
        "avg_price": float(bets["price"].mean()), "avg_ev": float(bets["ev"].mean()),
        "avg_stake": float(bets["stake_frac"].mean()),
        "roi_flat": float(bets["profit_flat"].mean()),
        "roi_flat_ci": cluster_bootstrap_ci(bets["profit_flat"], ones, g),
        "profit_staked": float(bets["profit_staked"].sum()),
        "roi_staked": float(bets["profit_staked"].sum() / bets["stake_frac"].sum()),
        "roi_staked_ci": cluster_bootstrap_ci(bets["profit_staked"], bets["stake_frac"], g),
        "clv": float(bets.loc[has_clv, "clv"].mean()),
        "clv_ci": cluster_bootstrap_ci(bets["clv"], ones, g),
        "clv_beat_rate": float((bets.loc[has_clv, "clv"] > 0).mean()),
        "clv_price": float(bets.loc[has_clvp, "clv_price"].mean()),
        "clv_price_ci": cluster_bootstrap_ci(bets["clv_price"], ones, g),
    }


def threshold_sensitivity(test: pd.DataFrame, candidate: str, w: float, price_book: str,
                          closing: pd.DataFrame, closing_fair: pd.DataFrame) -> pd.DataFrame:
    """Test-season results at a range of thresholds. For the report only, never for fitting."""
    pool = add_clv(settle(select_bets(test, candidate, w, 0.0, price_book), test),
                   closing, closing_fair)
    pool = pool[pool["flag"] == BET]
    rows = []
    for min_ev in SENSITIVITY_GRID:
        rows.append({"min_ev": min_ev, **summarize(pool[pool["ev"] >= min_ev])})
    return pd.DataFrame(rows)


# --- pipeline ----------------------------------------------------------------------------------


def run_pipeline(preds: pd.DataFrame, pre_close: pd.DataFrame, results: pd.DataFrame,
                 closing: pd.DataFrame, closing_fair: pd.DataFrame, method: str,
                 default_min_ev: float = 0.03) -> dict:
    frame = build_frame(preds, pre_close, results, method)
    n_all = len(frame)
    frame = frame.dropna(subset=["ps_h"]).reset_index(drop=True)
    train, test = frame[frame["is_train"]], frame[frame["is_test"]]

    candidate, model_scores = choose_model(train)
    w = fit_blend_weight(model_probs(train, candidate), _sharp(train), train["y"])
    if w < 1e-4:  # the optimiser stops a hair inside the bound
        w = 0.0
    w_curve = {x: float(rps(blend(model_probs(train, candidate), _sharp(train), x),
                            train["y"]).mean()) for x in W_CURVE}

    accuracy = []
    for name, part in (("train", train), ("test", test)):
        pm, ps = model_probs(part, candidate), _sharp(part)
        pf = blend(pm, ps, w)
        accuracy.append({
            "split": name, "matches": len(part),
            "rps_model": float(rps(pm, part["y"]).mean()),
            "rps_sharp": float(rps(ps, part["y"]).mean()),
            "rps_final": float(rps(pf, part["y"]).mean()),
            "final_minus_sharp_ci": cluster_bootstrap_ci(
                rps(pf, part["y"]) - rps(ps, part["y"]), np.ones(len(part)), part["match_id"]),
        })

    scenarios = {}
    for book in PRICE_BOOKS:
        grid, min_ev, why = fit_min_ev(train, candidate, w, book, default_min_ev)
        flagged = add_clv(settle(select_bets(test, candidate, w, min_ev, book), test),
                          closing, closing_fair)
        bets = flagged[flagged["flag"] == BET]
        scenarios[book] = {
            "grid": grid, "min_ev": min_ev, "min_ev_reason": why, "flagged": flagged,
            "overall": summarize(bets),
            "check_news": summarize(flagged[flagged["flag"] == CHECK_NEWS]),
            "by_season": {s: summarize(b) for s, b in bets.groupby("season")},
            "by_sharp": {s: summarize(b) for s, b in bets.groupby("sharp_source")},
            "by_outcome": {s: summarize(b) for s, b in bets.groupby("outcome")},
            "by_price": {s: summarize(b) for s, b in bets.groupby(
                pd.cut(bets["price"], PRICE_BANDS, labels=PRICE_BAND_LABELS), observed=True)},
            "test_matches_priced": int(test[f"price_{book}_h"].notna().sum()),
            "sensitivity": threshold_sensitivity(test, candidate, w, book, closing, closing_fair),
        }
    primary = scenarios[PRIMARY_PRICE_BOOK]
    params = FittedParams(p_model=candidate, w=round(w, 4), min_ev=primary["min_ev"],
                           max_gap=MAX_SHARP_GAP, devig=method, train_seasons=TRAIN_SEASONS,
                           price_book=PRIMARY_PRICE_BOOK)
    return {
        "params": params, "model_scores": model_scores, "accuracy": accuracy,
        "w_curve": w_curve,
        "scenarios": scenarios, "n_all": n_all, "n_sharp": len(frame),
        "n_train": len(train), "n_test": len(test),
        "sharp_counts": test["sharp_source"].value_counts().to_dict(),
        "test_range": (str(test["kickoff_utc"].min())[:10], str(test["kickoff_utc"].max())[:10]),
    }


def devig_comparison(frame_inputs: tuple, closing: pd.DataFrame) -> pd.DataFrame:
    """RPS of the sharp pre_close price and of the closing benchmark under each devig method."""
    preds, pre_close, results = frame_inputs
    base = preds[["match_id", "season"]].merge(results, on="match_id")
    base["split"] = np.where(base["season"].isin(TRAIN_SEASONS), "train", "test")
    rows = []
    for label, odds, books in (("Sharp pre-close price", pre_close, SHARP_BOOKS),
                               ("Closing-line benchmark", closing, ("pinnacle", "market_avg"))):
        o = odds[odds["bookmaker"].isin(books)].copy()
        o["priority"] = o["bookmaker"].map(books.index)
        o = o.sort_values(["match_id", "priority"]).drop_duplicates("match_id")
        o = o.merge(base, on="match_id")
        for split, part in o.groupby("split", sort=False):
            score = {m: rps(devig(part[list(SIDES)].to_numpy(), m), part["y"])
                     for m in ("multiplicative", "shin")}
            diff = score["shin"] - score["multiplicative"]
            rows.append({
                "line": label, "split": split, "matches": len(part),
                "multiplicative": float(score["multiplicative"].mean()),
                "shin": float(score["shin"].mean()), "diff": float(diff.mean()),
                "diff_ci": cluster_bootstrap_ci(diff, np.ones(len(part)), part["match_id"]),
            })
    return pd.DataFrame(rows).sort_values(["line", "split"], ascending=[False, False])


# --- report ------------------------------------------------------------------------------------

BOOK_LABEL = {"market_max": "Best price across books", "bet365": "Bet365 only"}
SHARP_LABEL = {"pinnacle": "Pinnacle", "betfair_exchange": "Betfair Exchange",
               "market_avg": "Market average"}
OUTCOME_LABEL = {"H": "Home", "D": "Draw", "A": "Away"}
MODEL_LABEL = {"elo": "Elo", "elo_dc_avg": "Average of Elo and Dixon-Coles (goals)"}


def _pct(x: float, signed: bool = True) -> str:
    if x is None or not np.isfinite(x):
        return "–"
    return f"{x * 100:+.1f}%" if signed else f"{x * 100:.1f}%"


def _ci(ci: tuple[float, float]) -> str:
    if not np.isfinite(ci[0]):
        return "–"
    return f"{_pct(ci[0])} to {_pct(ci[1])}"


def _season_label(code: str) -> str:
    return f"20{code[:2]}/{code[2:]}"


def _result_row(label: str, s: dict) -> str:
    if not s.get("bets"):
        return f"| {label} | 0 | – | – | – | – | – | – |"
    return (f"| {label} | {s['bets']:,} | {_pct(s['hit_rate'], False)} | {s['avg_price']:.2f} | "
            f"{_pct(s['roi_flat'])} ({_ci(s['roi_flat_ci'])}) | "
            f"{_pct(s['roi_staked'])} ({_ci(s['roi_staked_ci'])}) | "
            f"{_pct(s['clv'])} ({_ci(s['clv_ci'])}) | "
            f"{_pct(s['clv_price'])} ({_ci(s['clv_price_ci'])}) |")


RESULT_HEADER = ("| {first} | Bets | Hit rate | Avg price | Flat-stake ROI (95% CI) | "
                 "Quarter-Kelly ROI (95% CI) | CLV vs fair close (95% CI) | "
                 "CLV vs same book's close (95% CI) |\n|---|---|---|---|---|---|---|---|")


def worked_example() -> list[str]:
    from oddsmaker.pricing.odds import american_to_decimal
    p = np.array([0.48, 0.27, 0.25])
    book = np.array([115, 230, 280])
    dec = american_to_decimal(book)
    fair = [format_american(a) for a in fair_american(p)]
    ev = expected_value(p, dec)
    return [
        "| | Home | Draw | Away |", "|---|---|---|---|",
        "| Model probability | 48% | 27% | 25% |",
        f"| Book price | +{book[0]} | +{book[1]} | +{book[2]} |",
        f"| Book price (decimal) | {dec[0]:.2f} | {dec[1]:.2f} | {dec[2]:.2f} |",
        f"| Fair odds | {fair[0]} | {fair[1]} | {fair[2]} |",
        f"| EV | {_pct(ev[0])} | {_pct(ev[1])} | {_pct(ev[2])} |",
        "",
        f"Home is the only side with a positive EV. Full Kelly on it is "
        f"{kelly_fraction(p[0], dec[0]) * 100:.1f}% of bankroll, so the quarter-Kelly stake is "
        f"{stake_fraction(p[0], dec[0]) * 100:.2f}% (under the 2% cap).",
    ]


def _excludes_zero(ci: tuple[float, float]) -> int:
    """+1 if the interval is above zero, -1 if below, 0 if it includes zero."""
    return 1 if ci[0] > 0 else (-1 if ci[1] < 0 else 0)


def headline(main: dict) -> list[str]:
    p: FittedParams = main["params"]
    out = []
    if p.w == 0.0:
        out.append(
            "**The model gets no weight.** The blend weight that minimises RPS on 2020/21–2023/24 "
            "is w = 0: no mix of our model with the sharp price scored better than the sharp price "
            "alone. So p_final equals p_sharp, and every flagged bet below is line shopping: a "
            "book's price that is high relative to the devigged sharp price.")
    else:
        out.append(f"**The model gets a weight of {p.w:.2f}** in the blend (the rest goes to the "
                   "sharp price).")
    for book in PRICE_BOOKS:
        sc = main["scenarios"][book]
        o = sc["overall"]
        if not o.get("bets"):
            out.append(f"**{BOOK_LABEL[book]}:** no bets were flagged in the test seasons.")
            continue
        roi_txt = {1: "a profit that is distinguishable from zero",
                   -1: "a loss that is distinguishable from zero",
                   0: "not distinguishable from zero"}[_excludes_zero(o["roi_flat_ci"])]
        clv_txt = {1: "The bets did beat the closing line's fair price on average",
                   -1: "The bets were worse than the closing line's fair price on average",
                   0: "The bets did not clearly beat the closing line's fair price"
                   }[_excludes_zero(o["clv_ci"])]
        out.append(
            f"**{BOOK_LABEL[book]}** (MIN_EV {_pct(sc['min_ev'], False)}): {o['bets']:,} bets, "
            f"flat-stake ROI {_pct(o['roi_flat'])} (95% CI {_ci(o['roi_flat_ci'])}), {roi_txt}. "
            f"{clv_txt}: CLV {_pct(o['clv'])} (95% CI {_ci(o['clv_ci'])}).")
    return out


def _grid_table(sc: dict, default: float) -> list[str]:
    rows = ["| MIN_EV | Bets | Flat-stake ROI | Quarter-Kelly profit (% of bankroll) | "
            f"Profit vs the {_pct(default, False)} default (95% CI) | "
            "Best threshold in … of resamples |",
            "|---|---|---|---|---|---|"]
    for _, r in sc["grid"].iterrows():
        mark = " ◀ chosen" if r["min_ev"] == sc["min_ev"] else ""
        few = "" if r["eligible"] else " (too few)"
        vs = ("–" if r["min_ev"] == default else
              f"{r['vs_default_lo'] * 100:+.1f} to {r['vs_default_hi'] * 100:+.1f}")
        rows.append(f"| {_pct(r['min_ev'], False)}{mark} | {int(r['bets']):,}{few} | "
                    f"{_pct(r['roi_flat'])} | {r['profit_staked'] * 100:+.1f} | {vs} | "
                    f"{r['best_share'] * 100:.0f}% |")
    return rows


def render_report(main: dict, alt: dict, devig_cmp: pd.DataFrame, notes: str = "",
                  default_min_ev: float = 0.03) -> str:
    p: FittedParams = main["params"]
    prim = main["scenarios"][PRIMARY_PRICE_BOOK]
    b365 = main["scenarios"]["bet365"]
    po, bo = prim["overall"], b365["overall"]
    acc = {a["split"]: a for a in main["accuracy"]}
    L: list[str] = []
    add = L.append

    def reason(sc: dict) -> str:
        return sc["min_ev_reason"][0].upper() + sc["min_ev_reason"][1:]

    add("# Phase 3 pricing — blend, value bets, ROI and CLV")
    add("")
    add("Generated by `python -m oddsmaker.backtest.pricing_backtest`. Everything was fit on "
        "2020/21–2023/24 and then frozen; the results are for "
        f"{main['test_range'][0]} to {main['test_range'][1]} (2024/25 onward, "
        f"{main['n_test']:,} matches, five leagues). Bets are priced and placed at pre-close "
        "odds; closing odds are used only to measure CLV afterwards.")
    add("")
    add("## Headline")
    add("")
    for line in headline(main):
        add(f"- {line}")
    add("")
    add("## What was fit on the training seasons")
    add("")
    add("| Setting | Value | How it was chosen |")
    add("|---|---|---|")
    scores = ", ".join(f"{MODEL_LABEL[c]} {v:.4f}" for c, v in main["model_scores"].items())
    add(f"| p_model | {MODEL_LABEL[p.p_model]} | Lowest training RPS ({scores}) |")
    add(f"| Blend weight w | {p.w:.3f} | Minimises training RPS of "
        "w × p_model + (1 − w) × p_sharp |")
    add(f"| MIN_EV, best price across books | {_pct(prim['min_ev'], False)} | {reason(prim)} |")
    add(f"| MIN_EV, Bet365 only | {_pct(b365['min_ev'], False)} | {reason(b365)} |")
    add(f"| Devig | {p.devig} | Project default (the two methods are compared below) |")
    add("")
    add("Training RPS of the blend at different weights (lower is better):")
    add("")
    add("| w | " + " | ".join(f"{x:g}" for x in main["w_curve"]) + " |")
    add("|---|" + "---|" * len(main["w_curve"]))
    add("| RPS | " + " | ".join(f"{v:.5f}" for v in main["w_curve"].values()) + " |")
    add("")
    add("## Does the blend improve on the sharp price?")
    add("")
    add("RPS, lower is better. The sharp price here is the pre-close one the blend uses, not the "
        "closing line.")
    add("")
    add("| Seasons | Matches | p_model | p_sharp | p_final (blend) | Blend − sharp (95% CI) |")
    add("|---|---|---|---|---|---|")
    for key, label in (("train", "2020/21–2023/24 (fit)"), ("test", "2024/25 onward (test)")):
        a = acc[key]
        d = a["rps_final"] - a["rps_sharp"]
        lo, hi = a["final_minus_sharp_ci"]
        gap = "0 (identical)" if p.w == 0.0 else f"{d:+.5f} ({lo:+.5f} to {hi:+.5f})"
        add(f"| {label} | {a['matches']:,} | {a['rps_model']:.4f} | {a['rps_sharp']:.4f} | "
            f"{a['rps_final']:.4f} | {gap} |")
    add("")
    add("## Flagged bets, 2024/25 onward")
    add("")
    add("The same rule with two ways of placing the bets. **Best price across books** takes "
        "football-data.co.uk's highest pre-close price over all the bookmakers it tracks. That "
        "is what line shopping aims for, but it covers far more books than anyone can use, so "
        "treat it as an upper bound. **Bet365 only** is one real book. Our tool (seven US books, "
        "config/bookmakers.yaml) should land in between.")
    add("")
    add(RESULT_HEADER.format(first="Where the bet is placed"))
    for book in PRICE_BOOKS:
        sc = main["scenarios"][book]
        add(_result_row(f"{BOOK_LABEL[book]} (MIN_EV {_pct(sc['min_ev'], False)})", sc["overall"]))
    add("")
    add("- **Flat-stake ROI**: profit per 1 unit staked on every bet. **Quarter-Kelly ROI**: "
        "profit "
        "divided by the amount staked when each stake is 0.25 × Kelly, capped at 2% of a fixed "
        "bankroll.")
    add(f"- **CLV vs fair close**: bet price × closing probability − 1, where the closing line is "
        f"devigged with the same method as p_sharp ({p.devig}; Pinnacle closing, "
        "or the market-average closing after January 2026). Positive means the price beat the "
        "closing line's fair price. **CLV vs same book's close**: bet price ÷ the same source's "
        "closing price − 1.")
    add("- Confidence intervals resample whole matches (5,000 resamples).")
    for o, sc, name in ((po, prim, "Best-price"), (bo, b365, "Bet365")):
        if o.get("bets"):
            add(f"- {name} bets came from {o['matches']:,} of {sc['test_matches_priced']:,} "
                f"matches. Average claimed EV {_pct(o['avg_ev'])}, average stake "
                f"{o['avg_stake'] * 100:.2f}% of bankroll, total quarter-Kelly profit "
                f"{o['profit_staked'] * 100:+.1f}% of the starting bankroll (not compounded). "
                f"{_pct(o['clv_beat_rate'], False)} of the bets beat the fair closing price.")
    add("")
    for title, key, labeler in (("By season", "by_season", _season_label),
                                ("By sharp source", "by_sharp", SHARP_LABEL.get),
                                ("By outcome", "by_outcome", OUTCOME_LABEL.get)):
        add(f"### {title}")
        add("")
        for book in PRICE_BOOKS:
            add(f"{BOOK_LABEL[book]}:")
            add("")
            add(RESULT_HEADER.format(first=title[3:].capitalize()))
            for k, s in main["scenarios"][book][key].items():
                add(_result_row(labeler(k), s))
            add("")
    add("### By price band: expected and actual wins")
    add("")
    add("Expected wins are the sum of p_final over the bets, so this shows whether the flagged "
        "outcomes won as often as the fair price said they would.")
    add("")
    for book in PRICE_BOOKS:
        add(f"{BOOK_LABEL[book]}:")
        add("")
        add("| Decimal price | Bets | Expected wins | Actual wins | Flat-stake ROI (95% CI) | "
            "CLV vs fair close (95% CI) |")
        add("|---|---|---|---|---|---|")
        for k, s in main["scenarios"][book]["by_price"].items():
            add(f"| {k} | {s['bets']:,} | {s['expected_wins']:.1f} | {s['wins']} | "
                f"{_pct(s['roi_flat'])} ({_ci(s['roi_flat_ci'])}) | "
                f"{_pct(s['clv'])} ({_ci(s['clv_ci'])}) |")
        o = main["scenarios"][book]["overall"]
        if o.get("bets"):
            add(f"| All | {o['bets']:,} | {o['expected_wins']:.1f} | {o['wins']} | "
                f"{_pct(o['roi_flat'])} ({_ci(o['roi_flat_ci'])}) | "
                f"{_pct(o['clv'])} ({_ci(o['clv_ci'])}) |")
        add("")
    sc_counts = main["sharp_counts"]
    add("Sharp source of the test matches: "
        + ", ".join(f"{SHARP_LABEL[k]} {sc_counts.get(k, 0):,}" for k in SHARP_BOOKS) + ". "
        "Pinnacle prices stop in January 2026, so later matches use the Betfair Exchange "
        "(standing in for Kalshi, which has no history) and then the market average.")
    add("")
    add("### \"Check news\" flags")
    add("")
    if p.w == 0.0:
        add("Outcomes with enough EV but |p_final − p_sharp| above 0.08 are flagged, not bet. With "
            "w = 0 the blend is the sharp price, the gap is always zero, and the flag can never "
            "fire in this backtest. The rule is implemented and unit-tested; it only matters once "
            "the model carries weight or a live adjustment moves p_final.")
    else:
        add("Outcomes with enough EV but |p_final − p_sharp| above 0.08 are flagged, not bet. With "
            f"w = {p.w:.3f} the model has to disagree with the sharp price by more than "
            f"{MAX_SHARP_GAP / p.w * 100:.0f} percentage points to trigger it.")
    add("")
    for book in PRICE_BOOKS:
        c = main["scenarios"][book]["check_news"]
        add(f"- {BOOK_LABEL[book]}: {c.get('bets', 0)} flagged in the test seasons.")
    add("")
    add("### Other thresholds on the test seasons")
    add("")
    add("For context only. These rows were not used to choose anything; picking a threshold from "
        "this table would be fitting on the test set.")
    add("")
    for book in PRICE_BOOKS:
        add(f"{BOOK_LABEL[book]}:")
        add("")
        add(RESULT_HEADER.format(first="MIN_EV"))
        for _, r in main["scenarios"][book]["sensitivity"].iterrows():
            add(_result_row(_pct(r["min_ev"], False), r.to_dict()))
        add("")
    add("## MIN_EV on the training seasons")
    add("")
    add("The bet rule on 2020/21–2023/24 at each threshold. Realised profit is noisy, so the rule "
        f"is: take the threshold with the most quarter-Kelly profit (at least {MIN_TRAIN_BETS} "
        f"bets), but move off the {_pct(default_min_ev, False)} default only if it beats the "
        "default in a bootstrap over matches (95% CI of the profit difference above zero). The "
        "last column shows how often each threshold comes out best when the training matches are "
        "resampled. Closing odds play no part. These numbers are in-sample and are not a "
        "performance estimate.")
    add("")
    for book in PRICE_BOOKS:
        add(f"{BOOK_LABEL[book]}:")
        add("")
        L.extend(_grid_table(main["scenarios"][book], default_min_ev))
        add("")
    add("## Shin devig compared with multiplicative")
    add("")
    add("RPS of the devigged lines on their own (lower is better).")
    add("")
    add("| Line | Seasons | Matches | Multiplicative | Shin | Shin − multiplicative (95% CI) |")
    add("|---|---|---|---|---|---|")
    for _, r in devig_cmp.iterrows():
        lo, hi = r["diff_ci"]
        seasons = "2020/21–2023/24" if r["split"] == "train" else "2024/25 onward"
        add(f"| {r['line']} | {seasons} | {r['matches']:,} | {r['multiplicative']:.5f} | "
            f"{r['shin']:.5f} | {r['diff']:+.5f} ({lo:+.5f} to {hi:+.5f}) |")
    add("")
    ap: FittedParams = alt["params"]
    add(f"The whole pipeline rerun with {ap.devig} as the devig for p_sharp (w = {ap.w:.3f}, "
        f"p_model = {MODEL_LABEL[ap.p_model]}). As in the main table, CLV is measured against "
        "the closing line devigged the same way as p_sharp:")
    add("")
    add(RESULT_HEADER.format(first=f"{ap.devig.capitalize()} pipeline"))
    for book in PRICE_BOOKS:
        sc = alt["scenarios"][book]
        add(_result_row(f"{BOOK_LABEL[book]} (MIN_EV {_pct(sc['min_ev'], False)})", sc["overall"]))
    add("")
    add("## Worked example")
    add("")
    add("The formulas on a single match (also a unit test in `tests/test_pricing.py`):")
    add("")
    L.extend(worked_example())
    add("")
    add("## How it works")
    add("")
    add("- **p_model** comes from the Phase 2 walk-forward predictions, each fit only on matches "
        "before the round.")
    add("- **p_sharp** is the devigged pre-close Pinnacle price, falling back to the Betfair "
        "Exchange and then the market average. Prices outside the validator's overround bounds "
        "are dropped first.")
    add("- **Bets use pre-close prices only.** football-data.co.uk collects them on Friday "
        "afternoon for weekend games and Tuesday afternoon for midweek ones. Closing odds are "
        "loaded separately after the bets are fixed and are used only for CLV.")
    add("- **Bet rule.** EV = p_final × price − 1. Bet when EV ≥ MIN_EV and "
        "|p_final − p_sharp| ≤ 0.08. More than one outcome of a match can qualify.")
    add("- **Stakes.** 0.25 × Kelly, capped at 2% of bankroll.")
    add(f"- Matches without any sharp price: {main['n_all'] - main['n_sharp']} of "
        f"{main['n_all']:,} (dropped).")
    if notes.strip():
        add("")
        add(notes.strip())
    return "\n".join(L) + "\n"


def write_params(params: FittedParams, scenarios: dict, path: Path, created_at: datetime) -> None:
    doc = {
        "model_version": BLEND_VERSION, "created_at": created_at.isoformat(timespec="seconds"),
        **{k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(params).items()},
        "min_ev_by_price_book": {b: s["min_ev"] for b, s in scenarios.items()},
    }
    header = ("# Fitted by `python -m oddsmaker.backtest.pricing_backtest` on the training seasons "
              "below.\n# Do not edit by hand; rerun the job.\n")
    path.write_text(header + yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--predictions", type=Path, default=PREDICTIONS_CSV)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--devig", default=DEFAULT_DEVIG, choices=("multiplicative", "shin"))
    parser.add_argument("--report", type=Path, default=REPORT_MD)
    parser.add_argument("--dry-run", action="store_true", help="run but write nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    engine = get_engine(args.database_url)
    preds = load_predictions(args.predictions)
    pre_close = load_pre_close(engine)
    results = load_results(engine)
    closing = load_closing_for_evaluation(engine)
    log.info("loaded %d matches with predictions, %d pre_close and %d closing snapshots",
             len(preds), len(pre_close), len(closing))

    other = "shin" if args.devig == "multiplicative" else "multiplicative"
    main_run = run_pipeline(preds, pre_close, results, closing,
                            closing_fair_probs(closing, args.devig), args.devig)
    alt_run = run_pipeline(preds, pre_close, results, closing,
                           closing_fair_probs(closing, other), other)
    cmp = devig_comparison((preds, pre_close, results), closing)
    p = main_run["params"]
    log.info("p_model=%s w=%.4f min_ev=%s", p.p_model, p.w,
             {b: s["min_ev"] for b, s in main_run["scenarios"].items()})
    for book, s in main_run["scenarios"].items():
        o = s["overall"]
        log.info("%s: %d bets, flat ROI %s, CLV %s, %d check-news", book, o.get("bets", 0),
                 _pct(o.get("roi_flat", np.nan)), _pct(o.get("clv", np.nan)),
                 s["check_news"].get("bets", 0))
    notes = NOTES_MD.read_text(encoding="utf-8") if NOTES_MD.exists() else ""
    report = render_report(main_run, alt_run, cmp, notes)
    if args.dry_run:
        log.info("dry run: nothing written")
        sys.stdout.buffer.write(report.encode("utf-8"))
        return 0
    created_at = datetime.now(UTC)
    bets = pd.concat([s["flagged"] for s in main_run["scenarios"].values()], ignore_index=True)
    bets["model_version"] = BLEND_VERSION
    bets["created_at"] = created_at.isoformat(timespec="seconds")
    BETS_CSV.parent.mkdir(parents=True, exist_ok=True)
    stamped = BETS_CSV.with_name(f"{BETS_CSV.stem}_{created_at:%Y%m%dT%H%M%SZ}.csv")
    bets.to_csv(stamped, index=False)  # append-only history: every run keeps its own file
    bets.to_csv(BETS_CSV, index=False)
    write_params(p, main_run["scenarios"], PARAMS_YAML, created_at)
    args.report.write_text(report, encoding="utf-8")
    log.info("wrote %s, %s, %s and %s", args.report, PARAMS_YAML, stamped, BETS_CSV)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
